# S9 PR 1: Payload and behavioral transforms Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Manifests can express `change_default`, `change_enum`, `remove_field`, `move_field`, `change_type`, `add_optional_header` and `error_contract_change`. The first four get deterministic codemods; the last three go to the LLM Fixer. Each has a Verifier check where the spec alone can't catch a bad fix.

**Architecture:** The new transforms follow the path `rename_field` already takes:
- the manifest model in `registry/schema.py`;
- the pipeline spec in `models/change.py`, mapped by `agents/watcher._spec`;
- registry field checks in `registry/validation.py`;
- the codemod in `tools/`, dispatched from `StaticFixer`;
- the contract check in `tools/contract_check.py`, dispatched from `verifier.transform_violations`.

The four codemods share one payload walker. It is extracted, unchanged in behavior, from `tools/transforms._RenameAnalysis`, so call lookup, local-name binding and use checks work the same for every payload edit.

**Tech Stack:** Python 3.11+, Pydantic v2, libcst, pytest, PydanticAI `FunctionModel` (tests), the existing eval runner.

**Spec:**
- `docs/manifest-spec.md` §6 (transform vocabulary), §9 (registry CI), §10 (kinds).
- `docs/design-doc.md` §4 and §13.
- `IMPLEMENTATION_PLAN.md` S9.

**S9 split (decided 2026-12-06, the owner left the how to Claude):**
- **PR 1 (this plan):** payload and behavioral transforms.
- **PR 2:** auth. This means `change_auth_header`, `operation: "*"` targets, manifest spec §11 policy (including the draft-PR cap for `auth-flow-changed`), `report_only` admin instructions, and the malicious-`change_auth_header` secret-guard test.
- **PR 3:** SDK. This means a new `rename_symbol` transform (a manifest spec addition), `sdk-symbol-renamed` / `sdk-signature-changed` fixes, the S9 demo, and the final S9 checkboxes.

## Global Constraints

- Hard rules in `CLAUDE.md`:
  - `models/` imports nothing from the package.
  - `tools/` never calls an LLM.
  - Agents edit only through `tools/`.
  - No new runtime dependency.
  - Shell out only via `tools/sandbox.py`.
- `pyright` strict, `ruff check`, `ruff format --check` and `pytest` must pass. Unit tests make no network or model calls.
- Manifest field names are copied from spec §6: `change_default {pointer, from, to, preserve}`, `change_enum {pointer, mapping}`, `remove_field {pointer, replacement_note?}`, `move_field {from, to}` (each a location plus a pointer), `change_type {pointer, from, to, convert?}`, `add_optional_header {name, value_hint}`, `error_contract_change {status, added_codes, removed_codes, related}`.
- Manifests stay `manifest: 0.3.x`. New transforms are additive, so no format version bump.
- A codemod never guesses. If it can't prove the edit is safe, the site is `unresolved` and the file is untouched by that transform. A key or value already in the new state is `not_present`.
- New transforms never apply to `response.*` targets, except `error_contract_change`, which only applies to responses (it carries a status).
- Commits use Conventional Commits and end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **`change_default` where the call already sends the parameter, with any value.** Expect `not_present`, and the value is never overwritten. Test: `test_change_default_keeps_an_explicit_value` (Task 4).
2. **A payload spread with `**other` or built by a helper.** Every new codemod reports `unresolved` and edits nothing. Test: `test_value_codemods_leave_spread_payloads_unresolved` (Task 4) and `test_move_field_leaves_spread_unresolved` (Task 5).
3. **`change_enum` whose value is a variable or constant, not a literal.** Expect `unresolved`, and the constant is not rewritten. Test: `test_change_enum_leaves_computed_values_unresolved` (Task 4).
4. **`remove_field` when the key is also set later (`payload["k"] = v`).** Expect `unresolved`, and nothing is deleted. Test: `test_remove_field_leaves_later_stores_unresolved` (Task 4).
5. **`change_default` on a local bound to `{...} if c else {}`, the sample repo's `list_charges`.** Both branches get the pinned value. Test: `test_change_default_pins_both_branches_of_a_conditional` (Task 4) and the end-to-end Task 8.

---

### Task 1: Transform vocabulary (schema, pipeline specs, watcher mapping)

