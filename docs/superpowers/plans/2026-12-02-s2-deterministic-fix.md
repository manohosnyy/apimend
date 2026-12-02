# S2: Fix It Deterministically and Verify the Contract — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `apimend fix <repo> --local` rewrites every affected call site with the manifest's `rename_field` transform in an isolated git worktree, runs the repo's own tests while recording every outgoing request, validates those requests against the **new** OpenAPI spec, blocks any diff that touches secrets, and only then commits a local branch and writes `apimend-report.md`.

**Architecture:** Three new deterministic stages (Planner → Fixer → Verifier) extend the S1 state machine in `orchestrator/pipeline.py`, each behind a protocol in `orchestrator/interface.py`, with static implementations in `agents/`. All filesystem, git and subprocess work lives in `tools/` (`sandbox`, `transforms`, `checks`, `contract_check`, `secret_guard`). The contract check injects a **stdlib-only** pytest plugin into the consumer's own interpreter that records requests at `Session.send` / `Client.send` / `AsyncClient.send` (above `responses`/`respx`) to a JSONL file; apimend validates the recordings in its own process with `openapi-core`, so the consumer's environment needs nothing installed.

**Tech Stack:** Python 3.11+, Pydantic v2, `libcst` (new runtime dep, pre-approved), `openapi-core` (new runtime dep, pre-approved; brings `werkzeug`), stdlib `asyncio` subprocesses, git worktrees. Dev-only deps for recorder tests: `requests`, `httpx`, `responses`, `respx`.

**Spec:** `IMPLEMENTATION_PLAN.md` §S2, `docs/design-doc.md` (§3, §4, §7 layout + dependency rules, §13 decisions), `docs/manifest-spec.md` (§3 fixability, §6 `rename_field`, §11 auth / secrets), `CLAUDE.md` hard rules.

## Global Constraints

- Python 3.11+, full type hints, `uv run pyright` strict passes; `uv run ruff check . && uv run ruff format --check .` pass.
- `models/` imports nothing from `apimend` outside `models/` (enforced by `tests/test_architecture.py`).
- `tools/` never imports `pydantic_ai` or `apimend.agents`. Agents touch FS/git/subprocess only via `tools/`.
- `subprocess` / `asyncio.create_subprocess_exec` only in `src/apimend/tools/sandbox.py`; never `shell=True`.
- Raise specific `apimend.errors` exceptions (`ToolError`, `SandboxError`, `SecretGuardError`, `ManifestError`, `ConfigError`); never swallow silently.
- Log with `apimend.log.get_logger`; never log request bodies, headers, tokens, or subprocess stdout/stderr content.
- Unit tests: no network, no real model. Tests may spawn local `git` and local Python interpreters.
- Domain names exactly: `MigrationPlan`, `FixStrategy`, `VerificationReport`, `fixability`, `rename_field`.
- Commits: Conventional Commits, ending with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Only `auto` fixability is fixed in S2; `assisted` → strategy `llm_edit` (not executed until S5); `report_only` → no edit.
- Never auto-merge; S2 only creates a **local** branch, and only when verification passes.
- Work on branch `feat/s2-deterministic-fix` (already created from `origin/main`).

## Review Focus

1. **Repo installed editable in its `.venv`** — tests must import the worktree's fixed code, not the original checkout. → Task 5 test `test_run_tests_imports_code_from_repo_dir_first`.
2. **Repo tests never send a request to the changed operation** — the contract check must not pass vacuously; it fails with "no test request reached POST /v1/charges". → Task 7 test `test_contract_fails_when_no_test_reaches_the_changed_operation`.
3. **User has uncommitted edits / an existing branch of the same name** — `fix` works from `HEAD` in a temp worktree, never touches the user's working tree, and refuses to overwrite a branch. → Task 2 `test_commit_branch_refuses_existing_branch`, Task 8 `test_fix_leaves_the_users_working_tree_alone`.
4. **Consumer test suite hangs** — the whole process group is killed at the timeout, the check reports `error`, and the worktree is still removed. → Task 2 `test_run_command_timeout_kills_process_group`, Task 5 `test_run_tests_timeout_is_an_error_result`.
5. **apimend's own environment holds secrets** (`GITHUB_TOKEN`, model keys) — they must not leak into the consumer's test process. → Task 2 `test_run_command_does_not_leak_parent_env`.

---

### Task 1: Pipeline state models

**Files:**
- Modify: `src/apimend/models/change.py`, `src/apimend/models/run.py`, `src/apimend/models/__init__.py`, `src/apimend/agents/watcher.py`, `src/apimend/agents/analyst.py`
- Create: `src/apimend/models/plan.py`, `src/apimend/models/fix.py`, `src/apimend/models/verification.py`
- Test: `tests/models/test_models.py`, `tests/agents/test_static_agents.py`

**Interfaces:**
- Produces (all frozen, `extra="forbid"`, exported from `apimend.models`):
  - `change.py`: `class RenameFieldSpec(BaseModel): transform: Literal["rename_field"] = "rename_field"; from_pointer: str; to_pointer: str`; `TransformSpec = RenameFieldSpec` (becomes a discriminated union on `transform` later). `ChangeEvent` gains `transforms: list[TransformSpec] = []` and `guidance: str | None = None`.
  - `plan.py`: `FixStrategy = Literal["codemod", "llm_edit", "report_only"]`; `class MigrationPlan: change_id: str; strategy: FixStrategy; operation: OperationRef; location: Location; transforms: list[TransformSpec]; sites: list[CallSite]; reason: str`.
  - `fix.py`: `SiteStatus = Literal["applied", "not_present", "unresolved"]`; `class SiteOutcome: change_id: str; file: str; line: int; column: int; status: SiteStatus; detail: str = ""`; `class Patch: diff: str; files: list[str]; outcomes: list[SiteOutcome]` with property `applied: bool` (any outcome `applied`).
  - `verification.py`: `CheckName = Literal["secret_guard", "tests", "contract", "lint", "types"]`; `CheckStatus = Literal["passed", "failed", "skipped", "error"]`; `class CheckResult: name: CheckName; status: CheckStatus; summary: str; details: list[str] = []`; `class ContractViolation: method: str; path: str; operation: OperationRef | None; message: str`; `class VerificationReport: checks: list[CheckResult]; contract_violations: list[ContractViolation] = []; requests_checked: int = 0`, `REQUIRED_CHECKS: ClassVar = ("secret_guard", "tests", "contract")`, method `check(name: CheckName) -> CheckResult | None`, property `passed: bool`.
  - `run.py`: `Stage` adds `PLANNED = "planned"`, `FIXED = "fixed"`, `VERIFIED = "verified"`. `RunState` adds `workspace: Path | None = None`, `plans: list[MigrationPlan] = []`, `patch: Patch | None = None`, `verification: VerificationReport | None = None`, and property `source_dir -> Path` (`workspace or repo`).

