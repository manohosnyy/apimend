# S3: Open a Draft PR from a GitHub Action — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `apimend run <repo>` (and the GitHub Action that wraps it) runs the S2 fix-and-verify pipeline, routes every change through the action policy, skips changes that already have an apimend PR or issue, and then pushes a branch and opens one draft PR, opens an issue, or writes only a job summary. Every PR and issue body ends with a hidden `<!-- apimend:meta {...} -->` block.

**Architecture:** `config.py` loads `.apimend.yml`. `orchestrator/policy.py` routes each change to the most conservative of four signals. The `StaticLiaison` (`agents/liaison.py`) turns the run state into `Delivery` models: titles and bodies only, with no I/O. `tools/github.py` is the only code that talks to GitHub. It lists existing items for dedup, pushes with a token passed through git's environment config, and opens draft PRs and issues through the REST API with `httpx`. `orchestrator/github_run.py` sequences everything around the existing `Pipeline`. The Action is a composite `action/action.yml` that calls `apimend run` from a small entrypoint script.

**Tech Stack:** Python 3.11+, Pydantic v2, `httpx` (runtime dependency, pre-approved; already installed transitively through pydantic-ai-slim), `pyyaml`, `typer`, git and a composite GitHub Action.

**Spec:** `IMPLEMENTATION_PLAN.md` §S3, `docs/design-doc.md` (§4 action routing, §7 layout, §8 config, §9 memory and dedup rules, §13), `docs/manifest-spec.md` (§3 fixability routing, §7 trust tiers), `CLAUDE.md` hard rules.

## Global Constraints

- `uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest` must pass. Pyright runs in strict mode.
- `models/` imports nothing from the package. `tools/` never imports `pydantic_ai` or `apimend.agents`. Shell-outs happen only in `tools/sandbox.py`, never with `shell=True`.
- Agents never touch GitHub. The Liaison returns Pydantic `Delivery` models, and only `orchestrator/` calls `tools/github.py`.
- Never auto-merge. `pr` opens a ready-for-review PR and nothing more. No code path calls a merge endpoint.
- The GitHub token never appears in argv, logs, exception messages, `RunState`, or the consumer's test environment (the sandbox's env allowlist already excludes it).
- Memory and metadata hold no code snippets, payloads or secrets. `PRMeta` holds change ids, the release id, the run id and the action.
- Unit tests make no network calls. GitHub is faked with `httpx.MockTransport`, and pushes go to a local bare repository.
- Commits use Conventional Commits and end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Work on branch `feat/s3-github-action`.

## Review Focus

1. **A token that leaks.** A failed push, or a GitHub 4xx, must not put the token into an error message or into argv. → Task 3 `test_push_failure_message_never_contains_the_token`, `test_push_token_is_not_in_argv`.
2. **A rerun after the earlier PR was closed without merge, or after an issue was filed.** No new PR or issue should be opened (design §9: not re-proposed). → Task 5 `test_closed_unmerged_pr_and_issues_also_dedup`.
3. **An unverified fix with `autonomy: pr`.** It never gets pushed or put in a PR; it becomes an issue. → Task 2 `test_unverified_fix_routes_to_issue`, Task 5 `test_failed_verification_opens_an_issue_and_pushes_nothing`.
4. **Hostile text in a manifest or an existing body.** A release id containing `-->` must not break out of the meta comment. A malformed or foreign meta block must not crash dedup. → Task 3 `test_meta_round_trips_and_cannot_close_the_comment`, `test_parse_meta_ignores_malformed_blocks`.
5. **The branch already exists on the remote with no PR.** The push fails cleanly, nothing is opened, and the error names the branch. → Task 5 `test_existing_remote_branch_fails_without_opening_anything`.

---

### Task 1: `.apimend.yml` config

**Files:**
- Create: `src/apimend/config.py`, `src/apimend/models/delivery.py`, `tests/test_config.py`
- Modify: `src/apimend/models/__init__.py`