**Files:**
- Modify: `src/apimend/registry/schema.py` (new transform models; `Transform` union; `Change` validators; module docstring)
- Modify: `src/apimend/models/change.py` (new `*Spec` models; `TransformSpec` union; `DETERMINISTIC_TRANSFORMS`)
- Modify: `src/apimend/models/__init__.py` (exports)
- Modify: `src/apimend/agents/watcher.py` (`_spec`)
- Test: `tests/registry/test_schema.py`, `tests/agents/test_watcher_skeleton.py`

**Interfaces:**
- Produces (schema): `ChangeDefaultTransform`, `ChangeEnumTransform`, `RemoveFieldTransform`, `MoveFieldTransform`, `ChangeTypeTransform`, `AddOptionalHeaderTransform` and `ErrorContractChangeTransform`. Each wraps a model of the same name without `Transform`. The `from` field uses alias `from_`, as `RenameField` does.
- `FieldPointer` pattern `^/?[^/\s]+(/[^/\s]+)*$`. It accepts `limit` and `/limit`, as spec §5's example writes it.
- `JsonScalar = StrictBool | StrictInt | StrictFloat | StrictStr | None`.
- `ChangeDefault(pointer: FieldPointer, from_: JsonScalar, to: JsonScalar, preserve: Literal["explicit_old_value"] = "explicit_old_value")`.
- `ChangeEnum(pointer: FieldPointer, mapping: dict[str, str])`, with at least one entry and no key equal to its value.
- `RemoveField(pointer: FieldPointer, replacement_note: str | None = None)`.
- `FieldRef(location: Literal["request.body", "request.query", "request.header", "request.path"], pointer: FieldPointer)` and `MoveField(from_: FieldRef, to: FieldRef)`, where `from_ != to`.
- `ChangeType(pointer: FieldPointer, from_: SchemaType, to: SchemaType, convert: str | None = None)`. `SchemaType` is the Literal `"string" | "integer" | "number" | "boolean" | "array" | "object"`, and `from_ != to`.
- `AddOptionalHeader(name: str` matching `^[A-Za-z0-9-]+$`, `value_hint: str` with at least 1 character`)`.
- `ErrorContractChange(status: int` in 100–599`, added_codes: list[str] = [], removed_codes: list[str] = [], related: list[str] = [])`, with at least one of `added_codes` / `removed_codes` non-empty.
- Produces (models): `ChangeDefaultSpec(pointer, from_value, to_value, preserve)`, `ChangeEnumSpec(pointer, mapping)`, `RemoveFieldSpec(pointer, replacement_note)`, `MoveFieldSpec(from_location, from_pointer, to_location, to_pointer)`, `ChangeTypeSpec(pointer, from_type, to_type, convert)`, `AddOptionalHeaderSpec(name, value_hint)` and `ErrorContractChangeSpec(status, added_codes, removed_codes, related)`. Each has a `transform: Literal["<name>"] = "<name>"` discriminator. Every `pointer` in a spec is a JSON pointer (leading `/`): the watcher adds it when the manifest omits it.
- `DETERMINISTIC_TRANSFORMS` becomes `{"rename_field", "replace_operation", "bump_version", "change_default", "change_enum", "remove_field", "move_field"}`.

- [ ] **Step 1: Write failing schema tests** in `tests/registry/test_schema.py`.
  - `test_new_transforms_parse_from_yaml`: a change per transform, copying spec §5's `change_default: { pointer: limit, from: 10, to: 100, preserve: explicit_old_value }` and `error_contract_change: { status: 402, added_codes: [card_velocity_exceeded], related: [card_declined] }`, parses.
  - `test_change_default_values_keep_their_json_type`: `from: 10` gives an `int`, `from: "10"` a `str`, and `from: true` a `bool` (never `1`).
  - `test_transform_field_rules`: each case raises `ValidationError`. The cases are `change_enum` with an empty mapping or `{a: a}`, `move_field` with the same `from` and `to`, `change_type` from `integer` to `integer`, `error_contract_change` with no added or removed codes, and `status: 99`.
  - `test_new_request_transforms_reject_response_targets`: `change_default` on `location: response.body` raises.
  - `test_error_contract_change_needs_a_response_target`: on `request.body` it raises; on `response.body` it parses.
  - `test_webhook_targets_still_take_only_payload_shape_change_and_manual`: `remove_field` on a webhook target raises.