- [ ] **Step 1: Write failing tests** in `tests/models/test_models.py`:
  - `test_verification_passes_only_when_required_checks_pass`: `passed` is True for checks `secret_guard/tests/contract` passed + `lint` skipped; False when `contract` is `failed`; False when `contract` is missing; False when `lint` is `error`.
  - `test_patch_applied_reflects_outcomes`: `Patch(diff="", files=[], outcomes=[SiteOutcome(..., status="not_present")]).applied is False`; with one `applied` → True.
  - `test_run_state_source_dir_prefers_workspace`.
  - `test_change_event_round_trips_transforms`: `ChangeEvent(..., transforms=[RenameFieldSpec(from_pointer="/source", to_pointer="/payment_method")])` survives `model_validate_json(model_dump_json())`.
  - In `tests/agents/test_static_agents.py`, `test_static_watcher_carries_transforms_and_guidance`: the AcmePay manifest's event has `transforms == [RenameFieldSpec(from_pointer="/source", to_pointer="/payment_method")]` and `guidance` starting with `"If \`source\` held a card token"`.
- [ ] **Step 2: Run** `uv run pytest tests/models tests/agents -q` → FAIL (import errors).
- [ ] **Step 3: Implement** the models above; `StaticWatcher._event` maps `change.migration.transforms` (`t.rename_field.from_` / `.to`) and `change.migration.guidance`; `StaticAnalyst` scans `state.source_dir` instead of `state.repo` (cache key too).
- [ ] **Step 4: Run** `uv run pytest -q && uv run pyright` → PASS (all S1 tests still green).
- [ ] **Step 5: Commit** `feat(models): add MigrationPlan, Patch and VerificationReport; carry transforms on ChangeEvent`

---

### Task 2: `tools/sandbox.py` — subprocesses and git worktrees

**Files:**
- Create: `src/apimend/tools/sandbox.py`
- Test: `tests/tools/test_sandbox.py`

