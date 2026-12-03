# S5: LLM Fixer, Critic and the Repair Loop — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `assisted` changes get an LLM fix that is verified (tests + contract + secret guard) and reviewed by an independent Critic, with a bounded repair loop; anything that can't be verified ends as an issue, never a bad PR.

**Architecture:** Deterministic first, as in S1–S4. The Planner routes on `fixability` with hard guard rails and consults a model only for `assisted` changes. The LLM Fixer edits the worktree only through a new write tool (`tools/workspace.py`). The Critic gets the diff, the manifest changes and spec excerpts, never the Fixer's output text. The orchestrator owns the repair loop, the budget stop and a codemod-only fallback. Policy caps anything an LLM touched at draft PR.

**Tech Stack:** Python 3.11, pydantic v2, pydantic-ai-slim (`Agent`, `FunctionModel`, `TestModel`), libcst, `ast`, `difflib`, openapi-core. No new runtime dependencies.

**Spec:** `IMPLEMENTATION_PLAN.md` §S5; `docs/design-doc.md` §4, §6, §8, §13; `docs/manifest-spec.md` §3, §6, §11. The decisions below were made by Claude at the owner's request ("let Claude decide") and go into the design doc's decisions log (Task 14).

## Decisions taken for this slice

1. **Secret guard first.** The design doc says its per-line gaps must close "before the S5 LLM Fixer". Python files are also compared on their ASTs (before vs after), alias-aware.
2. **LLM Analyst in `fix` / `run`.** It's on when a model is configured. `fix --local` takes models only from `--model` / `--config` (like `scan`); `run` reads the repo's own `.apimend.yml` (it is the owner's Action).
3. **Draft PR is the ceiling for LLM work.** `assisted` fixability → at most `draft_pr`. Any change with an LLM-found site or an LLM-edited outcome → at most `draft_pr`. An LLM-edited change needs a passed `critic` check.
4. **PR grouping stays one PR per release** (S3 decision). Planner "grouping" means deciding per site: edit it (it goes in the PR) or escalate it (it goes in the issue).
5. **The Fixer edits existing Python files only.** It can't create, delete or rename files, and can't write non-`.py` files. A new test goes into an existing test file. (`git diff` ignores untracked files, and the commit path stages only the files in the diff.)
6. **Repair rounds.** Repair runs only on `failed` tests / contract / lint / types / critic. A secret-guard failure or an `error`-only result ends the loop at once.
7. **Fallback.** When the loop ends unverified (or the budget runs out) and codemod plans exist, the worktree is reset and only the codemods are re-applied and re-verified. Auto changes still get their PR; the LLM changes go to the issue.
8. **Budget stop.** `BudgetExceededError` from any LLM stage is caught by the orchestrator, recorded in `RunState.notes`, and treated as an unverified LLM attempt (fallback as above).
9. **`bump_version`** is implemented for `header` versioning (repo-wide codemod). `path` versioning goes to the LLM. `"*"` operation targets stay unsupported until S9; a version bump is declared per operation.
10. **Fix evals reuse the sample repo's interpreter** (`examples/sample-repo/.venv/bin/python`); eval repos live in `evals/repos/` and are pinned to the 2026-11-01 API shape.

## Global Constraints

- Python 3.11+, full type hints, `uv run pyright` strict passes; `uv run ruff check . && uv run ruff format --check .` pass; `uv run pytest` passes with no network and no real model (`ALLOW_MODEL_REQUESTS = False`).
- `models/` imports nothing from the package; `tools/` never imports `pydantic_ai` or `apimend.agents`; only `agents/base.py` builds models; only `orchestrator/` sequences agents.
- Shell out only via `tools/sandbox.py`; no `shell=True`.
- Every agent returns a Pydantic model. Model text stored anywhere goes through `sanitize()` (`agents/analyst.py`) and is truncated.
- Never log request bodies, headers, tokens, prompts or model responses.
- Repo content given to a model goes inside a `<repo-data>` block it is told never to obey (same `_data()` escaping as the Analyst).
- Commit messages: Conventional Commits, ending with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Work on branch `feat/s5-llm-fixer` (create from `main`). Don't push or open a PR unless the owner asks.

## Review Focus

1. **A Fixer edit that leaves a file unparseable, or edits a file outside the repo's scanned sources**: the edit tool refuses it and the model is told why (ModelRetry). Tested in Task 5.
2. **An LLM claims "applied" for a site whose file it never changed, or whose call no longer exists after the edit**: the outcome is downgraded to `unresolved`. Tested in Task 7.
3. **The model tries to change an API key's env var through an alias or a multi-line call**: the AST guard blocks it. Tested in Task 1.
4. **The budget runs out mid-repair**: no branch or PR with an unverified LLM diff; auto changes still verified via fallback; the report says why. Tested in Task 9.
5. **The Critic prompt is built from a state whose outcome details contain Fixer text**: the text is absent from every Critic request. Tested in Task 8.

---

### Task 1: Secret guard on Python ASTs

**Files:**
- Modify: `src/apimend/tools/secret_guard.py`
- Modify: `src/apimend/tools/sandbox.py` (add `file_at_head`)
- Modify: `src/apimend/agents/verifier.py` (`StaticVerifier.verify` runs both guards)
- Test: `tests/tools/test_secret_guard.py`, `tests/tools/test_sandbox.py`, `tests/agents/test_verifier.py`

**Interfaces:**
- Produces: `find_python_violations(file: str, before: str | None, after: str | None) -> list[SecretViolation]` (rule `secret_reference_changed`; an unparseable side → `uninspectable_change`). Also `async def file_at_head(repo_dir: Path, file: str) -> str | None` (`git show HEAD:./<file>` from `repo_dir`; None if not in HEAD).
- `StaticVerifier.verify`: diff guard + for each `.py` in `patch.files` the AST guard; any violation → `_blocked(...)`.

**Reference extraction (AST, per file):** a multiset of secret references:
- env access: `os.environ[...]`, `os.environ.get(...)`, `os.getenv(...)`, `environ[...]`, `getenv(...)`, including names bound by `from os import environ as E`, `E = os.environ`, `g = os.getenv`, `get = os.environ.get` (module- or function-level single assignment). Literal first arg / subscript → that name; otherwise `<non-literal environment access>`.
- secret-store access: a subscript key or the first string arg of a call, or an attribute name, on a base whose dotted name's last part matches `(?i)^(settings|config|conf|secrets|vault|env)$`, when the key / attribute matches `(?i)(api_?key|secret|password|passwd|token|credential|private_?key)`. Records `settings.ACME_API_KEY`, `config("ACME_TOKEN")`, `secrets["k"]`.

- [ ] **Step 1: Write failing tests** in `tests/tools/test_secret_guard.py`:
  - `test_ast_guard_catches_rename_in_middle_of_multiline_call`: before `os.environ.get(\n    "ACME_KEY",\n    "",\n)`, after `"ACME_KEY_V2"` → one `secret_reference_changed`, detail names `ACME_KEY` and `ACME_KEY_V2`.
  - `test_ast_guard_follows_environ_alias`: `E = os.environ` then `E["A"]` → `E["B"]` → violation.
  - `test_ast_guard_catches_settings_attribute_swap`: `settings.ACME_API_KEY` → `settings.OTHER_API_KEY` → violation.
  - `test_ast_guard_allows_moving_unchanged_reference`: `f"token {os.environ['K']}"` → `f"Bearer {os.environ['K']}"` → `[]`.
  - `test_ast_guard_ignores_non_secret_settings`: `settings.BASE_URL` → `settings.API_URL` → `[]`.
  - `test_ast_guard_unparseable_after_is_uninspectable`.
  - `test_ast_guard_new_file_with_env_access` (`before=None`) → violation.
- [ ] **Step 2: Run** `uv run pytest tests/tools/test_secret_guard.py -q`. Expected: FAIL (`find_python_violations` missing).
- [ ] **Step 3: Implement** `find_python_violations` with an `ast.NodeVisitor` that first collects alias bindings, then references. Add `file_at_head` to `sandbox.py`. Wire both into `StaticVerifier.verify` before the tests run.
- [ ] **Step 4: Test the verifier wiring.** In `tests/agents/test_verifier.py`: `test_verifier_blocks_multiline_env_rename_via_ast` on a git temp repo whose committed file has a multi-line `os.environ.get(` call, with the working-tree edit renaming the key. The report's `secret_guard` check is `failed` and the tests are `skipped`. In `tests/tools/test_sandbox.py`: `test_file_at_head_returns_committed_text_and_none_for_new_file`.
- [ ] **Step 5: Run** `uv run pytest tests/tools tests/agents/test_verifier.py -q`. Expected: PASS.
- [ ] **Step 6: Commit** `feat(tools): compare Python secret references on the AST, not per line`

---

### Task 2: Transform vocabulary in the schema, models and the 2027-03-01 fixtures

**Files:**
- Modify: `src/apimend/registry/schema.py`, `src/apimend/models/change.py`, `src/apimend/models/__init__.py`, `src/apimend/agents/watcher.py`, `src/apimend/orchestrator/pipeline.py` (`check_fix_inputs`)
- Create: `tests/fixtures/acmepay/openapi-2027-03-01.json`, `src/apimend/registry/providers/acmepay/acmepay-2027-03-01.yaml`, `tests/fixtures/manifests/acmepay-version-bump.yaml`
- Test: `tests/registry/test_schema.py`, `tests/models/test_models.py`, `tests/agents/test_static_agents.py`, `tests/registry/test_manifests.py`, `tests/orchestrator/test_pipeline.py`

**Interfaces:**
- Schema (manifest spec §6 names): `add_required_field: {pointer, type, value_hint}`, `replace_operation: {from, to, param_mapping: {} default}` (operation strings, `_OPERATION` pattern), `bump_version: {header?: str, path?: str, from, to}` (exactly one of header/path), `manual: {guidance}`. `Transform = RenameFieldTransform | AddRequiredFieldTransform | ReplaceOperationTransform | BumpVersionTransform | ManualTransform`. Manifest rule: `report_only` changes may contain only `manual` (manifest spec §6 Rules).
- Models (`models/change.py`), discriminated on `transform`:
  - `AddRequiredFieldSpec(transform="add_required_field", pointer: str, type: str, value_hint: str)`
  - `ReplaceOperationSpec(transform="replace_operation", from_operation: OperationRef, to_operation: OperationRef, param_mapping: dict[str, str])`
  - `BumpVersionSpec(transform="bump_version", header: str | None, path: str | None, from_version: str, to_version: str)`
  - `ManualSpec(transform="manual", guidance: str)`
  - `TransformSpec = Annotated[RenameFieldSpec | AddRequiredFieldSpec | ReplaceOperationSpec | BumpVersionSpec | ManualSpec, Field(discriminator="transform")]`
  - `DETERMINISTIC_TRANSFORMS: frozenset[str] = {"rename_field", "replace_operation", "bump_version"}`
- `StaticWatcher._event` maps every transform. `check_fix_inputs` also requires every `replace_operation.to` to be in the to-spec (`ManifestError`).
- Fixtures: `openapi-2027-03-01.json` is a copy of 2026-11-01 with `info.version` `2027-03-01` and these changes:
  - `CreateRefundRequest.required` gains `reason`.
  - `GET /v1/charges/{charge_id}` is removed and `GET /v2/charges/{charge_id}` (`RetrieveChargeV2`, same params and response) is added.
  - `GET /v1/charges` keeps `limit` but caps it at `maximum: 100`, and adds the query param `starting_after` (`^ch_`).
  - The `Acme-Version` header param (if declared) accepts `2027-03-01`.
- Manifest `acmepay-2027-03-01` (from `2026-11-01`, provenance `community`) has three `assisted` changes:
  - `refunds-reason-required`: kind `request-property-became-required`, `POST /v1/refunds`, `request.body`, `/reason`, `add_required_field {pointer: /reason, type: string, value_hint: "one of duplicate, fraudulent, requested_by_customer; use requested_by_customer when the code has no better reason"}`.
  - `charges-retrieve-moved`: kind `api-path-removed-with-deprecation`, `GET /v1/charges/{charge_id}`, `request.path`, pointer `/charge_id`, `replace_operation {from: GET /v1/charges/{charge_id}, to: GET /v2/charges/{charge_id}}`.
  - `list-charges-paginated`: kind `pagination-changed`, `GET /v1/charges`, `request.query`, `limit`, `manual {guidance: "limit is capped at 100; to read every charge, request pages with starting_after=<last charge id> while has_more is true"}`.
- `tests/fixtures/manifests/acmepay-version-bump.yaml`: release `acmepay-2026-11-01` (from 2026-05-01), one `auto` change `acmepay/2026-11-01/version-header`, kind `api-version-released`, target `POST /v1/charges` `request.header` `Acme-Version`, `bump_version {header: Acme-Version, from: "2026-05-01", to: "2026-11-01"}`.

- [ ] **Step 1: Write failing tests:**
  - `test_schema_accepts_each_new_transform` (parametrized over the four YAML shapes above).
  - `test_bump_version_needs_exactly_one_of_header_or_path`.
  - `test_report_only_change_allows_only_manual`.
  - `test_transform_spec_round_trips_by_discriminator` (models).
  - `test_watcher_maps_every_transform_kind`.
  - `test_check_fix_inputs_rejects_replace_operation_target_missing_from_to_spec`.
  - The existing registry tests pick up the new manifest automatically (targets must exist in its from-spec, `openapi-2026-11-01.json`). Check how `test_targets_exist_in_from_version_spec` finds the spec; if it's keyed by from_version, the fixture name already matches.
- [ ] **Step 2: Run** `uv run pytest tests/registry tests/models tests/agents/test_static_agents.py tests/orchestrator/test_pipeline.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the schema, models, watcher mapping, `check_fix_inputs` check and fixtures. Code that reads `transform.from_pointer` (`StaticFixer._apply`, `StaticVerifier._stale`) must now filter with `isinstance(t, RenameFieldSpec)`.
- [ ] **Step 4: Run** `uv run pytest -q && uv run pyright`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(registry): add add_required_field, replace_operation, bump_version and manual transforms`

---

### Task 3: Deterministic `replace_operation` and `bump_version` codemods

**Files:**
- Create: `src/apimend/tools/operation_transforms.py`
- Modify: `src/apimend/agents/fixer.py` (`StaticFixer` dispatches on transform type)
- Modify: `src/apimend/models/fix.py` (`SiteOutcome` gains `by: Literal["codemod", "llm"] = "codemod"`, `after_line: int | None = None`, `after_column: int | None = None`)
- Test: `tests/tools/test_operation_transforms.py`, `tests/agents/test_fixer.py`

**Interfaces:**
- `replace_operation_in_source(source: str, *, sites: Sequence[tuple[int, int]], from_operation: OperationRef, to_operation: OperationRef) -> tuple[str, list[SiteEdit]]` and `apply_replace_operation(repo_dir, file, *, sites, from_operation, to_operation) -> list[SiteEdit]` (same file-safety as `apply_rename_field`: reuse `_safe_path` by moving it to a shared private helper or importing it).
  Rule: the call's URL argument (first positional, or `url=`) must be a string literal or f-string. Its literal text must contain the from-path's static prefix (the text before the first `{`) exactly once. The from and to templates must be equal after that prefix, modulo parameter names. Replace the prefix with the to-path's static prefix. If the method differs, rename `x.<from_method_lower>` → `x.<to_method_lower>`, or rewrite a literal method string in `request("GET", …)`. Anything else → `unresolved` with a detail.
- `bump_version_in_source(source: str, *, header: str, from_version: str, to_version: str) -> tuple[str, list[int]]` (lines edited) and `apply_bump_version(repo_dir: Path, *, header: str, from_version: str, to_version: str) -> list[tuple[str, int]]` (file, line), repo-wide over `iter_python_sources`.
  Rule: rewrite a string literal equal to `from_version` when it is (a) a dict value whose key is a string equal to `header` (case-insensitive), (b) the right side of `x.headers[<header>] = …`, or (c) a module-level constant bound exactly once to `from_version` and used as such a value in the same file. A constant imported via `from m import NAME` from a repo module is followed one hop.
- `StaticFixer`: for each codemod plan, apply each transform. `rename_field` works as today. `replace_operation` is per site. `bump_version` with `header` runs repo-wide once per plan, and each site gets `applied` ("version header updated in f:l") if any edit was made, else `unresolved`. `add_required_field`, `manual` and `bump_version` with `path` make the plan's sites `unresolved` ("needs an LLM edit").

- [ ] **Step 1: Write failing tests** (before/after snippets):
  - `test_replace_operation_rewrites_fstring_path_prefix`: `requests.get(f"https://api.acmepay.example/v1/charges/{cid}")` → `.../v2/charges/{cid}`.
  - `test_replace_operation_changes_method_attribute` (`GET`→`POST`: `.get(` → `.post(`).
  - `test_replace_operation_leaves_helper_built_url_unresolved`: `requests.get(url_for(cid))` → unresolved, source unchanged.
  - `test_replace_operation_refuses_different_suffix_shape`: `/v1/a/{x}` → `/v2/a/{x}/b` → unresolved.
  - `test_bump_version_rewrites_module_constant_used_in_header_dict` on `examples/sample-repo/acme_shop/acmepay.py` text: `ACME_VERSION = "2026-05-01"` → `"2026-11-01"`.
  - `test_bump_version_rewrites_inline_header_literal`.
  - `test_bump_version_ignores_same_literal_elsewhere`: a `"2026-05-01"` used as a date string not tied to the header stays.
  - `test_static_fixer_marks_add_required_field_sites_unresolved` (in `tests/agents/test_fixer.py`).
- [ ] **Step 2: Run** `uv run pytest tests/tools/test_operation_transforms.py tests/agents/test_fixer.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** with libcst (same metadata-wrapper pattern as `transforms.py`).
- [ ] **Step 4: Run** the same. Expected: PASS. Then `uv run pyright`.
- [ ] **Step 5: Commit** `feat(tools): add replace_operation and header bump_version codemods`

---

### Task 4: Verifier checks for the new transforms

**Files:**
- Modify: `src/apimend/tools/contract_check.py`, `src/apimend/agents/verifier.py`
- Test: `tests/tools/test_contract_check.py`, `tests/agents/test_verifier.py`

**Interfaces:**
- `find_missing_fields(recordings, spec, *, operation, location, pointer) -> list[ContractViolation]`: requests to `operation` lacking `pointer` (message `"does not send /reason, which this migration requires"`).
- `find_stale_operations(recordings, spec_from: Mapping, *, from_operation) -> list[ContractViolation]`: requests still matching `from_operation` (matched against the *from* spec's servers and path templates, since the operation may be gone from the to-spec); message `"still calls GET /v1/charges/{charge_id}, which this migration replaces with GET /v2/charges/{charge_id}"`.
- `find_stale_header(recordings, spec, *, operation, header, from_value) -> list[ContractViolation]`.
- `StaticVerifier.__init__` gains `from_spec: Mapping[str, Any] | None = None` (needed for stale operations; when None that check is skipped). `_stale` iterates every plan whose strategy is `codemod` or `llm_edit`, dispatching on transform type. `required` operations = each such plan's operation, except `replace_operation` plans, which require their `to_operation`.

- [ ] **Step 1: Write failing tests** with hand-built `RecordedRequest`s against `openapi-2027-03-01.json`:
  - `test_missing_required_field_is_a_violation`.
  - `test_stale_operation_is_a_violation_even_when_removed_from_to_spec`.
  - `test_stale_version_header_is_a_violation`.
  - `test_verifier_requires_the_replacement_operation_to_be_reached`.
- [ ] **Step 2: Run** `uv run pytest tests/tools/test_contract_check.py tests/agents/test_verifier.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Pipeline `fix()` / `run_github()` pass `from_spec.document` (add `document: Mapping[str, Any]` to `SpecIndex` if it doesn't keep one; check `openapi_spec.py`).
- [ ] **Step 4: Run** `uv run pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(verifier): check required fields, replaced operations and version headers`

---

### Task 5: Workspace write tool and line mapping

**Files:**
- Create: `src/apimend/tools/workspace.py`
- Modify: `src/apimend/tools/repo_files.py` (add `refresh(path: str) -> None` to drop one cached file)
- Test: `tests/tools/test_workspace.py`

**Interfaces:**
- `class Workspace(root: Path)`: `files: RepoFiles` (read side, shared); `replace(path: str, old: str, new: str) -> EditResult`; `edits: int`.
- `EditResult(BaseModel)`: `path`, `first_line`, `last_line` (of the new text in the edited file).
- Refusals (`ToolError`, message safe to show a model):
  - `path` not in `files.files()`, or not `.py`;
  - `old` empty or not found exactly once ("found N times; include more surrounding lines");
  - result fails `ast.parse` ("the edit leaves the file unparseable: <msg> at line N");
  - name matches `SECRET_CONFIG_PATTERNS` (import from `secret_guard`);
  - `len(new) > 20_000`;
  - more than `MAX_EDITS = 60` edits in one Workspace.
- Writes keep the file's newline style. Encoding is utf-8; files that weren't utf-8 never appear in `files()`.
- `map_line(before: str, after: str, line: int) -> int` (in the same module): the 1-based line in `after` that holds `before`'s `line`, via `difflib.SequenceMatcher` opcodes. A line inside a replaced block maps to the start of its replacement; a deleted line maps to the next surviving line.

- [ ] **Step 1: Write failing tests:**
  - `test_replace_edits_unique_text_and_refreshes_reads`.
  - `test_replace_refuses_ambiguous_old_text`.
  - `test_replace_refuses_unparseable_result` (the file is unchanged on disk).
  - `test_replace_refuses_unknown_or_traversal_path` (`../x.py`, `/etc/passwd`, `.venv/...`).
  - `test_replace_refuses_secret_named_file` (`settings_secret.py` matches `*secret*`).
  - `test_edit_budget_is_enforced`.
  - `test_map_line_follows_inserted_lines`.
  - `test_map_line_inside_replaced_block_maps_to_block_start`.
- [ ] **Step 2: Run** `uv run pytest tests/tools/test_workspace.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the same, plus `uv run pytest tests/test_architecture.py -q` (tools must not import agents). Expected: PASS.
- [ ] **Step 5: Commit** `feat(tools): add a sandboxed edit tool for agents`

---

### Task 6: LLM Planner

**Files:**
- Modify: `src/apimend/agents/planner.py`, `src/apimend/models/plan.py`
- Create: `src/apimend/agents/prompts/planner.md`, `src/apimend/agents/repo_tools.py` (move `list_files` / `read_file` / `search_code` / `sanitize` / `_data` out of `analyst.py`; the analyst imports them from here)
- Test: `tests/agents/test_planner.py`

**Interfaces:**
- `FixStrategy = Literal["codemod", "llm_edit", "escalate", "report_only"]`.
- `MigrationPlan` gains `escalated: list[CallSite] = []`, `instructions: list[str] = []`, `llm_glue: bool = False` (codemod plans: unresolved sites may go to the LLM Fixer).
- `repo_tools.py`: `class RepoDeps(Protocol)` with a `files: RepoFiles` property; `READ_TOOLS: list[Tool[Any]]`; `sanitize(text, limit)`; `repo_data(text) -> str`.
- `route(event: ChangeEvent, *, llm: bool) -> tuple[FixStrategy, str]` (pure, no model):
  - `report_only` → `report_only`.
  - `auto` with only deterministic transforms → `codemod`.
  - `auto` with any other transform → `llm_edit` if `llm`, else `escalate`.
  - `assisted` → `llm_edit` if `llm`, else `escalate` ("assisted: no fixer model configured").
- `class PlannerDecision(BaseModel)`: `strategy: Literal["llm_edit", "escalate"]`, `escalate_sites: list[str]` (`file:line`), `steps: list[str]` (≤ 8, each sanitized to 300 chars), `reason: str` (sanitized to 300).
- `class LLMPlanner(*, model: ModelSpec | None, fixer_available: bool, budget: RunBudget, conventions: Conventions)` satisfies the `Planner` protocol.
  - It calls the model only when `route` gives `llm_edit` for an `assisted` change and `model` is set. Otherwise it returns the routed plan (`instructions=[]`).
  - Sites beyond `MAX_LLM_SITES = 20` are escalated ("too many sites for one LLM edit").
  - It can never upgrade a strategy: a decision for a `report_only` or `escalate` route is impossible, because the model is never asked.
  - `escalate_sites` entries that don't match a plan site are ignored.
  - `codemod` plans get `llm_glue=fixer_available`.
  - It raises `BudgetExceededError` unchanged. An `AgentError` falls back to the routed plan, with a note in `reason` ("planner model failed; editing every site").
- Prompt `planner.md`: role; the inputs (change, transforms, guidance, conventions, sites, `<repo-data>` leads); escalate when the guidance needs information the code can't have (business decisions, admin actions, secrets) or a site isn't really affected; steps are concrete edit instructions; untrusted-content rule.

- [ ] **Step 1: Write failing tests:**
  - `test_route_table` (parametrized over the five rows above).
  - `test_planner_without_model_routes_assisted_to_escalate`.
  - `test_planner_llm_escalates_named_site_and_keeps_others` (FunctionModel returning a `PlannerDecision`).
  - `test_planner_never_calls_model_for_report_only_or_auto` (FunctionModel that fails the test if called).
  - `test_planner_caps_sites_at_max`.
  - `test_planner_model_failure_falls_back_to_edit_all`.
  - `test_planner_passes_conventions_into_prompt`.
- [ ] **Step 2: Run** `uv run pytest tests/agents/test_planner.py tests/agents/test_llm_analyst.py -q`. Expected: FAIL (the analyst tests still pass after the move).
- [ ] **Step 3: Implement.** `StaticPlanner` becomes `route(event, llm=False)` plus the plan build (keep the class for callers).
- [ ] **Step 4: Run** `uv run pytest -q && uv run pyright`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(agents): add LLM Planner that routes assisted changes and escalates sites`

---

### Task 7: LLM Fixer

**Files:**
- Modify: `src/apimend/agents/fixer.py`, `src/apimend/models/fix.py`, `src/apimend/tools/openapi_spec.py`
- Create: `src/apimend/agents/prompts/fixer.md`
- Test: `tests/agents/test_fixer.py`, `tests/tools/test_openapi_spec.py`

**Interfaces:**
- `models/fix.py`: `RepairFeedback(BaseModel)`: `round: int`, `failed_checks: list[str]`, `contract_violations: list[str]`, `objections: list[str]`, `test_output: list[str]` (failure lines from the repo's tests).
- `tools/openapi_spec.py`: `operation_excerpt(document: Mapping[str, Any], operation: OperationRef, *, limit: int = 4000) -> str`: the operation's parameters and request-body schema, with in-document `$ref`s inlined (depth ≤ 4), as compact JSON, truncated with `…`. Missing operation → `""`.
- `class FixedSite(BaseModel)`: `file`, `line` (the site line as given), `status: SiteStatus`, `note: str`. `class FixerReport(BaseModel)`: `sites: list[FixedSite]`.
- `class LLMFixer(*, model: ModelSpec, budget: RunBudget, to_spec: Mapping[str, Any], conventions: Conventions)` satisfies `Fixer`, plus `async def repair(self, plans, feedback: RepairFeedback, state: RunState) -> Patch`.
  - `fix`: (1) `StaticFixer` on codemod plans; (2) the LLM sites are every `llm_edit` plan's sites, plus each `llm_glue` codemod plan's `unresolved` sites; (3) one agent run per plan with LLM sites (tools: `READ_TOOLS` + `edit_file(path, old_text, new_text)` wrapping `Workspace.replace`, `ToolError` → `ModelRetry`); (4) build outcomes.
  - Outcome rules: each plan site gets the model's status for `(file, line)`; a site the model didn't report → `unresolved` ("not reported by the fixer"). An `applied` claim whose file isn't in `changed_files` → `unresolved` ("claimed applied but the file is unchanged"). For `applied`, `after_line` = `locate_call(after_source, map_line(before, after, line))[0]` (before from `file_at_head`); no call there → `unresolved` ("call no longer found after the edit"). `note` → `sanitize(note, 200)` into `detail`, `by="llm"`. A glue site replaces its codemod `unresolved` outcome.
  - `repair`: the same agent, a fresh run per LLM plan; the prompt adds the feedback and the current diff of that plan's files (inside `<repo-data>`); the outcomes for those plans are rebuilt; the codemod outcomes are kept.
  - Prompt input (`build_fixer_prompt(event, plan, sites, excerpt, conventions, feedback | None, diff | None) -> str`): change summary, transforms rendered one per line, guidance, planner steps, conventions (`http_client`, `test_style`, notes), sites `file:line (client)`, the to-spec excerpt.
  - `BudgetExceededError` propagates. `AgentError` → that plan's sites `unresolved` ("fixer model failed: …") and the edits it made stay (the Verifier judges them).
- Prompt `fixer.md`: edit only through `edit_file`; make the smallest change; update the tests the change breaks (exact request-body assertions, mocks); follow the conventions; never touch credentials, env var names or secret config; never weaken a test to make it pass; report every listed site; untrusted-content rule.

- [ ] **Step 1: Write failing tests** with a FunctionModel scripting tool calls on a temp git repo (copy of a small fixture repo `tests/fixtures/repos/refunds/` with `refunds.py` + `tests/test_refunds.py`; create it):
  - `test_llm_fixer_applies_edit_and_maps_outcome_line` (edits insert a line above the call; `after_line` = old + 1).
  - `test_llm_fixer_downgrades_claim_without_change`.
  - `test_llm_fixer_downgrades_when_call_disappears`.
  - `test_llm_fixer_marks_unreported_sites_unresolved`.
  - `test_llm_fixer_runs_codemods_first_and_glues_unresolved` (codemod plan with `llm_glue=True`).
  - `test_llm_fixer_repair_prompt_contains_feedback_and_diff`.
  - `test_llm_fixer_note_is_sanitized` (control chars and bidi overrides removed, cut to 200).
  - `test_operation_excerpt_inlines_refs_and_truncates`.
- [ ] **Step 2: Run** `uv run pytest tests/agents/test_fixer.py tests/tools/test_openapi_spec.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest -q && uv run pyright`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(agents): add LLM Fixer that edits through the workspace tool`

---

### Task 8: Critic

**Files:**
- Modify: `src/apimend/agents/verifier.py`, `src/apimend/models/verification.py`
- Create: `src/apimend/agents/prompts/critic.md`
- Test: `tests/agents/test_critic.py`

**Interfaces:**
- `CheckName` gains `"critic"`. `CriticObjection(BaseModel)`: `change_id: str`, `file: str | None`, `line: int | None`, `problem: str`. `VerificationReport.objections: list[CriticObjection] = []`.
- `class CriticReview(BaseModel)`: `accept: bool`, `objections: list[CriticObjection]`.
- `build_critic_prompt(diff: str, events: Sequence[ChangeEvent], excerpts: Mapping[str, str]) -> str`: **its parameters are the only inputs.** It never receives a `Patch`, a `RunState` or outcomes.
- `class LLMCritic(*, model: ModelSpec, budget: RunBudget, to_spec: Mapping[str, Any])` with `async def review(self, diff: str, events: Sequence[ChangeEvent], root: Path) -> CheckResult and list[CriticObjection]` (returns a tuple). It runs with `READ_TOOLS` on `root`. A rejection with no objections counts as one objection ("rejected without a reason"). Text is sanitized (300 chars). `AgentError` → `CheckResult(status="error")`. `BudgetExceededError` propagates.
- `class CriticVerifier(static: StaticVerifier, critic: LLMCritic | None)` satisfies `Verifier`:
  - It runs `static.verify`.
  - If `patch` has any `by="llm"` outcome: when the static checks passed, it runs the critic on `patch.diff` and only the events of changes with LLM outcomes; otherwise it adds `critic` `skipped` ("static checks failed"). With no critic configured it adds `critic` `failed` ("no critic model configured").
  - With no LLM outcomes it adds nothing.
- Prompt `critic.md`: independent reviewer. It decides whether the diff does what the change requires per the manifest and spec: correct values (enums from the spec), every affected path handled, tests updated honestly, not weakened (no deleted assertions, no broadened mocks that hide the change), no unrelated edits, no credential changes. Accept only when there are no blocking problems. Untrusted-content rule.

- [ ] **Step 1: Write failing tests:**
  - `test_critic_reject_becomes_failed_check_with_objections`.
  - `test_critic_accept_passes`.
  - `test_critic_skipped_when_static_checks_fail`.
  - `test_critic_not_run_for_codemod_only_patch`.
  - `test_critic_never_receives_fixer_reasoning`: run `Pipeline` (Planner → `LLMFixer` → `CriticVerifier`) on the fixture repo. The fixer's FunctionModel puts `FIXER-SECRET-REASONING-7c1e` in its text part, in its `note` and in a code comment that it then removes again. The critic's FunctionModel records every message it receives. Assert the marker appears in none of them. Also assert `inspect.signature(build_critic_prompt)` has exactly the parameters `diff, events, excerpts`.
- [ ] **Step 2: Run** `uv run pytest tests/agents/test_critic.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest -q && uv run pyright`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(agents): add the Critic, which reviews only the diff, manifest and spec`

---

### Task 9: Repair loop, budget stop and codemod-only fallback

**Files:**
- Create: `src/apimend/orchestrator/repair.py`
- Modify: `src/apimend/orchestrator/pipeline.py`, `src/apimend/orchestrator/interface.py`, `src/apimend/models/run.py`, `src/apimend/tools/sandbox.py`
- Test: `tests/orchestrator/test_repair.py`, `tests/tools/test_sandbox.py`

**Interfaces:**
- `models/run.py`: `RepairRound(BaseModel)`: `round: int`, `feedback: RepairFeedback`, `passed: bool`. `RunState` gains `repair_rounds: list[RepairRound] = []` and `notes: list[str] = []`.
- `interface.py`: `class RepairingFixer(Fixer, Protocol)`: `async def repair(self, plans, feedback, state) -> Patch`.
- `repair.py`:
  - `feedback_from(report: VerificationReport, round: int) -> RepairFeedback | None`: None when not repairable (secret guard failed, or no check is `failed`). `failed_checks` = `"<name>: <summary>"`; `contract_violations` = `"<METHOD> <path>: <message>"` (≤ 20); `objections` = `"<file>:<line>: <problem>"`; `test_output` = the `tests` check details (≤ 20).
- `sandbox.reset(repo_dir: Path) -> None`: `git checkout -- .` scoped to `repo_dir`, so tracked edits are discarded.
- Pipeline:
  - `Pipeline(..., max_repair_rounds: int = 0)`.
  - The `FIXED` transition becomes fix → verify → repair loop, ending at `VERIFIED`. While not passed and `round < max_repair_rounds` and `feedback_from(...)` is not None and the fixer is `RepairingFixer`, it calls `fixer.repair` → verify again → appends a `RepairRound`.
  - Fallback: if the final report isn't passed and the patch has `by="llm"` outcomes and any plan is `codemod`, it calls `sandbox.reset`, runs `StaticFixer().fix([codemod plans with llm_glue=False])` and verifies again. The LLM plans' sites become `unresolved` ("LLM fix not verified after N repair rounds"). It adds a note ("LLM edits dropped; codemod changes verified on their own").
  - `BudgetExceededError` raised in planning, fixing, repair or verification is caught in `Pipeline.run`. It adds a note `"LLM budget used up during <stage>; LLM work stopped"`; during fixing or verifying it runs the fallback (or, with no codemod plans, keeps a patch with an unverified status). Planning falls back to `route(event, llm=False)` for the remaining events.
  - Decisions: add `route_all(state, autonomy) -> list[Decision]` (used by the routing step; evals use it too).

- [ ] **Step 1: Write failing tests** with fake Fixer/Verifier classes (no models):
  - `test_repair_loop_runs_until_verified` (fails, then passes: one `RepairRound`, final `passed`).
  - `test_repair_loop_stops_at_max_rounds`.
  - `test_secret_guard_failure_is_not_repaired`.
  - `test_feedback_contains_violations_and_objections_but_no_outcome_details`.
  - `test_fallback_reverts_llm_edits_and_keeps_codemods` (temp git repo; final patch has only codemod outcomes, the LLM sites are unresolved, verified).
  - `test_budget_exhaustion_during_fix_stops_cleanly_with_note`.
  - `test_budget_exhaustion_during_planning_escalates_remaining_assisted_changes`.
  - `test_reset_discards_tracked_edits` (sandbox).
- [ ] **Step 2: Run** `uv run pytest tests/orchestrator/test_repair.py tests/tools/test_sandbox.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest -q && uv run pyright`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(orchestrator): add the repair loop, budget stop and codemod-only fallback`

---

### Task 10: Policy, Liaison and report for LLM work

**Files:**
- Modify: `src/apimend/orchestrator/policy.py`, `src/apimend/agents/liaison.py`, `src/apimend/report.py`
- Test: `tests/orchestrator/test_policy.py`, `tests/agents/test_liaison.py`, `tests/test_report.py`

**Interfaces:**
- `route(event, *, call_sites: int, patch, verification, autonomy, llm_found: bool = False) -> Decision`:
  - `assisted` cap → `("draft_pr", "fixability `assisted`: at most a draft PR")`.
  - New `_llm_cap`: any `by="llm"` outcome for the change, or `llm_found` → `("draft_pr", "LLM-assisted change: reviewed as a draft PR")`.
  - `_verifier_cap`: LLM outcomes without a `critic` check that `passed` → `("issue", "LLM edit not accepted by the Critic")`.
  - `route_all` computes `llm_found` from `found_by == "llm"` among the change's sites.
- Liaison: each change section adds `**Edited by:** codemod | LLM | codemod + LLM`. The verification section lists Critic objections (`_cell` + `_mask_values`-free, because they are model text; use `_cell` only). A **Repair rounds** section shows round N: failed checks, and verified yes/no. `notes` are shown under **Notes**.
- Report (`apimend-report.md`): the same Repair rounds and Notes sections; the diff section is unchanged.

- [ ] **Step 1: Write failing tests:**
  - `test_assisted_verified_with_critic_is_draft_pr`.
  - `test_llm_found_site_caps_auto_change_at_draft_pr`.
  - `test_llm_outcome_without_passed_critic_is_issue`.
  - `test_auto_codemod_only_still_gets_pr` (regression).
  - `test_pr_body_shows_repair_rounds_and_objections_escaped`.
  - `test_report_shows_one_repair_round`.
- [ ] **Step 2: Run** `uv run pytest tests/orchestrator/test_policy.py tests/agents/test_liaison.py tests/test_report.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(policy): cap LLM-assisted changes at draft PR and show repair rounds`

---

### Task 11: Wire the LLM stages into `fix` and `run`

**Files:**
- Create: `src/apimend/orchestrator/stages.py`
- Modify: `src/apimend/orchestrator/pipeline.py` (`fix`), `src/apimend/orchestrator/github_run.py`, `src/apimend/cli.py`
- Test: `tests/orchestrator/test_stages.py`, `tests/test_cli.py`, `tests/test_run_cli.py`

**Interfaces:**
- `stages.py`: `@dataclass(frozen=True) class Stages`: `analyst`, `planner`, `fixer`, `verifier`, `budget: RunBudget | None`, `max_repair_rounds: int`.
  - `build_stages(config: ApimendConfig, *, from_spec: SpecIndex, to_spec: Mapping[str, Any], python: Path, test_env: Mapping[str, str] | None, model_override: str | None = None, max_cost: float | None = None, use_llm: bool = True) -> Stages`.
  - Per role it calls `resolve_model(role, config, override)` (`agents/base.py`). With no fixer model: static analyst-or-LLM analyst, `LLMPlanner(model=planner model or None, fixer_available=False)`, `StaticFixer`, `CriticVerifier(static, None)`. With a fixer model: `LLMFixer` + `CriticVerifier(static, LLMCritic(critic model))`. With no critic model resolvable, the critic check fails (so it's an issue, never a PR).
- `pipeline.fix(..., stages: Stages | None = None)` and `run_github(..., stages=...)`: the default `None` builds static stages, so behaviour without a model is unchanged.
- CLI `fix`: `--model`, `--config`, `--max-cost`, `--static` (same help texts and the same "never from the fixed repo's own `.apimend.yml`" rule as `scan`); prints `LLM cost: $…` when a budget exists. CLI `run`: builds stages from `find_config(repo, config)`.

- [ ] **Step 1: Write failing tests:**
  - `test_build_stages_without_models_is_fully_static`.
  - `test_build_stages_with_default_model_builds_llm_roles` (`TestModel` instances via override, check types).
  - `test_fix_cli_ignores_repo_config_models` (the repo has `.apimend.yml` with `models.default`; no `--model` → static, and stderr has the LLM-off note).
  - `test_fix_cli_static_and_model_conflict`.
  - `test_run_uses_repo_config_models` (fake GitHub as in `test_run_cli.py`, with `models.default: test:x`; assert `LLMFixer` was constructed via a monkeypatched `build_stages` spy).
- [ ] **Step 2: Run** `uv run pytest tests/orchestrator/test_stages.py tests/test_cli.py tests/test_run_cli.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Also update `apimend --help` texts.
- [ ] **Step 4: Run** `uv run pytest -q && uv run pyright && uv run ruff check . && uv run ruff format --check .`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(cli): run the LLM Planner, Fixer and Critic in fix and run when a model is configured`

---

### Task 12: End-to-end repair demo test (scripted models)

**Files:**
- Create: `evals/repos/refund-desk/` (see Task 13 for its contents; it's needed here first)
- Test: `tests/test_fix_assisted.py`

The S5 demo (`add_required_field` fixed end-to-end with one visible repair round) must be provable without a real model.

- [ ] **Step 1: Write the test** `test_add_required_field_fixed_after_one_repair_round` on a git copy of `evals/repos/refund-desk` with `--python examples/sample-repo/.venv/bin/python`.
  - The fixer's FunctionModel round 1 adds `"reason": "requested_by_customer"` to the refund body but not to the test assertion, so the repo's exact-JSON test fails.
  - Round 2 (its prompt contains the feedback) updates the test's expected body.
  - The critic's FunctionModel accepts.
  - The planner returns `llm_edit`.
  - Assert: exit 0; the branch exists; the report has `| critic | passed |` and a `## Repair rounds` section with round 1 = `tests: ` failed, then verified; the diff adds `"reason"` to `refunds.py` and the test.
  - Inject the models through `build_stages(..., model_override=...)` by monkeypatching `build_model` to return the FunctionModels per role. If role-specific injection is awkward, give `build_stages` an optional `models: Mapping[ModelRole, ModelSpec]` parameter for tests.
- [ ] **Step 2: Run** `uv run pytest tests/test_fix_assisted.py -q`. Expected: PASS (everything it needs exists after Task 11; failures here are integration bugs to fix now).
- [ ] **Step 3: Commit** `test: prove an assisted add_required_field fix with one repair round end to end`

---

### Task 13: Evals v2 (fix cases)

**Files:**
- Create: `evals/fix_cases.py`, `evals/fix_cases/*.yaml`, `evals/repos/{refund-desk,refund-wrapper,charge-lookup,charge-lookup-async,charge-export}/`
- Modify: `evals/run.py` (`--suite analyst|fix`, default `analyst`), `evals/scoring.py`, `evals/README.md`
- Test: `tests/evals/test_fix_cases.py`, `tests/evals/test_scoring.py`, `tests/evals/test_run.py`

**Repos** (each has `<pkg>/…` and `tests/…`, uses only `requests` / `httpx` / `respx` / `responses` / `pytest`, sends 2026-11-01-shaped requests, and its tests pass against the old shape with the sample-repo interpreter):
- `refund-desk`: `requests.post(".../v1/refunds", json={...})` in two functions; a test asserts the exact JSON body. → `refunds-reason-required`.
- `refund-wrapper`: an `AcmeClient` wrapper (httpx) with `client.post("/v1/refunds", json=build_refund(...))`, the body built in a helper. → `refunds-reason-required` (needs the LLM Analyst).
- `charge-lookup`: `requests.get(charge_url(cid))` with `charge_url` in another module. → `charges-retrieve-moved`.
- `charge-lookup-async`: `httpx.AsyncClient(base_url=settings.API)` and `await c.get(f"/v1/charges/{cid}")`. → `charges-retrieve-moved`.
- `charge-export`: `export_all()` calls `GET /v1/charges?limit=1000` once; the test mocks one page. → `list-charges-paginated` (the contract fails on `limit` > 100; the fix paginates).

**Case format** (`evals/fix_cases/<name>.yaml`): `repo`, `manifest`, `spec`, `to_spec`, `python` (default `examples/sample-repo/.venv/bin/python`), `expect: {change_id: verified | issue}`.

**Interfaces:**
- `FixCase` (pydantic) and `load_fix_cases(directory) -> list[FixCase]`.
- `score_fix_case(case, decisions, verification) -> FixScore`: per expected change, `verified` = decision `draft_pr`/`pr` and `verification.passed` and `critic` passed; `issue` = decision `issue`; a `bad_pr` = decision `draft_pr`/`pr` with an unpassed verification (must stay 0).
- `FixScore`: `expected_verified`, `verified`, `expected_issue`, `issues`, `bad_prs`; `passes` = `verified / expected_verified ≥ 0.80` and `bad_prs == 0` and (`expected_issue == 0` or `issues == expected_issue`). `FIX_TARGET = 0.80`.
- `evals.run --suite fix --model X`: each case runs `pipeline.fix` on a temp git copy of its repo (like the `sample_git_repo` fixture) with `build_stages(ApimendConfig(), model_override=X, max_cost=…)`, then `route_all`. It prints a table: `| model | cases | verified | issues | bad PRs | repair rounds | cost | pass |`.

- [ ] **Step 1: Write failing tests:**
  - `test_every_fix_case_repo_passes_its_own_tests_on_the_old_shape` (runs pytest with the sample interpreter; skipped when it's missing, as in `conftest.sample_python`).
  - `test_every_fix_case_fails_the_contract_without_a_fix` (static stages: verification not passed or no applied sites → issue).
  - `test_fix_scoring_counts_bad_prs`.
  - `test_fix_suite_runs_offline_with_test_model` (`--model test`: everything ends as an issue, exit code 1, no crash).
- [ ] **Step 2: Run** `uv run pytest tests/evals -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the repos, cases, loader, scoring and runner.
- [ ] **Step 4: Run** `uv run pytest -q && uv run pyright && uv run ruff check . && uv run ruff format --check .`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(evals): add fix eval cases scored on contract, tests and Critic`

---

### Task 14: Real-model evals, docs and plan ticks

**Files:**
- Modify: `docs/design-doc.md` (v0.8 changelog, layout additions, decisions log rows for Decisions 1–10 plus the S4 "LLM Analyst scope" row updated), `docs/manifest-spec.md` (only if §6 field names were refined, e.g. `bump_version` `header`/`path`), `IMPLEMENTATION_PLAN.md` (tick S5 tasks and Done-when with evidence), `evals/RESULTS.md` (fix-suite table), `README.md` (if it lists commands)

- [ ] **Step 1:** `set -a; . ~/.config/apimend/eval.env; set +a`, then `uv run python -m evals.run --suite fix --model groq:openai/gpt-oss-120b --model groq:qwen/qwen3.8-27b`. If a free-tier limit hits, run one `--case` at a time; if a provider keeps rate-limiting, switch models rather than adding retry code (owner preference).
- [ ] **Step 2:** If a model is below 80%, inspect the failing cases' reports and improve the prompts or tools. Never loosen cases or scoring. Re-run.
- [ ] **Step 3:** Run the demo: `uv run apimend fix evals/repos/refund-desk --local --manifest src/apimend/registry/providers/acmepay/acmepay-2027-03-01.yaml --spec tests/fixtures/acmepay/openapi-2026-11-01.json --to-spec tests/fixtures/acmepay/openapi-2027-03-01.json --python examples/sample-repo/.venv/bin/python --model groq:openai/gpt-oss-120b`, then read `apimend-report.md`. Record whether a repair round occurred with a real model; the scripted test (Task 12) is the guaranteed proof.
- [ ] **Step 4:** Update the docs and the plan ticks; record the eval results honestly (including failures and rate-limit notes).
- [ ] **Step 5:** Run `uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q`. Expected: all pass.
- [ ] **Step 6: Commit** `docs: record S5 decisions and eval results, tick S5`