- [ ] **Step 2: Run** `uv run pytest tests/registry/test_schema.py -q`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement the schema models and validators.**
  - Extend `_transforms_fit_the_target`: webhook targets keep `payload_shape_change` and `manual` only. On an operation target, the request-side transforms (all of the new ones except `error_contract_change`) need a `request.*` location, and `error_contract_change` needs `response.*`.
  - `rename_field` and `add_required_field` already reject `response.*` in validation; leave that as it is.
- [ ] **Step 4: Write failing watcher tests** in `tests/agents/test_watcher_skeleton.py`.
  - `test_watcher_maps_every_new_transform`: each schema transform maps to its `*Spec`. `change_default` pointer `limit` becomes `/limit` with `from_value == 10`, and `move_field` keeps both locations.
  - `test_deterministic_transforms_include_the_s9_codemods`: checks the set above.
- [ ] **Step 5: Implement the `*Spec` models, the union, `DETERMINISTIC_TRANSFORMS` and `_spec`.** Run `uv run pytest tests/registry tests/agents/test_watcher_skeleton.py tests/models -q`. Expected: PASS.
- [ ] **Step 6:** Run `uv run pyright` and `uv run ruff check .`. Both should be clean. Then commit `feat(registry): S9 payload and behavioral transforms in the manifest schema`.

### Task 2: Registry validation for the new transforms

**Files:**
- Modify: `src/apimend/registry/validation.py` (`_target_problems`)
- Test: `tests/registry/test_validation.py`

**Interfaces:**
- Consumes: Task 1's schema models, plus the existing `request_fields(document, op, location)` and `normalize_pointer(pointer, location)`.
- Produces: problem strings in the existing format, `"{change.id}: {label} {pointer} is not a {location} field of {op} in the {which} spec"`.

These are field-level checks (spec §9 style), each against the target operation:

| transform | must exist |
|---|---|
| `change_default.pointer` | from_version and to_version, at the target location |
| `change_enum.pointer` | from_version and to_version |
| `remove_field.pointer` | from_version |
| `move_field.from` | from_version, at `from.location` |
| `move_field.to` | to_version, at `to.location` |
| `change_type.pointer` | from_version and to_version |
| `add_optional_header.name` | to_version, as a `request.header` field (case-insensitive) |

`error_contract_change` gets no field check.

- [ ] **Step 1: Write failing tests** (they use the acmepay fixtures).
  - `test_change_default_pointer_checked_in_both_specs`: `limit` on `GET /v1/charges` gives no problem, and `/page_size` gives two (from and to).
  - `test_remove_field_pointer_checked_in_from_spec`: `/source` on `POST /v1/charges` gives no problem for 2026-05-01 → 2026-11-01.
  - `test_move_field_checks_each_side_in_its_own_spec_and_location`.
  - `test_add_optional_header_must_be_a_to_version_header`: `Idempotency-Key` on `POST /v1/charges` gives none, and `X-Nope` gives one.
- [ ] **Step 2: Run** `uv run pytest tests/registry/test_validation.py -q`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement** by extending the `check(...)` loop in `_target_problems`. `move_field` calls `request_fields` for its own locations.
- [ ] **Step 4: Run** `uv run pytest tests/registry -q`. Expected: PASS. Also run `uv run apimend registry check`. Expected: unchanged output, and the current registry stays clean.
- [ ] **Step 5: Commit** `feat(registry): validate S9 transform fields against the specs`.

### Task 3: Extract the payload walker (no behavior change)

**Files:**
- Modify: `src/apimend/tools/transforms.py`
- Test: `tests/tools/test_transforms.py` (unchanged; it must stay green)