**Interfaces:**
- Produces:
  - `ENV_ALLOWLIST = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "USERPROFILE")`, `MAX_OUTPUT_BYTES = 1_048_576`, `DEFAULT_TIMEOUT = 60.0`.
  - `class CommandResult(BaseModel): argv: tuple[str, ...]; returncode: int; stdout: str; stderr: str` (frozen).
  - `async def run_command(argv: Sequence[str], *, cwd: Path, timeout: float = DEFAULT_TIMEOUT, env: Mapping[str, str] | None = None) -> CommandResult` — child env is the allowlisted subset of `os.environ` plus `env`; `start_new_session=True`; on timeout kill the process group (`os.killpg(SIGKILL)`) and raise `SandboxError("... timed out after {timeout}s")`; missing executable → `SandboxError`; non-zero exit is **returned**, not raised. Each stream decoded `utf-8`, `errors="replace"`, keeping only the last `MAX_OUTPUT_BYTES`.
  - `async def run_git(args: Sequence[str], *, cwd: Path, timeout: float = DEFAULT_TIMEOUT) -> str` — `run_command(["git", *args])`, raises `SandboxError` (with git's stderr) on non-zero; returns stdout.
  - `@dataclass(frozen=True) class Worktree: git_root: Path; root: Path; repo_dir: Path; base_commit: str`.
  - `async def create_worktree(repo: Path) -> Worktree` — `git rev-parse --show-toplevel` (non-git dir → `SandboxError("<repo> is not inside a git repository")`), base = `git rev-parse HEAD`, path = `Path(tempfile.mkdtemp(prefix="apimend-")) / "worktree"`, `git worktree add --detach <path> HEAD`; `repo_dir = root / repo.resolve().relative_to(git_root)`.
  - `async def remove_worktree(wt: Worktree) -> None` — `git worktree remove --force`, then `rmtree` the temp parent.
  - `@asynccontextmanager async def worktree(repo: Path) -> AsyncIterator[Worktree]` — always removes on exit, including on exceptions.
  - `async def diff(repo_dir: Path) -> str` — `git diff --no-color --no-ext-diff --relative` run in `repo_dir` (paths relative to `repo_dir`, matching `CallSite.file`).
  - `async def changed_files(repo_dir: Path) -> list[str]` — `git diff --name-only --relative`, sorted.
  - `async def commit_branch(wt: Worktree, *, branch: str, files: Sequence[str], message: str) -> str` — validate with `git check-ref-format --branch`; if `git rev-parse --verify --quiet refs/heads/<branch>` succeeds → `SandboxError("branch <branch> already exists")`; `git switch -c <branch>`; `git add -- <files>` (cwd `repo_dir`; only these files); `git -c user.name=apimend -c user.email=apimend@localhost commit -m <message>`; returns `git rev-parse HEAD`.

- [ ] **Step 1: Write failing tests** (a `git_repo(tmp_path)` fixture: `git init -b main`, one committed file under `sub/`, built with `run_git`):
  - `test_run_command_returns_nonzero_without_raising` (`[sys.executable, "-c", "import sys; sys.exit(3)"]` → `returncode == 3`).
  - `test_run_command_timeout_kills_process_group`: child spawns a grandchild `sleep`-loop writing its pid to a file; `timeout=1` raises `SandboxError` matching `"timed out"`; afterwards `os.kill(grandchild_pid, 0)` raises `ProcessLookupError` (poll up to 2 s).
  - `test_run_command_does_not_leak_parent_env`: `monkeypatch.setenv("GITHUB_TOKEN", "x")`; child prints `os.environ.get("GITHUB_TOKEN")` → `"None"`; an `env={"EXTRA": "1"}` var is visible.
  - `test_run_command_missing_executable_raises_sandbox_error`.
  - `test_worktree_maps_subdirectory_and_cleans_up`: `worktree(git_repo / "sub")` yields `repo_dir.name == "sub"`, `(repo_dir / "a.py").exists()`; after exit `wt.root` is gone and `git worktree list` has one line.
  - `test_worktree_is_removed_when_body_raises`.
  - `test_worktree_outside_git_raises`.
  - `test_diff_paths_are_relative_to_repo_dir`: edit `sub/a.py` in the worktree → `diff` contains `"--- a/a.py"`, `changed_files == ["a.py"]`.
  - `test_commit_branch_commits_only_named_files`: edit `a.py`, add stray `junk.txt`; commit `["a.py"]` → branch exists in `git_root`, `git show --name-only --format= <branch>` == `"sub/a.py"`; the user's checkout still on `main` with unchanged content.
  - `test_commit_branch_refuses_existing_branch` (create `apimend/x` first → `SandboxError` matching `"already exists"`; existing branch tip unchanged).
- [ ] **Step 2: Run** `uv run pytest tests/tools/test_sandbox.py -q` → FAIL.
- [ ] **Step 3: Implement** per Interfaces with `asyncio.create_subprocess_exec`.
- [ ] **Step 4: Run** `uv run pytest tests/tools/test_sandbox.py tests/test_architecture.py -q` → PASS.
- [ ] **Step 5: Commit** `feat(tools): add sandbox with isolated subprocesses and git worktrees`

---

### Task 3: `tools/transforms.py` — `rename_field` with libcst

**Files:**
- Modify: `pyproject.toml` (`uv add libcst`)
- Create: `src/apimend/tools/transforms.py`
- Test: `tests/tools/test_transforms.py`

**Interfaces:**
- Consumes: `Location` (models), `SiteStatus` (models.fix).
- Produces:
  - `KWARGS_BY_LOCATION: dict[Location, tuple[str, ...]] = {"request.body": ("json", "data"), "request.query": ("params",)}`.
  - `class SiteEdit(BaseModel): line: int; column: int; status: SiteStatus; detail: str = ""` (frozen).
  - `def rename_field_in_source(source: str, *, sites: Sequence[tuple[int, int]], location: Location, from_pointer: str, to_pointer: str) -> tuple[str, list[SiteEdit]]` — pure. `sites` are 1-based `(line, column)` of the call expression as `CallSite` reports them (libcst `PositionProvider` column is 0-based: match `start.line == line and start.column == column - 1`). One `SiteEdit` per site, in input order.
  - `def apply_rename_field(repo_dir: Path, file: str, **same kwargs) -> list[SiteEdit]` — reads `repo_dir / file`, refuses symlinks and paths resolving outside `repo_dir` (`ToolError`), writes back only if the source changed.
- Rules (the decisions the tests pin):
  - Unsupported `location` (not in `KWARGS_BY_LOCATION`) or pointers with different parents (`/a/b` → `/c/d`) → `ToolError` (that's a `move_field`).
  - Pointer segments are JSON-Pointer-unescaped (`~1` → `/`, `~0` → `~`); nested segments walk nested dict literals / `dict(...)` calls.
  - The argument for the location's kwarg may be: a dict literal; a `dict(k=v)` call; or a local `Name` whose only binding in the enclosing function (or module, if the call is at module level) before the call is one `Assign`/`AnnAssign` of a dict literal or `dict(...)` call — then rename in that binding and in every `name["<from>"] = …` subscript store in the same scope.
  - `unresolved` (source untouched for that site) when: the kwarg value is anything else; the name has more than one binding or is rebound; the dict already contains the `to` key; the key is absent but the dict has a `**spread` or non-literal key; no call at the position.
  - `not_present` when the kwarg is missing or the fully literal dict lacks the key.
  - String keys keep their original quote style and prefix.

- [ ] **Step 1: Write failing before/after tests** — each asserts the exact output string and the status list. `R = dict(location="request.body", from_pointer="/source", to_pointer="/payment_method")`:
  - `test_renames_key_in_json_dict_literal`: `requests.post(URL, json={"amount": 1, "source": tok})` → `"payment_method": tok`, `["applied"]`.
  - `test_keeps_quote_style`: `{'source': s}` → `{'payment_method': s}`.
  - `test_follows_local_name_to_its_dict_literal` (the `charge_async` shape from `examples/sample-repo/acme_shop/checkout.py`, with `await client.post(...)`; site column = column of `client.post`).
  - `test_renames_subscript_stores_on_the_same_name`: `body: dict[str, Any] = {"charge": c}` + `body["source"] = s` + `httpx.post(URL, json=body)` → `body["payment_method"] = s`.
  - `test_renames_dict_call_keyword`: `json=dict(amount=1, source=s)` → `payment_method=s`.
  - `test_nested_pointer`: `/card/source` → `/card/payment_method` in `json={"card": {"source": s}}`.
  - `test_query_location_uses_params`: `location="request.query"`, `params={"source": s}` renamed; a `json=` dict with `source` in the same call untouched.
  - `test_only_the_targeted_call_changes`: two identical calls, site = second → first untouched.
  - `test_not_present_when_literal_lacks_key`, `test_not_present_when_kwarg_missing`.
  - `test_unresolved_for_function_call_payload` (`json=build()`; detail contains `"json"`).
  - `test_unresolved_when_name_is_rebound`, `test_unresolved_when_spread_may_hold_key` (`{"amount": 1, **extra}`), `test_unresolved_when_target_key_exists`, `test_unresolved_when_no_call_at_position`.
  - `test_spread_with_literal_key_still_renames` (the `billing.create_charge` shape: literal `"source"` plus `**({...} if d else {})` → renamed, `applied`).
  - `test_rejects_move_between_parents` and `test_rejects_header_location` → `ToolError`.
  - `test_apply_refuses_symlink_and_path_escape` (`ToolError`), `test_apply_writes_only_on_change` (mtime unchanged for `not_present`).
- [ ] **Step 2: Run** `uv run pytest tests/tools/test_transforms.py -q` → FAIL.
- [ ] **Step 3: Implement** with `libcst.metadata.MetadataWrapper` + `PositionProvider` + `ScopeProvider` (for bindings) and a `CSTTransformer` that rewrites only the resolved nodes.
- [ ] **Step 4: Run** `uv run pytest tests/tools/test_transforms.py -q && uv run pyright` → PASS.
- [ ] **Step 5: Commit** `feat(tools): add libcst rename_field transform for json/data/params payloads`

---

### Task 4: `tools/secret_guard.py`

**Files:**
- Create: `src/apimend/tools/secret_guard.py`
- Test: `tests/tools/test_secret_guard.py`

**Interfaces:**
- Produces:
  - `SecretRule = Literal["literal_credential", "secret_reference_changed", "secret_config_touched"]`.
  - `class SecretViolation(BaseModel): file: str; rule: SecretRule; detail: str` — `detail` names the file/line/pattern or env-var **names**, never a matched value.
  - `def find_violations(diff: str) -> list[SecretViolation]` — parses a unified diff (`--- a/` / `+++ b/` headers, `+`/`-` lines; `/dev/null` for adds/deletes).
  - `def ensure_safe(diff: str) -> None` — raises `SecretGuardError` listing every violation's `file: rule: detail`.
- Rules:
  - `secret_config_touched`: any changed path whose basename matches `.env`, `.env.*`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `id_rsa*`, `id_ed25519*`, `.npmrc`, `.pypirc`, `.netrc`, `credentials*`, `*secret*`; or any path under `.github/workflows/` with an added/removed line containing `secrets.`.
  - `secret_reference_changed`: per file, `Counter` of names in removed lines ≠ in added lines, where names come from `environ[...]`, `environ.get(...)`, `getenv(...)` with a string literal first argument, and `secrets.NAME` (Actions expressions). Moving a reference unchanged (e.g. `token {os.environ['K']}` → `Bearer {os.environ['K']}`) is allowed.
  - `literal_credential` (added lines only): `sk_(live|test)_[0-9A-Za-z]{10,}`, `rk_(live|test)_[0-9A-Za-z]{10,}`, `gh[pousr]_[0-9A-Za-z]{30,}`, `github_pat_[0-9A-Za-z_]{20,}`, `AKIA[0-9A-Z]{16}`, `xox[abposr]-[0-9A-Za-z-]{10,}`, `sk-[A-Za-z0-9_-]{20,}`, `-----BEGIN [A-Z ]*PRIVATE KEY-----`, a string literal `(Bearer|token|Basic) [A-Za-z0-9._~+/=-]{16,}`, and `(?i)(api_?key|secret|password|token)\s*[:=]\s*["'][^"'{}\s]{8,}["']`.

- [ ] **Step 1: Write failing tests** (diffs as inline strings):
  - `test_payload_rename_diff_is_safe` (the `"source"` → `"payment_method"` hunk from `billing.py`) → `[]`.
  - `test_changing_the_api_key_env_var_is_blocked`: `acme_shop/acmepay.py` hunk `os.environ['ACMEPAY_API_KEY']` → `os.environ['ACMEPAY_SECRET']` → one `secret_reference_changed` violation whose detail contains both names.
  - `test_moving_an_unchanged_reference_is_allowed` (`token` → `Bearer` around the same `os.environ[...]`).
  - `test_removing_a_reference_is_blocked`, `test_getenv_and_environ_get_are_tracked`.
  - `test_literal_key_is_blocked_without_echoing_it`: added `API_KEY = "sk_live_abcdefghijklmnop"` → `literal_credential`; `"sk_live_abc" not in violation.detail`.
  - `test_touching_dotenv_is_blocked`, `test_workflow_secret_change_is_blocked`.
  - `test_ensure_safe_raises_secret_guard_error` (message has the file and rule; no secret value).
- [ ] **Step 2: Run** `uv run pytest tests/tools/test_secret_guard.py -q` → FAIL.
- [ ] **Step 3: Implement** with `re` + `fnmatch` + `collections.Counter`.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat(tools): add secret_guard that blocks diffs touching credentials`

---

### Task 5: `tools/checks.py` — run the repo's tests, linter and type checker

**Files:**
- Create: `src/apimend/tools/checks.py`
- Test: `tests/tools/test_checks.py`

**Interfaces:**
- Consumes: `run_command`, `CommandResult` (Task 2); `CheckResult` (Task 1).
- Produces:
  - `TEST_TIMEOUT = 600.0`.
  - `def find_python(repo: Path, explicit: Path | None = None) -> Path` — `explicit` (must exist, else `ToolError`) > `repo/.venv/bin/python` > `repo/.venv/Scripts/python.exe` > `ToolError("no virtualenv found at <repo>/.venv; pass --python")`. `repo` is the **original** repo (the worktree has no `.venv`).
  - `def pythonpath_for(repo_dir: Path, extra: Sequence[Path] = ()) -> str` — `os.pathsep.join([*extra, repo_dir, repo_dir / "src" if it is a dir])`. These precede `.pth` entries, so the worktree's code shadows an editable install of the original checkout.
  - `async def run_tests(python: Path, repo_dir: Path, *, extra_pythonpath: Sequence[Path] = (), extra_args: Sequence[str] = (), env: Mapping[str, str] | None = None, timeout: float = TEST_TIMEOUT) -> CheckResult` — argv `[python, "-m", "pytest", "-q", "-p", "no:cacheprovider", *extra_args]`, cwd `repo_dir`, env `PYTHONPATH=pythonpath_for(...)`, `PYTHONDONTWRITEBYTECODE=1`, plus `env`. Exit 0 → `passed`; 1 → `failed`; 5 → `failed` with summary `"no tests collected"`; other → `error`; `SandboxError` timeout → `error` with summary `"timed out after {timeout:.0f}s"`. `summary` is the counts parsed from the last line matching `(\d+) (passed|failed|errors?|skipped)` (e.g. `"2 passed, 1 failed"`); `details` are up to 20 `FAILED ...` / `ERROR ...` lines.
  - `async def run_lint(python: Path, repo_dir: Path, files: Sequence[str]) -> CheckResult` — `skipped` (`"ruff not configured"`) unless `[tool.ruff]` in `pyproject.toml` (read with `tomllib`) or `ruff.toml`/`.ruff.toml` exists; `skipped` (`"ruff not installed in the repo's environment"`) when stderr contains `No module named ruff`; else `python -m ruff check --no-cache -- <files>`.
  - `async def run_typecheck(python: Path, repo_dir: Path, files: Sequence[str]) -> CheckResult` — mypy if `[tool.mypy]`, `mypy.ini` or `[mypy]` in `setup.cfg`; else pyright if `[tool.pyright]` or `pyrightconfig.json`; else `skipped` `"no type checker configured"`; module-missing → `skipped` like lint. Runs `python -m mypy -- <files>` / `python -m pyright <files>`.

- [ ] **Step 1: Write failing tests** (mini repos written into `tmp_path`, run with `Path(sys.executable)`; apimend's dev env has pytest and ruff):
  - `test_find_python_prefers_explicit_then_venv`, `test_find_python_without_venv_raises`.
  - `test_run_tests_passing_suite` → `passed`, summary `"2 passed"`.
  - `test_run_tests_failing_suite` → `failed`, a detail line starts with `"FAILED test_x.py::test_bad"`.
  - `test_run_tests_no_tests_collected_fails`.
  - `test_run_tests_timeout_is_an_error_result` (test sleeps 30 s, `timeout=2` → `error`, summary contains `"timed out"`).
  - `test_run_tests_imports_code_from_repo_dir_first`: mini repo with `src/pkg/__init__.py` (`MARK = "repo"`) and a test asserting `pkg.MARK == "repo"`; a decoy dir with its own `pkg/__init__.py` (`MARK = "decoy"`) is passed as `env={"PYTHONPATH": str(decoy)}` → result `passed` (stands in for an editable install of the original checkout).
  - `test_run_tests_leaves_no_cache_or_bytecode` (no `.pytest_cache` / `__pycache__` in the repo afterwards).
  - `test_lint_skipped_when_not_configured`, `test_lint_fails_on_unused_import_when_configured` (`[tool.ruff]` + `import os` unused → `failed`).
  - `test_typecheck_skipped_when_not_configured`.
- [ ] **Step 2: Run** `uv run pytest tests/tools/test_checks.py -q` → FAIL.
- [ ] **Step 3: Implement** per Interfaces. Caller-supplied `env["PYTHONPATH"]` is appended after `pythonpath_for(...)`.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat(tools): add checks that run the repo's pytest, ruff and type checker`

---

### Task 6: Contract check — request recorder plugin and OpenAPI validation

**Files:**
- Modify: `pyproject.toml` (`uv add openapi-core`; `uv add --dev requests httpx responses respx`), `src/apimend/tools/openapi_spec.py`
- Create: `src/apimend/tools/_contract_recorder.py`, `src/apimend/tools/contract_check.py`
- Test: `tests/tools/test_contract_recorder.py`, `tests/tools/test_contract_check.py`, `tests/tools/test_openapi_spec.py`

**Interfaces:**
- Consumes: `run_tests` (Task 5), `match_path` (`tools/http_resolver.py`), `SpecIndex`, `ContractViolation` / `CheckResult` (Task 1).
- Produces:
  - `openapi_spec.py`: `def load_spec_document(path: Path) -> dict[str, Any]` (the read/parse/`paths`-check half of `load_spec`, same `ToolError` messages); `load_spec` becomes `SpecIndex.from_document(load_spec_document(path))`.
  - `_contract_recorder.py` (**stdlib only**, Python 3.9-compatible syntax, no `apimend` imports — it runs inside the consumer's interpreter): `LOG_ENV = "APIMEND_CONTRACT_LOG"`; pytest hooks `pytest_configure` / `pytest_unconfigure` that, when `LOG_ENV` is set, wrap and restore `requests.Session.send`, `httpx.Client.send`, `httpx.AsyncClient.send` (each only if importable). Each wrapper appends one JSON line `{"client", "method", "url", "headers", "body_b64", "body_captured"}` then calls the original. httpx bodies via `request.content` (`body_captured=false` if the stream is unread). Header values for `authorization`, `proxy-authorization`, `cookie`, `x-api-key`, `api-key` become `"<scheme> <redacted>"` when the value starts with a `[A-Za-z]+ ` scheme word, else `"<redacted>"`; query values whose name matches `(?i)api[_-]?key|token|secret|password|signature` become `<redacted>`. File opened with `os.open(path, O_WRONLY|O_CREAT|O_APPEND, 0o600)`. A recording failure writes `{"error": "<exception type>"}` instead and never breaks the request.
  - `contract_check.py`:
    - `RECORDER_MODULE = "apimend_contract_recorder"`.
    - `class RecordedRequest(BaseModel): client: str; method: str; url: str; headers: dict[str, str]; body: bytes | None; body_captured: bool`.
    - `def install_recorder(directory: Path) -> Path` — writes `importlib.resources.files("apimend.tools").joinpath("_contract_recorder.py")` text to `directory / f"{RECORDER_MODULE}.py"`; returns `directory`.
    - `def read_recordings(log: Path) -> tuple[list[RecordedRequest], int]` — `([], 0)` if the file is missing; second item counts `error` / unparsable lines.
    - `class ContractResult(BaseModel): requests_checked: int; requests_skipped: int; violations: list[ContractViolation]; operations_seen: frozenset[OperationRef]`.
    - `def validate_requests(recordings: Sequence[RecordedRequest], spec: Mapping[str, Any]) -> ContractResult` — only requests whose URL starts with one of `SpecIndex.from_document(spec).servers` count; `body_captured=False` → skipped. Build an object satisfying `openapi_core.protocols.Request` (`host_url`, `path`, `method` lower-case, `body`, `content_type` lower-cased header or `""`, `parameters=RequestParameters(query=ImmutableMultiDict(parse_qsl(query)), header=Headers(headers), cookie=ImmutableMultiDict(), path={})`) and call `OpenAPI.from_dict(spec).unmarshal_request(req).errors` (build `OpenAPI` once). Each error → one `ContractViolation`; `message` = the `schema_errors[*].message` found along the `__cause__` chain joined with `"; "`, else `str(error)` (e.g. `"Path not found for …"`). `operation` = `match_path` against the spec's operations for that method, `None` if unmatched.
    - `async def record_test_run(python: Path, repo_dir: Path, *, timeout: float = TEST_TIMEOUT) -> tuple[CheckResult, list[RecordedRequest], int]` — in a `TemporaryDirectory` outside the repo: `install_recorder`, `run_tests(..., extra_pythonpath=[dir], extra_args=["-p", RECORDER_MODULE], env={LOG_ENV: str(dir / "requests.jsonl")})`, `read_recordings`.

- [ ] **Step 1: Write failing tests.**
  - `tests/tools/test_contract_recorder.py` — a mini consumer project in `tmp_path` whose tests use `responses` (requests), `respx` (httpx sync + `AsyncClient`), and `httpx.post` module API; run via `record_test_run(Path(sys.executable), project)`:
    - `test_records_requests_made_under_responses_and_respx_mocks`: tests result `passed`; 4 recordings; `{(r.client, r.method) …}` matches; `json.loads(body)` equals what the test sent.
    - `test_redacts_credentials_but_keeps_the_scheme`: `Authorization: token secret123` → `"token <redacted>"`, `X-Api-Key: k123` → `"<redacted>"`, `?api_key=abc&limit=5` → recorded URL contains `api_key=%3Credacted%3E&limit=5` (query rebuilt with `urlencode`); neither `"secret123"` nor `"abc"`-valued key appears in the log file's raw text.
    - `test_log_file_is_private` (`stat.S_IMODE(mode) == 0o600`).
    - `test_plugin_is_inert_without_log_env` (run `run_tests` with `-p RECORDER_MODULE` but no `LOG_ENV` → passes, no file).
    - `test_recorder_source_has_no_third_party_imports` (parse `_contract_recorder.py` with `ast`: top-level imports ⊆ stdlib names `{__future__, base64, json, os, re, urllib.parse, typing}`; `requests`/`httpx` only imported inside functions under `try`).
  - `tests/tools/test_contract_check.py` (pure, against `tests/fixtures/acmepay/openapi-2026-11-01.json`, `Authorization: token <redacted>`):
    - `test_valid_charge_passes` (`{"amount": 2000, "currency": "usd", "payment_method": "tok_visa"}` → no violations, `requests_checked == 1`, `operations_seen == {POST /v1/charges}`).
    - `test_old_field_fails_against_new_spec` → messages include `"Additional properties are not allowed ('source' was unexpected)"` and `"'payment_method' is a required property"`.
    - `test_wrong_rename_fails` (`payment_methods`) → message contains `"'payment_methods' was unexpected"`.
    - `test_unknown_path_is_a_violation_with_no_operation` (`GET /v1/nope` → `operation is None`, message contains `"Path not found"`).
    - `test_other_hosts_are_ignored` (`https://example.com/x` → `requests_checked == 0`).
    - `test_uncaptured_body_is_skipped_not_passed` (`requests_skipped == 1`, `requests_checked == 0`).
    - `test_get_and_query_params_validate` (`GET /v1/charges?limit=500` → violation mentioning `limit`).
  - `tests/tools/test_openapi_spec.py`: `test_load_spec_document_returns_the_mapping`.
- [ ] **Step 2: Run** `uv run pytest tests/tools/test_contract_recorder.py tests/tools/test_contract_check.py -q` → FAIL.
- [ ] **Step 3: Implement** per Interfaces (verified API: `openapi_core.OpenAPI.from_dict`, `.unmarshal_request(req).errors`, `openapi_core.datatypes.RequestParameters`, `werkzeug.datastructures.Headers/ImmutableMultiDict`; the request object must expose `body`, not `content`, to satisfy the runtime-checkable protocol).
- [ ] **Step 4: Run** `uv run pytest -q && uv run pyright` → PASS.
- [ ] **Step 5: Commit** `feat(tools): add contract check that records requests under mocks and validates them with openapi-core`

---

### Task 7: Deterministic Planner, Fixer and Verifier

**Files:**
- Modify: `src/apimend/orchestrator/interface.py`
- Create: `src/apimend/agents/planner.py`, `src/apimend/agents/fixer.py`, `src/apimend/agents/verifier.py`
- Test: `tests/agents/test_planner.py`, `tests/agents/test_fixer.py`, `tests/agents/test_verifier.py`

**Interfaces:**
- Consumes: Tasks 1–6.
- Produces (protocols in `interface.py`; agents satisfy them structurally, never importing `orchestrator`):
  - `class Planner(Protocol): async def plan(self, event: ChangeEvent, impact: ImpactReport, state: RunState) -> MigrationPlan: ...`
  - `class Fixer(Protocol): async def fix(self, plans: Sequence[MigrationPlan], state: RunState) -> Patch: ...`
  - `class Verifier(Protocol): async def verify(self, patch: Patch, state: RunState) -> VerificationReport: ...`
  - `StaticPlanner()`: `auto` → `codemod` (reason `"auto: deterministic rename_field transform"`), `assisted` → `llm_edit` (`"assisted: needs an LLM edit (S5)"`), `report_only` → `report_only` (`"report_only: no code fix exists"`); copies `event.operation`, `event.location`, `event.transforms`, `impact.call_sites`.
  - `StaticFixer()`: for `codemod` plans only, groups sites by file and calls `apply_rename_field(state.source_dir, file, …)` per transform; maps `SiteEdit` → `SiteOutcome(change_id=…)`; returns `Patch(diff=await sandbox.diff(dir), files=await sandbox.changed_files(dir), outcomes=…)`. A `ToolError` from the transform → every site of that plan `unresolved` with the error text as `detail`; other plans continue.
  - `StaticVerifier(to_spec: Mapping[str, Any], *, python: Path, test_timeout: float = TEST_TIMEOUT)`: `verify` runs, in order: (1) `secret_guard.find_violations(patch.diff)` — any violation → `secret_guard` `failed` (details = violations), all other checks `skipped` with summary `"blocked by secret guard"`, **no tests run**; (2) `record_test_run` → `tests` check; (3) `validate_requests` → `contract` check: `failed` if violations, else `failed` with `"no test request reached <op>"` for each `plan.operation` (codemod plans in `state.plans`) missing from `operations_seen`, else `passed` with summary `"{n} requests matched the {to_version} spec"`; `error` if tests errored; (4) `run_lint` and `run_typecheck` on `patch.files` (`.py` only). Returns `VerificationReport(checks=[secret_guard, tests, contract, lint, types], contract_violations=…, requests_checked=…)`.

- [ ] **Step 1: Write failing tests.** Shared fixtures in `tests/conftest.py`: `sample_git_repo` (copy of `examples/sample-repo` minus `.venv`/`.pytest_cache`/`__pycache__` into `tmp_path / "repo"`, `git init -b main` + commit via `run_git`), and `sample_python` (`examples/sample-repo/.venv/bin/python`; `pytest.skip` when absent **unless** `APIMEND_REQUIRE_SAMPLE_VENV=1`, then `pytest.fail`). Agent tests that edit files run on `RunState(repo=sample_git_repo, workspace=sample_git_repo)`.
  - `test_planner_routes_by_fixability` (parametrized over the 3 values → strategy + reason).
  - `test_fixer_rewrites_the_three_sample_call_sites`: plan built from the S1 impact (sites at `billing.py:15`, `checkout.py:19`, `checkout.py:33`); `patch.files == ["acme_shop/billing.py", "acme_shop/checkout.py"]`; all 3 outcomes `applied`; diff contains 3 `+…"payment_method"` lines and no `+…"source"`.
  - `test_fixer_skips_non_codemod_plans` (empty diff, no outcomes).
  - `test_verifier_passes_the_correct_fix` (needs `sample_python`): after the Fixer, `report.passed`, `tests` passed, `contract` passed, `requests_checked >= 8`.
  - `test_wrong_rename_passes_mocked_tests_but_fails_contract` (needs `sample_python`): plan with `to_pointer="/payment_methods"` → `tests` passed, `contract` failed, a violation message contains `"'payment_methods' was unexpected"`, `report.passed is False`.
  - `test_unfixed_repo_fails_contract` (needs `sample_python`; empty patch diff but verify anyway) → `contract` failed mentioning `'source' was unexpected`.
  - `test_secret_guard_blocks_api_key_reference_change`: hand-edit `acme_shop/acmepay.py` in the worktree to read `os.environ['ACMEPAY_SECRET']`, `Patch(diff=await diff(dir), …)` → `secret_guard` failed, `tests` skipped with `"blocked by secret guard"`, `passed is False`, and a `python` path that doesn't exist proves no test ran (no `SandboxError`).
  - `test_contract_fails_when_no_test_reaches_the_changed_operation`: delete `tests/test_billing.py` and `tests/test_checkout.py` in the worktree → `contract` failed with summary/details containing `"no test request reached POST /v1/charges"`.
- [ ] **Step 2: Run** `uv run pytest tests/agents -q` → FAIL.
- [ ] **Step 3: Implement** per Interfaces.
- [ ] **Step 4: Run** `uv run pytest -q && uv run pyright` → PASS (with the sample venv present: `uv sync --directory examples/sample-repo`).
- [ ] **Step 5: Commit** `feat(agents): add deterministic Planner, Fixer and Verifier`

---

### Task 8: Pipeline stages, `apimend fix --local`, and the report

**Files:**
- Modify: `src/apimend/orchestrator/pipeline.py`, `src/apimend/cli.py`, `tests/test_cli.py`, `.gitignore` (add `apimend-report.md`)
- Create: `src/apimend/report.py`, `tests/test_report.py`, `tests/test_fix_sample_repo.py`
- Test: `tests/orchestrator/test_pipeline.py`

**Interfaces:**
- Consumes: Tasks 1–7.
- Produces:
  - `Pipeline(*, watcher, analyst, planner: Planner | None = None, fixer: Fixer | None = None, verifier: Verifier | None = None)`; transitions `ANALYZED → _plan → PLANNED` (plans only events whose impact has ≥1 site), `PLANNED → _fix → FIXED` (sets `patch`), `FIXED → _verify → VERIFIED` (sets `verification`; leaves it `None` when `patch.diff == ""`). A transition exists only if its stage implementation was given; `run(state, stop_after=Stage.ANALYZED)` default unchanged.
  - `@dataclass(frozen=True) class FixResult: state: RunState; release_id: str; to_version: str; branch: str | None; commit: str | None`.
  - `async def fix(repo: Path, manifest: Manifest, from_spec: SpecIndex, to_spec: Mapping[str, Any], *, python: Path | None = None, branch: str | None = None) -> FixResult` — same preflight as `scan`, plus targets must exist in `SpecIndex.from_document(to_spec)` (`ManifestError`); `find_python(repo, python)` **before** creating the worktree; `async with sandbox.worktree(repo) as wt`: run the full pipeline on `RunState(repo=repo, workspace=wt.repo_dir)`; if `verification` passed → `commit_branch(wt, branch=branch or f"apimend/{manifest.release.id}", files=patch.files, message=f"fix({provider}): migrate to API {to_version}\n\n" + change ids one per line)`. The returned `RunState` has `workspace=None` (the temp dir is gone).
  - `report.py`: `def render_report(result: FixResult) -> str` — Markdown: `# apimend report: <release_id>`; verdict line `**Verified**` / `**Not verified**` / `Nothing to fix`; `Branch: \`<branch>\` (<commit[:12]>)` or `No branch created.`; per change: id, summary, sunset, guidance, a sites table `file:line:column | client | status | detail`; `## Verification` table `check | status | summary` + details; `## Contract violations` (method, path, message); `## Diff` fenced `diff` — **omitted** when `secret_guard` failed.
  - CLI: `apimend fix REPO --local --manifest M --spec FROM --to-spec TO [--python P] [--branch B] [--report PATH (default apimend-report.md)]`. Without `--local` → `NotImplementedYetError("fix without --local (GitHub mode)", planned_in="S3")`. Always writes the report. Prints one summary line: verified → `Verified: {n} call sites rewritten in {m} files. Branch {branch} ({sha[:12]}). Report: {path}` exit 0; not verified → `Not verified: {failed check names}. No branch created. Report: {path}` exit 1; no sites → `No affected call sites; nothing to fix. Report: {path}` exit 0.

- [ ] **Step 1: Write failing tests.**
  - `tests/orchestrator/test_pipeline.py`: `test_pipeline_runs_plan_fix_verify_with_fakes` (fake stages record calls; final stage `VERIFIED`; verify receives the fixer's `Patch`), `test_pipeline_skips_verification_for_an_empty_patch`, `test_scan_pipeline_still_stops_after_analysis`.
  - `tests/test_report.py`: `test_report_for_verified_run` (contains `**Verified**`, `` `apimend/acmepay-2026-11-01` ``, `acme_shop/billing.py:15:`, `| contract | passed |`, a ```` ```diff ```` block), `test_report_omits_diff_when_secret_guard_failed`, `test_report_lists_contract_violations`.
  - `tests/test_cli.py`: replace the S2 stub test with `test_fix_without_local_is_planned_for_s3` (exit 1, stderr mentions `S3`).
  - `tests/test_fix_sample_repo.py` (S2 acceptance; `sample_python` fixture from Task 7; repo = `sample_git_repo`):
    - `test_fix_rewrites_all_sites_and_verifies_against_the_new_spec`: CLI exit 0; stdout starts `Verified: 3 call sites rewritten in 2 files.`; branch `apimend/acmepay-2026-11-01` exists; `git diff main apimend/acmepay-2026-11-01` touches exactly `acme_shop/billing.py`, `acme_shop/checkout.py`; report has `| tests | passed |` and `| contract | passed |`; `git worktree list` has one entry.
    - `test_fix_with_a_wrong_rename_is_not_verified`: manifest copy with `to: /payment_methods` → exit 1; stdout `Not verified: contract.`; no branch; report contains `'payment_methods' was unexpected` and `| tests | passed |`.
    - `test_fix_leaves_the_users_working_tree_alone`: uncommitted edit to `README.md` before `fix` → still present after, `main` still checked out, `acme_shop/billing.py` in the user's tree still has `"source"`.
    - `test_fix_refuses_to_overwrite_an_existing_branch`: create the branch first → exit 1, stderr contains `already exists`.
- [ ] **Step 2: Run** `uv run pytest tests/orchestrator tests/test_report.py tests/test_cli.py tests/test_fix_sample_repo.py -q` → FAIL.
- [ ] **Step 3: Implement** per Interfaces.
- [ ] **Step 4: Run** `uv run pytest -q && uv run pyright && uv run ruff check . && uv run ruff format --check .` → PASS. Then the demo on a scratch copy (never on this repo): copy `examples/sample-repo` to the scratchpad, `git init`, commit, run `uv run apimend fix <copy> --local --manifest src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml --spec tests/fixtures/acmepay/openapi-2026-05-01.json --to-spec tests/fixtures/acmepay/openapi-2026-11-01.json --python examples/sample-repo/.venv/bin/python` → `Verified: 3 call sites …`.
- [ ] **Step 5: Commit** `feat(cli): implement apimend fix --local with verified local branch and report`

---

### Task 9: Docs, CI and plan checkboxes

**Files:**
- Modify: `docs/design-doc.md` (§7 layout: `models/fix.py`, `tools/transforms.py`, `tools/_contract_recorder.py`, `report.py`; §13 rows), `IMPLEMENTATION_PLAN.md` (S2 ticks + demo command), `README.md` (if it documents commands), `.github/workflows/ci.yml`

- [ ] **Step 1: Design doc §13 rows** (one each): contract recording architecture (stdlib plugin via `PYTHONPATH` + `-p`, records at `Session.send`/`Client.send`/`AsyncClient.send`, credentials redacted to their scheme, validated in apimend with `openapi-core`); contract coverage (a changed operation no test reaches fails the check); consumer interpreter (`--python` > `<repo>/.venv`, worktree + `src/` first on `PYTHONPATH`); sandbox env allowlist; `fix` spec source (`--spec` + `--to-spec` until S6); worktree in a temp dir at `HEAD`, branch `apimend/<release-id>` with only Fixer-changed files, created only when verification passes, report `apimend-report.md`; `secret_guard` rules are diff-based; lint/types only on changed files and only when configured; `ChangeEvent` now carries `transforms` + `guidance`.
- [ ] **Step 2: CI**: in job `check`, add before the tests step `- name: Install sample repo env` / `run: uv sync --locked --directory examples/sample-repo`, and set `env: APIMEND_REQUIRE_SAMPLE_VENV: "1"` on the unit-test step.
- [ ] **Step 3: `IMPLEMENTATION_PLAN.md`**: tick S2 tasks and Done-when items that tests prove; demo becomes the Task 8 command (with `--to-spec`/`--python`, note "until S6").
- [ ] **Step 4: Verify** locally exactly as CI would: `uv sync --locked && uv sync --locked --directory examples/sample-repo && uv run ruff check . && uv run ruff format --check . && uv run pyright && APIMEND_REQUIRE_SAMPLE_VENV=1 uv run pytest && uv run --directory examples/sample-repo pytest` → all pass. (GitHub Actions is blocked by billing on this repo: report local results, never claim CI green.)
- [ ] **Step 5: Commit** `docs: tick S2 in the plan; record contract-check, sandbox and fix decisions`