**Interfaces:**
- Produces: `models/delivery.py`: `Autonomy = Literal["report", "issue", "draft_pr", "pr"]` and `Action = Literal["skip", "report", "issue", "draft_pr", "pr"]`, both exported from `apimend.models`.
- `config.py`: frozen, `extra="forbid"` models:
  - `Budget(max_llm_cost_per_run: float = 2.0 (ge=0), max_repair_rounds: int = 3 (ge=0))`
  - `Conventions(http_client: str | None = None, test_style: str | None = None, notes: list[str] = [])`
  - `ApimendConfig(version: Literal[1] = 1, providers: list[str] = [] (each matches ^[a-z0-9][a-z0-9-]*$), autonomy: Autonomy = "draft_pr", adoption: Literal["off","digest","pr"] = "digest", schedule: Literal["hourly","daily","weekly","manual"] = "daily", models: dict[ModelRole, str] = {} (values match ^[A-Za-z0-9_-]+:\S+$), budget: Budget = Budget(), conventions: Conventions = Conventions())`, where `ModelRole = Literal["default","watcher","analyst","planner","fixer","critic","liaison"]`.
  - `CONFIG_FILE = ".apimend.yml"`. `load_config(path: Path) -> ApimendConfig` raises `ConfigError` for a missing file, invalid YAML, a non-mapping top level, or a validation error. Pydantic's messages are flattened to `<file>: <loc>: <msg>`. An empty file gives the defaults.
  - `find_config(repo: Path, explicit: Path | None = None) -> ApimendConfig`: loads `explicit` if given. Otherwise it loads `<repo>/.apimend.yml` if that file exists, and returns the defaults if not.

- [ ] **Step 1: Write failing tests**: `test_design_doc_example_config_loads` (the §8 YAML with `models.default: openai:gpt-5`, giving autonomy `draft_pr` and budget repair rounds 3), `test_missing_file_uses_defaults`, `test_empty_file_uses_defaults`, `test_unknown_key_is_a_config_error` (the message names the key), `test_bad_autonomy_is_a_config_error`, `test_model_string_must_be_provider_colon_model`, `test_invalid_yaml_is_a_config_error`, `test_explicit_missing_config_is_an_error`.
- [ ] **Step 2: Run** `uv run pytest tests/test_config.py -q`. Expected: FAIL (ImportError).
- [ ] **Step 3: Implement** the models and loaders above.
- [ ] **Step 4: Run** `uv run pytest tests/test_config.py tests/test_architecture.py -q && uv run pyright`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(config): load and validate .apimend.yml`

### Task 2: Action policy

**Files:**
- Create: `src/apimend/orchestrator/policy.py`, `tests/orchestrator/test_policy.py`
- Modify: `src/apimend/models/delivery.py`, `src/apimend/models/__init__.py`

**Interfaces:**
- Consumes: `Action` and `Autonomy` (Task 1); `ChangeEvent`, `Patch` and `VerificationReport` (S2).
- Produces: `models/delivery.py`: `Decision(change_id: str, action: Action, reasons: list[str])`, frozen.
- `policy.py`: `ACTION_ORDER: tuple[Action, ...] = ("skip", "report", "issue", "draft_pr", "pr")`, `most_conservative(*actions: Action) -> Action`, and `route(event: ChangeEvent, *, call_sites: int, patch: Patch | None, verification: VerificationReport | None, autonomy: Autonomy) -> Decision`.
- Rules, each giving a cap and a reason string:
  - zero call sites → `skip` ("no affected call sites"); no other signal is considered.
  - fixability: `auto` → `pr`; `assisted` → `issue` ("assisted: LLM fixes arrive in S5"); `report_only` → `issue`.
  - provenance: `provider` and `community` → `pr`; `generated` → `draft_pr`.
  - verifier: the change has ≥1 `applied` outcome and `verification.passed` → `pr`, capped at `draft_pr` if any of its outcomes is `unresolved`. Otherwise → `issue` ("not verified" / "no site could be rewritten").
  - autonomy → itself.
- The action is `most_conservative` of the caps. `reasons` lists the caps that were binding.

- [ ] **Step 1: Write failing tests**: `test_verified_auto_change_follows_autonomy` (draft_pr → draft_pr, pr → pr, issue → issue, report → report), `test_no_call_sites_is_skip`, `test_report_only_never_exceeds_issue`, `test_generated_tier_is_capped_at_draft_pr` (autonomy pr), `test_unverified_fix_routes_to_issue` (autonomy pr, verification failed), `test_unresolved_sites_cap_at_draft_pr`, `test_assisted_routes_to_issue`, and `test_reasons_name_the_binding_signal`.
- [ ] **Step 2: Run** `uv run pytest tests/orchestrator/test_policy.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** it again. Expected: PASS, and pyright is clean.
- [ ] **Step 5: Commit** `feat(orchestrator): route each change to the most conservative action`