**Interfaces:**
- Produces: `class PayloadAnalysis` (public, in `tools/transforms.py`). It is built with `PayloadAnalysis(wrapper: MetadataWrapper, *, kwargs: tuple[str, ...], segments: list[str])` and offers `site(line, column, edits) -> SiteEdit`. Subclasses override these hooks:
  - `keys(self) -> frozenset[str]`: the last-level keys whose reads elsewhere make a local name unsafe. Today `_check_uses` uses `{from_key, to_key}`.
  - `edit_in(self, node: cst.BaseExpression, edits: NodeEdits, *, extra_keys: bool) -> SiteStatus`: the edit inside the mapping that holds the pointer's last segment. Today this is `_rename_in`.
  - `on_store(self, name: str, key: cst.SimpleString | None, store: cst.Subscript, edits: NodeEdits) -> str`: handles `name["k"] = v` / `del name["k"]`. It returns `"applied"`, `"unknown"` or `""`; today this is `_subscript_stores`' per-key branch.
  - `on_missing_parent(self, segment: str, *, unknown: bool) -> SiteStatus`: a parent segment is absent. Today: `unknown` means unresolved, otherwise `not_present`.
  - `on_no_argument(self, call: cst.Call, edits: NodeEdits) -> SiteStatus`: no payload kwarg on the call. Today: `**kwargs` means unresolved, otherwise `not_present`.
  - `follow_conditionals: bool = False`: when True, a value `A if c else B` where both A and B are mappings counts as a mapping. The walk and edit run on both branches, and the worst status wins (`unresolved` > `applied` > `not_present`). Rename leaves it False, so its behavior is unchanged.
- `_RenameAnalysis` becomes `PayloadAnalysis`' subclass with its current logic in the hooks. `rename_field_in_source` is unchanged.

- [ ] **Step 1: Run** `uv run pytest tests/tools/test_transforms.py -q` and record the pass count. This is the baseline.
- [ ] **Step 2: Refactor** into `PayloadAnalysis` plus hooks, moving code rather than rewriting it.
- [ ] **Step 3: Run** the same command. Expected: the same pass count, no test edits. Then run `uv run pytest -q -x` and `uv run pyright`. Expected: all PASS.
- [ ] **Step 4: Commit** `refactor(tools): extract the payload walker from rename_field`.

### Task 4: Codemods `change_default`, `change_enum`, `remove_field`

**Files:**
- Create: `src/apimend/tools/value_transforms.py`
- Test: `tests/tools/test_value_transforms.py`

**Interfaces:**
- Consumes: `PayloadAnalysis`, `KWARGS_BY_LOCATION`, `NodeEdits`, `ApplyEdits`, `SiteEdit`, `safe_path` and `pointer_segments` from Task 3 / `tools/transforms.py`.
- Produces. Each `*_in_source` returns `(new_source, edits)`. Each `apply_*(repo_dir: Path, file: str, *, sites, location, ...) -> list[SiteEdit]` writes the file only if it changed (mirroring `apply_rename_field`). A `location` outside `KWARGS_BY_LOCATION` raises `ToolError`.
  - `change_default_in_source(source: str, *, sites: Sequence[tuple[int, int]], location: Location, pointer: str, value: str | int | float | bool | None) -> tuple[str, list[SiteEdit]]`
  - `change_enum_in_source(source, *, sites, location, pointer, mapping: Mapping[str, str])`
  - `remove_field_in_source(source, *, sites, location, pointer)`
  - The three `apply_` counterparts.
- `python_literal(value: str | int | float | bool | None) -> str`: emits `True`/`False`/`None`, `repr` for numbers, and a double-quoted string for `str` (via `json.dumps`, valid Python for these values).

Behavior (all three set `follow_conditionals = True`):
- **`change_default`** inserts `"<key>": <old value>` into the mapping, or `key=<value>` into a `dict(...)` call when the key is an identifier; otherwise the site is unresolved.
  - If the key is already sent, the site is `not_present` ("already sends `limit`").
  - With no payload kwarg on a `request.query` site, it adds `params={"limit": 10}` as the last keyword, unless the call has `**kwargs` (then `unresolved`). The same case on `request.body` is `unresolved`: adding a body is not pinning a default.
  - A missing parent segment is `unresolved`.
  - A subscript store of the key counts as already sent.
- **`change_enum`** rewrites a string-literal value found in `mapping`, keeping the quote style (`renamed_string`).
  - A literal not in `mapping` is `not_present`.
  - Any non-literal value is `unresolved` ("`reason` is computed").
  - `name["k"] = "<old>"` is rewritten the same way.
- **`remove_field`** deletes the dict element or `dict(...)` keyword, keeping the remaining commas and formatting valid. An absent key is `not_present`. A subscript store or `del` of the key is `unresolved`.

- [ ] **Step 1: Write failing before/after tests** (inline snippets, `requests.get/post`).
  - `test_change_default_pins_the_old_value_in_a_literal`: `requests.get(URL, params={"customer": c})` becomes `requests.get(URL, params={"customer": c, "limit": 10})`, `applied`.
  - `test_change_default_adds_params_when_absent`: `requests.get(URL)` becomes `requests.get(URL, params={"limit": 10})`.
  - `test_change_default_keeps_an_explicit_value`: `params={"limit": 50}` is unchanged, `not_present`.
  - `test_change_default_pins_both_branches_of_a_conditional`: the snippet `params = {"customer": customer} if customer else {}` followed by `session.get(URL, params=params)` becomes `{"customer": customer, "limit": 10} if customer else {"limit": 10}`.
  - `test_change_default_on_body_without_payload_is_unresolved`.
  - `test_change_enum_rewrites_a_literal`: `json={"reason": "requested_by_customer"}` with mapping `{"requested_by_customer": "customer_request"}` becomes `"customer_request"`, keeping single quotes when the source used them.
  - `test_change_enum_leaves_computed_values_unresolved`: `json={"reason": REASON}` is unchanged and `unresolved`, and the constant line is unchanged.
  - `test_change_enum_other_literal_is_not_present`.
  - `test_remove_field_drops_the_key`: `json={"amount": 1, "legacy": True, "currency": "usd"}` becomes `json={"amount": 1, "currency": "usd"}`. A one-key dict becomes `{}`, and a `dict(a=1, legacy=2)` call becomes `dict(a=1)`.
  - `test_remove_field_leaves_later_stores_unresolved`: `payload = {...}; payload["legacy"] = x; requests.post(URL, json=payload)` is unchanged and `unresolved`.
  - `test_value_codemods_leave_spread_payloads_unresolved`: parametrized over the three codemods, `json={**base}` / `params={**base}` is `unresolved` and unchanged.
  - `test_value_codemods_follow_a_once_bound_local`: as `rename_field` already does.
  - `test_python_literal`: `None` gives `None`, `True` gives `True`, `10` gives `10`, `1.5` gives `1.5`, and `"a"` gives `"a"`.
- [ ] **Step 2: Run** `uv run pytest tests/tools/test_value_transforms.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement** three `PayloadAnalysis` subclasses plus the public functions.
- [ ] **Step 4: Run** the same command. Expected: PASS. Also run `uv run pytest tests/tools/test_transforms.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(tools): change_default, change_enum and remove_field codemods`.

### Task 5: Codemod `move_field`

**Files:**
- Modify: `src/apimend/tools/value_transforms.py`
- Test: `tests/tools/test_value_transforms.py`

**Interfaces:**
- Produces: `move_field_in_source(source, *, sites, from_location: Location, from_pointer: str, to_location: Location, to_pointer: str) -> tuple[str, list[SiteEdit]]` and `apply_move_field(repo_dir, file, *, sites, from_location, from_pointer, to_location, to_pointer) -> list[SiteEdit]`.

Behavior: the move is deterministic only for **inline** mappings at the call.
- The source must be a dict literal or a `dict(...)` passed directly as the `from_location` kwarg. Otherwise (a name, a helper, a spread) the site is `unresolved`. A missing source key is `not_present`.
- The destination kwarg must be an inline mapping, or absent. When absent it is created: `params=` for query, and for body `json=` unless the call already has `data=` (then `data=`). The destination must not already hold the key (otherwise `unresolved`). Its parent segments must already exist inline, or be top-level.
- The value expression moves verbatim (same call, same scope).
- Both locations must be in `KWARGS_BY_LOCATION`. Header and path moves raise `ToolError` (the Fixer turns that into `unresolved`).

- [ ] **Step 1: Write failing tests.**
  - `test_move_field_query_to_body`: `requests.post(URL, params={"customer": c}, json={"amount": 1})` becomes `requests.post(URL, params={}, json={"amount": 1, "customer": c})`.
  - `test_move_field_creates_the_destination`: `requests.post(URL, params={"customer": c})` becomes `requests.post(URL, params={}, json={"customer": c})`.
  - `test_move_field_into_a_nested_body_key`: `/customer` to `/billing/customer` when `"billing": {...}` is inline.
  - `test_move_field_leaves_spread_unresolved`.
  - `test_move_field_from_a_local_name_is_unresolved`.
  - `test_move_field_destination_already_set_is_unresolved`.
  - `test_move_field_header_location_raises`.
- [ ] **Step 2: Run** `uv run pytest tests/tools/test_value_transforms.py -q -k move`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat(tools): move_field codemod for inline payloads`.