### Task 3: `tools/github.py`: metadata, REST client, push

**Files:**
- Create: `src/apimend/models/memory.py`, `src/apimend/tools/github.py`, `tests/tools/test_github.py`, `tests/github_fake.py`
- Modify: `src/apimend/models/__init__.py`, `src/apimend/errors.py` (`GitHubError(ToolError)`), `src/apimend/tools/sandbox.py` (`run_git(..., env: Mapping[str,str] | None = None)` passes `env` through), `pyproject.toml` (move `httpx` to the runtime dependencies)

**Interfaces:**
- `models/memory.py`: `PRMeta(version: Literal[1] = 1, release: str, run_id: str, action: Literal["issue","draft_pr","pr"], change_ids: list[str])` and `TrackedItem(number: int, kind: Literal["pull_request","issue"], state: Literal["open","closed"], merged: bool, url: str, meta: PRMeta)`. Both are frozen.
- `tools/github.py`:
  - `META_PREFIX = "<!-- apimend:meta "`. `render_meta(meta: PRMeta) -> str` returns `<!-- apimend:meta {json} -->`, with the JSON compact and `<`, `>` and `&` escaped as `<`, `>` and `&`. `parse_meta(body: str | None) -> PRMeta | None` takes the last block and returns None on malformed JSON or a validation error.
  - `LABEL = "apimend"`
  - `class GitHubClient` with `__init__(self, repo: str, token: str, *, api_url: str = "https://api.github.com", transport: httpx.AsyncBaseTransport | None = None)`. `repo` must match `^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$` or it raises `ConfigError`. It is an async context manager (`async with`). Methods:
    - `list_tracked(self) -> list[TrackedItem]`: `GET /repos/{repo}/issues?state=all&labels=apimend&per_page=100`, following `Link: rel="next"` for at most 20 pages. Items without a meta block are dropped. `merged` is true when `pull_request.merged_at` is set.
    - `default_branch(self) -> str`
    - `open_pull_request(self, *, head: str, base: str, title: str, body: str, draft: bool) -> CreatedItem`: `POST /pulls`, then `POST /issues/{n}/labels` with `["apimend"]`.
    - `open_issue(self, *, title: str, body: str) -> CreatedItem`: `POST /issues` with `labels: ["apimend"]`.
    - A non-2xx response raises `GitHubError(f"GitHub {method} {path} failed ({status}): {message}")`, where `message` is GitHub's JSON `message` field cut to 200 chars. Transport errors become `GitHubError` too. Headers are `Authorization: Bearer <token>`, `Accept: application/vnd.github+json` and `X-GitHub-Api-Version: 2022-11-28`.
  - `CreatedItem(number: int, url: str)`, a frozen pydantic model in `tools/github.py`.
  - `async def push_branch(git_root: Path, *, repo: str, branch: str, token: str, server_url: str = "https://github.com") -> None`: runs `git push <server_url>/<repo>.git refs/heads/<branch>:refs/heads/<branch>` (no force) with env `GIT_TERMINAL_PROMPT=0`, `GIT_CONFIG_COUNT=2`, key 0 = key 1 = `http.<server_url>/.extraheader`, value 0 `""` (clears the checkout's persisted header) and value 1 `AUTHORIZATION: basic base64("x-access-token:<token>")`. On failure it raises `GitHubError(f"push of {branch} failed: <git stderr>")`, with every occurrence of the token and of its base64 form replaced by `***`.
- `tests/github_fake.py`: `FakeGitHub` with `transport` (an `httpx.MockTransport`) and in-memory `items`. It supports the five endpoints above and `GET /repos/{repo}` (default branch `main`). It records `requests` (method, path and JSON) and can `fail_next(status, message)`.

- [ ] **Step 1: Write failing tests**: `test_meta_round_trips_and_cannot_close_the_comment` (a release `x --> <b>` round-trips, the rendered string has exactly one `-->`, and it sits at the end), `test_parse_meta_ignores_malformed_blocks` (bad JSON, a wrong version, missing fields), `test_list_tracked_follows_pagination_and_reads_merged`, `test_list_tracked_drops_items_without_meta`, `test_open_pull_request_sends_draft_and_label`, `test_open_issue_sends_label`, `test_http_error_becomes_github_error_without_token`, `test_bad_repo_name_is_config_error`, `test_push_branch_pushes_to_bare_remote` (the `file://` server_url points at a tmp bare repo `owner/name.git`), `test_push_failure_message_never_contains_the_token` (the push is rejected because the remote branch already exists), and `test_push_token_is_not_in_argv` (monkeypatch `sandbox.run_command` to capture argv and env).
- [ ] **Step 2: Run** `uv run pytest tests/tools/test_github.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Run `uv add 'httpx>=0.27'` and `uv remove --dev httpx`.
- [ ] **Step 4: Run** `uv run pytest tests/tools -q && uv run pyright`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(tools): add GitHub client, metadata block and token-safe push`

### Task 4: Templated Liaison

**Files:**
- Create: `src/apimend/agents/liaison.py`, `tests/agents/test_liaison.py`
- Modify: `src/apimend/models/delivery.py`, `src/apimend/models/run.py` (adds `Stage.ROUTED = "routed"`, `decisions: list[Decision] = []` and `deliveries: list[Delivery] = []`), `src/apimend/models/__init__.py`, `src/apimend/orchestrator/interface.py` (the `Liaison` protocol)

**Interfaces:**
- Consumes: `Decision` (Task 2), and `PRMeta` and `render_meta` (Task 3).
- Produces: `models/delivery.py`: `Delivery(kind: Literal["pull_request","issue"], draft: bool, title: str, body: str, change_ids: list[str])`, frozen. The protocol is `Liaison.compose(self, state: RunState) -> list[Delivery]`, and it reads `state.decisions`.
- `StaticLiaison.compose`:
  - Changes routed to `draft_pr` or `pr` become one `pull_request` Delivery. It is a draft unless every one of them is `pr`. The title is `fix(<provider>): migrate to API <to_version>`.
  - Changes routed to `issue` become one `issue` Delivery titled `<provider> API <to_version>: action needed`.
  - `skip` and `report` produce nothing.
  - The body has a summary line, and for each change: its summary, operation, fixability, `Sunset: <date>` if one is set, evidence links as a list, guidance as a quote, a call-site table (`file:line:col | client | status | detail`) and the reasons. It then has a verification table (check, status, summary), contract violations, a line saying apimend never merges, and finally `render_meta(PRMeta(...))` as the last line.
  - Table cells escape `|` and newlines.
  - The Liaison imports `apimend.tools.github` only for `render_meta`, which is a pure function.

- [ ] **Step 1: Write failing tests** on a hand-built `RunState` (AcmePay event, three applied outcomes, passed verification): `test_verified_change_becomes_one_draft_pr_with_evidence` (the body has the sunset `2027-05-01`, the evidence URL, `acme_shop/billing.py:`, `| contract | passed |`, and a meta block whose change id list matches and whose action is `draft_pr`), `test_all_pr_decisions_make_a_ready_pr`, `test_issue_decision_makes_an_issue_not_a_pr`, `test_skip_and_report_make_nothing`, `test_mixed_decisions_make_one_pr_and_one_issue`, and `test_pipe_in_detail_is_escaped`.
- [ ] **Step 2: Run** `uv run pytest tests/agents/test_liaison.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest -q && uv run pyright`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(agents): add templated Liaison with evidence and metadata`

### Task 5: GitHub-mode orchestration

**Files:**
- Create: `src/apimend/orchestrator/github_run.py`, `tests/orchestrator/test_github_run.py`
- Modify: `src/apimend/orchestrator/pipeline.py` (the `Pipeline` gets `liaison: Liaison | None` and `autonomy: Autonomy`, and a VERIFIED → ROUTED step that calls `policy.route` per event and then `liaison.compose`), `src/apimend/orchestrator/__init__.py` if needed

**Interfaces:**
- Consumes: Tasks 1–4, and `sandbox.worktree`, `sandbox.commit_branch` and `sandbox.check_new_branch` (S2).
- Produces: `GitHubTarget(repo: str, token: str, api_url: str = "https://api.github.com", server_url: str = "https://github.com", transport: httpx.AsyncBaseTransport | None = None)`, a frozen dataclass whose `repr` hides the token. `RunResult(state: RunState, release_id: str, opened: list[tuple[Delivery, CreatedItem]], duplicates: dict[str, str], branch: str | None)`, also a frozen dataclass; `duplicates` maps a change id to the URL of the existing item.
- `async def run_github(repo: Path, manifest: Manifest, from_spec: SpecIndex, to_spec: Mapping[str, Any], *, config: ApimendConfig, target: GitHubTarget, python: Path | None = None, test_env: Mapping[str,str] | None = None) -> RunResult`, in this order:
  1. The same preflight as `fix`.
  2. If `config.providers` is set and does not include the manifest's provider, return `RunResult` with no work and a log line.
  3. Dedup: change ids found in `list_tracked()` items in any state, PR or issue, are dropped after the Watcher. Their decision is `skip`, with the reason `already handled in <url>`. If nothing is left, stop there without creating a worktree.
  4. Run the pipeline in a worktree up to `ROUTED`.
  5. For a `pull_request` delivery, `check_new_branch`, `commit_branch` (the policy guarantees a passed verification, and this step asserts it again), `push_branch`, `default_branch()` and `open_pull_request`.
  6. For an `issue` delivery, `open_issue`.
  7. If the PR step fails, the issue is not opened and the error propagates (`GitHubError` or `SandboxError`).
- The existing local `fix()` stays as it is, apart from passing `stop_after=Stage.VERIFIED`, which it already does.

- [ ] **Step 1: Write failing tests** (they use the `sample_git_repo` and `sample_python` fixtures, `FakeGitHub`, and a tmp bare remote): `test_first_run_opens_exactly_one_draft_pr_and_pushes_the_branch` (one PR, `draft=True`, head `apimend/acmepay-2026-11-01`, the remote has the branch, and the meta change ids equal the manifest's), `test_second_run_opens_nothing` (the same FakeGitHub; the second run opens 0 and `duplicates` names the change), `test_closed_unmerged_pr_and_issues_also_dedup`, `test_autonomy_issue_opens_an_issue_and_pushes_nothing`, `test_autonomy_report_writes_nothing_to_github` (only GET requests), `test_failed_verification_opens_an_issue_and_pushes_nothing` (the wrong-field manifest from the S2 tests, autonomy `pr`), `test_existing_remote_branch_fails_without_opening_anything`, and `test_provider_not_in_config_does_nothing`.
- [ ] **Step 2: Run** `uv run pytest tests/orchestrator/test_github_run.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest -q && uv run pyright`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(orchestrator): run the pipeline in GitHub mode with dedup and delivery`

### Task 6: `apimend run` CLI and job summary

**Files:**
- Modify: `src/apimend/cli.py`, `src/apimend/report.py` (`render_summary(result: RunResult) -> str`), `tests/test_cli.py`
- Create: `tests/test_run_cli.py`

**Interfaces:**
- `apimend run REPO --manifest --spec --to-spec [--config PATH] [--github-repo OWNER/NAME] [--python PATH] [--pass-env NAME]... [--summary PATH]`.
  - `--github-repo` defaults to `$GITHUB_REPOSITORY`.
  - The token is read only from `$GITHUB_TOKEN`. If it is missing, the command fails with `ConfigError("GITHUB_TOKEN is not set")`. There is no CLI flag for it.
  - `--summary` defaults to `$GITHUB_STEP_SUMMARY`, and the summary is appended there when that is set.
  - `APIMEND_GITHUB_API_URL` and `APIMEND_GITHUB_SERVER_URL` override the URLs. They exist for GHES and for tests.
- `render_summary` produces Markdown with a heading `apimend: <release-id>` and a table with one row per decision (change id, action, reasons, link to the item that was opened or the existing duplicate). It also includes the verification table when there is one.
- The stdout line is `Opened draft PR <url>`, `Opened PR <url>`, `Opened issue <url>`, or `Nothing opened: <n> duplicate(s), <m> report-only.`, and the exit code is 0. A verification failure that was routed to an issue still exits 0: the issue is the result.
- `fix` without `--local` now raises `ConfigError("GitHub mode is `apimend run`; use `fix --local` for a local branch")`.

- [ ] **Step 1: Write failing tests**: `test_run_requires_github_token`, `test_run_requires_github_repo`, `test_run_opens_draft_pr_and_writes_summary` (FakeGitHub through `APIMEND_GITHUB_API_URL` with a transport patch, the sample repo and the summary file), and `test_fix_without_local_points_to_run` (this replaces the S3-planned test).
- [ ] **Step 2: Run** `uv run pytest tests/test_run_cli.py tests/test_cli.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Tests inject the fake transport by monkeypatching `apimend.cli._github_transport`, which returns `None` in production.
- [ ] **Step 4: Run** `uv run pytest -q && uv run pyright`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(cli): add apimend run for GitHub mode with a job summary`

### Task 7: The GitHub Action

**Files:**
- Create: `action/action.yml`, `action/entrypoint.sh`, `examples/workflows/apimend.yml`, `tests/test_action.py`

**Interfaces:**
- A composite action. Its inputs are `manifest`, `spec` and `to-spec` (all required); `config` (default `.apimend.yml`); `python` (default `.venv/bin/python`); `working-directory` (default `.`); `pass-env` (space-separated names, default empty); and `github-token` (default `${{ github.token }}`).
- Steps:
  1. `astral-sh/setup-uv@v6`.
  2. A `run: "$GITHUB_ACTION_PATH/entrypoint.sh"` step that gets every input through `env:` as `INPUT_*` and gets `GITHUB_TOKEN` from the `github-token` input.
- **No `${{ inputs.* }}` inside any `run:` script** (script injection).
- `entrypoint.sh` is `set -euo pipefail`. It builds an argv array and runs `uv run --project "$GITHUB_ACTION_PATH/.." apimend run "$INPUT_WORKING_DIRECTORY" --manifest … --config … --python … [--pass-env N]…`, and it does not use `eval`.
- The example workflow has `on: schedule: [{cron: "0 6 * * *"}]` and `workflow_dispatch`, plus `concurrency: {group: apimend, cancel-in-progress: false}` and `permissions: {contents: write, pull-requests: write, issues: write}` with no other scopes. The steps are checkout, then `uv sync` for the repo's environment, then `uses: <owner>/apimend/action@main`.

- [ ] **Step 1: Write failing tests**: `test_action_is_composite_with_required_inputs`, `test_action_run_scripts_never_interpolate_inputs`, `test_entrypoint_is_strict_and_has_no_eval`, `test_example_workflow_is_least_privilege_with_concurrency`, and `test_entrypoint_builds_the_expected_argv` (run `entrypoint.sh` with a stub `uv` first on PATH that prints its args, and assert the argv).
- [ ] **Step 2: Run** `uv run pytest tests/test_action.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** The test runs the shell script through `tools/sandbox.run_command`, because only sandbox may shell out, and that applies to tests as well for consistency.
- [ ] **Step 4: Run** it again. Expected: PASS.
- [ ] **Step 5: Commit** `feat(action): add composite GitHub Action and example workflow`

### Task 8: Docs and plan ticks

**Files:**
- Modify: `docs/design-doc.md` (changelog v0.6, the §7 layout adds `orchestrator/github_run.py`, `models/delivery.py` and `tests/github_fake.py`, plus decisions-log rows), `IMPLEMENTATION_PLAN.md` (tick the S3 tasks that are done), `README.md` (the `apimend run` and Action usage).

- [ ] **Step 1:** Add decisions rows for: S3 routing caps (assisted → issue until S5; unresolved → draft_pr; unverified → issue); dedup over every state and kind, keyed by the `apimend` label plus the meta block; one PR and one issue per release; push auth through `GIT_CONFIG_*` env with the checkout header cleared; the Liaison returning `Delivery` with only the orchestrator calling GitHub; specs given as inputs until S6; and `fix` without `--local` pointing to `run`.
- [ ] **Step 2: Run** the full gate: `uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest`. Expected: all pass.
- [ ] **Step 3: Commit** `docs: record S3 decisions; tick S3 in the plan`

The demo repo push (the last S3 task) is outward-facing: it creates a public repository. It is left to the human partner's go-ahead and is not part of this plan's automated tasks.