### Task 6: StaticFixer dispatch

**Files:**
- Modify: `src/apimend/agents/fixer.py` (`StaticFixer.apply` / `_per_file`, module docstring)
- Test: `tests/agents/test_fixer.py`, `tests/agents/test_planner.py`

**Interfaces:**
- Consumes: Task 4/5's `apply_change_default`, `apply_change_enum`, `apply_remove_field` and `apply_move_field`, plus Task 1's specs.
- `_per_file` accepts `RenameFieldSpec | ReplaceOperationSpec | ChangeDefaultSpec | ChangeEnumSpec | RemoveFieldSpec | MoveFieldSpec`.
- `ChangeTypeSpec`, `AddOptionalHeaderSpec` and `ErrorContractChangeSpec` keep falling through to "`<name>` needs an LLM edit". The Planner already routes them to `llm_edit`, because they are not in `DETERMINISTIC_TRANSFORMS`.
- A webhook location (`payload`/`header`) on these specs is `unresolved`, as with `rename_field` today.

- [ ] **Step 1: Write failing tests.**
  - `test_static_fixer_applies_change_default` (on a `tmp_path` repo with a `requests.get` site): `outcome.status == "applied"`, and the file contains `"limit": 10`.
  - `test_static_fixer_applies_enum_remove_and_move` (one parametrized test).
  - `test_planner_routes_auto_change_default_to_codemod` and `test_planner_routes_change_type_to_llm_edit` (with `llm=True`) / `escalate` (with `llm=False`).
- [ ] **Step 2: Run** `uv run pytest tests/agents/test_fixer.py tests/agents/test_planner.py -q`. Expected: the new tests FAIL; the Planner ones may already pass, so keep them as pins.
- [ ] **Step 3: Implement the dispatch.**
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat(agents): StaticFixer applies the S9 payload codemods`.

### Task 7: Verifier checks for the new transforms

**Files:**
- Modify: `src/apimend/tools/contract_check.py`
- Modify: `src/apimend/agents/verifier.py` (`transform_violations`)
- Test: `tests/tools/test_contract_check.py`, `tests/agents/test_verifier.py`

**Interfaces:**
- `find_stale_fields(..., replacement: str | None)`: `None` gives the message `still sends {pointer}, which this migration removes`. Existing callers pass a string and keep their message.
- New: `find_stale_values(recordings, spec, *, operation: OperationRef, location: str, pointer: str, mapping: Mapping[str, str]) -> list[ContractViolation]`. It flags requests whose value at `pointer` (body JSON or form, or a query parameter) is a key of `mapping`. Message: `still sends {pointer}={value!r}, which this migration renames to {mapping[value]!r}`.
- New: `find_missing_header(recordings, spec, *, operation: OperationRef, header: str) -> list[ContractViolation]`. Header names are compared case-insensitively. Message: `does not send the {header} header, which this change adds`.
- `transform_violations` dispatch:

| transform | checks |
|---|---|
| `ChangeDefaultSpec` | `find_missing_fields` at the plan location |
| `ChangeEnumSpec` | `find_stale_values` |
| `RemoveFieldSpec` | `find_stale_fields(replacement=None)` |
| `MoveFieldSpec` | `find_stale_fields` at its from location/pointer (`replacement=to_pointer`), plus `find_missing_fields` at its to location/pointer, when that location is body or query |
| `AddOptionalHeaderSpec` | `find_missing_header` |
| `ChangeTypeSpec`, `ErrorContractChangeSpec` | no extra check. `change_type` is covered by `validate_requests` against a typed to-spec; error handling is covered by tests and the Critic |

These checks are the before/after tests of the three LLM-only transforms. A recording of the old code must fail and one of the fixed code must pass (decision row in Task 9).

- [ ] **Step 1: Write failing tests** with `RecordedRequest` fixtures like the existing ones.
  - `test_find_stale_values_flags_old_enum_values` (body and query).
  - `test_find_missing_header_is_case_insensitive`.
  - `test_find_stale_fields_removal_message`.
  - `test_transform_violations_covers_each_new_transform`: a parametrized before/after pair per transform. The before recording gives at least one violation, the after recording gives none.
  - `test_change_type_before_after_is_caught_by_validate_requests`: an integer `amount` against a to-spec that types it `string` gives a violation; `"1000"` gives none.
- [ ] **Step 2: Run** `uv run pytest tests/tools/test_contract_check.py tests/agents/test_verifier.py -q`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat(verifier): contract checks for the S9 payload transforms`.

### Task 8: Reviewer notes in PRs, and the sample-repo acceptance test

**Files:**
- Modify: `src/apimend/agents/liaison.py` (`_change_section`)
- Create: `tests/fixtures/manifests/acmepay-default-limit.yaml`
- Test: `tests/agents/test_liaison.py`, `tests/test_fix_sample_repo.py`

**Interfaces:**
- New `_transform_notes(event: ChangeEvent) -> list[str]` in `liaison.py`. Its lines go right after the guidance quote, each passed through `_cell` / `_code`:
  - `ChangeDefaultSpec`: `**New default:** \`{pointer}\` changes from \`{from}\` to \`{to}\`; this PR sends \`{from}\` explicitly so behavior stays the same. Drop it to adopt the new default.` (Spec §6 rule: "the PR body tells the reviewer the new default exists.")
  - `RemoveFieldSpec` with a note: `**Removed:** \`{pointer}\`: {replacement_note}`.
  - `ChangeTypeSpec`: `**Type change:** \`{pointer}\` {from} → {to}` plus ` ({convert})` when given.
  - `ErrorContractChangeSpec`: `**Errors:** HTTP {status}: added {codes}; removed {codes}; related {codes}`, listing only the non-empty parts.
- Fixture manifest: provider `acmepay`, release 2026-05-01 → 2026-11-01, provenance `community`, one change `acmepay/2026-11-01/list-charges-default-limit`. That change has kind `default-value-changed`, category `behavioral`, severity `warn`, target `GET /v1/charges` `request.query` `limit`, fixability `auto`, and the transform `change_default: { pointer: limit, from: 10, to: 100, preserve: explicit_old_value }`.

- [ ] **Step 1: Write failing tests.**
  - `test_pr_body_explains_a_pinned_default`: the body contains `**New default:**` and `from \`10\` to \`100\``.
  - `test_pr_body_lists_error_contract_codes`.
  - `test_fix_pins_the_old_default_and_verifies` (in `tests/test_fix_sample_repo.py`, with the existing `_fix(..., manifest=...)` helper). Exit code 0, stdout starts with `Verified:`. The diff of `acme_shop/billing.py` contains `{"customer": customer, "limit": 10} if customer else {"limit": 10}`. The report contains `| contract | passed |`.
- [ ] **Step 2: Run** `uv run pytest tests/agents/test_liaison.py tests/test_fix_sample_repo.py -q -k "default or error_contract"`. Expected: FAIL.
- [ ] **Step 3: Implement `_transform_notes` and add the fixture manifest.**
- [ ] **Step 4: Run** the same command. Expected: PASS. If the e2e test fails in `contract` or `tests`, use superpowers:systematic-debugging before changing anything.
- [ ] **Step 5: Commit** `feat(liaison): reviewer notes for pinned defaults, removals, type and error changes`.

### Task 9: Eval cases, docs and the decisions log

**Files:**
- Create: `evals/repos/charge-ledger/` (a package, `pyproject.toml`, `README.md`, and tests mocking AcmePay with `responses`, like `evals/repos/refund-desk`)
- Create: `evals/specs/acmepay-ledger-from.json`, `evals/specs/acmepay-ledger-to.json`
- Create: `evals/manifests/acmepay-ledger-<case>.yaml` (one per case)
- Create: `evals/fix_cases/ledger-<case>.yaml` (seven cases)
- Modify: `evals/README.md`, `evals/RESULTS.md`
- Modify: `docs/manifest-spec.md` §6 (the rules list), `docs/design-doc.md` (version line, §13 rows), `IMPLEMENTATION_PLAN.md` (no checkbox ticked yet: S9's transform task completes in PR 2)
- Test: `tests/evals/test_fix_cases.py` (existing: the cases load; manifests validate)

**The eval specs and cases:**
- `acmepay-ledger-from.json` is a copy of `tests/fixtures/acmepay/openapi-2026-11-01.json`.
- `acmepay-ledger-to.json` is that copy with these edits:
  - `GET /v1/charges` `limit` default 10 → 100;
  - `CreateRefundRequest.reason` enum `requested_by_customer` → `customer_request`;
  - a `statement_descriptor` charge field present in from and removed in to;
  - `POST /v1/payment_methods` query `customer` → body `/customer`;
  - `CreateRefundRequest.amount` `integer` → `string` with pattern `^[0-9]+$`;
  - a 402 response with error code `card_velocity_exceeded` on `POST /v1/charges`.
  - `Idempotency-Key` is already in both specs.

  Each case's manifest holds one change (kind valid per `kinds.yaml` or the pinned oasdiff list) and expects `verified`:

| case | transform | fixability |
|---|---|---|
| `ledger-default-limit` | `change_default` | auto |
| `ledger-refund-reason` | `change_enum` | auto |
| `ledger-statement-descriptor` | `remove_field` | auto |
| `ledger-customer-moved` | `move_field` (query → body) | auto |
| `ledger-refund-amount-string` | `change_type` (`convert: "send the cents as a decimal string, e.g. str(amount)"`) | assisted |
| `ledger-idempotency-key` | `add_optional_header` (`value_hint: "uuid4 per logical request"`), category `behavioral` | auto |
| `ledger-card-velocity` | `error_contract_change` (`status: 402, added_codes: [card_velocity_exceeded], related: [card_declined]`, guidance "Handle like card_declined but do not retry immediately.") | assisted |

  The repo's code is written against the from spec. Its tests assert on the sent requests loosely enough that a correct fix passes; for the error case, a test drives a 402 `card_velocity_exceeded` response.

- [ ] **Step 1:** Add the repo, the specs, the manifests and the cases. Run `uv run pytest tests/evals -q`. Expected: PASS (the cases load and the manifests validate). Then run `cd evals/repos/charge-ledger && <sample python> -m pytest -q`. Expected: the repo's own tests pass before any fix.
- [ ] **Step 2:** Run the fix evals on one model per memory note "Eval free-tier setup": NVIDIA endpoint `openai-chat:mistralai/mistral-large-4-1t-a52b`, one process per `--case`, keys from `~/.config/apimend/eval-nvidia.env`. Command: `set -a; . ~/.config/apimend/eval-nvidia.env; set +a; uv run python -m evals.run --suite fix --model openai-chat:mistralai/mistral-large-4-1t-a52b --case ledger-<case>`. Expected: the four codemod cases verified. Record the LLM cases as they come; do not tune prompts in this task. If the fix rate is < 80%, report it and stop.
- [ ] **Step 3: Write the docs.**
  - `evals/RESULTS.md`: a dated section with the table and notes.
  - `evals/README.md`: the new cases.
  - Manifest spec §6 rules: query pointers may be written `limit` or `/limit`; `preserve` takes only `explicit_old_value` (v0.3); `move_field`'s `from` / `to` are `{location, pointer}`; `error_contract_change` targets a `response.*` location.
  - Design doc: bump the version and add §13 rows for:
    - **S9 payload codemods:** which are deterministic, and inline-only `move_field`.
    - **The conditional mapping rule:** `A if c else B`, value codemods only.
    - **Value literal rendering.**
    - **LLM-only transforms** (`change_type`, `add_optional_header`, `error_contract_change`) and their before/after tests as Verifier checks.
    - **The S9 PR split.**
- [ ] **Step 4: Final verification.** Run `uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q`. Expected: everything passes, with the test count above 1648.
- [ ] **Step 5: Commit** `test(evals): S9 payload transform fix cases` and `docs: S9 PR 1 transforms and decisions`.
