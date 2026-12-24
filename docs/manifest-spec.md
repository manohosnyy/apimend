# apimend Migration Manifest Spec (draft v0.4)

*A machine-readable description of one API release's changes, written so an agent can find affected consumer code and fix it. Consumed by the Watcher and Planner; stored in `registry/providers/<provider>/`.*

**Changelog**
- v0.4 (`default_version`): `provider.versioning.default_version` and `hosts` say which version a provider uses for a request that names none (§5), checked by the schema and registry CI (§9). Manifest version `0.3.2` (both fields are optional; older `0.3.x` files stay valid).
- v0.4 (`also_from`): `release.also_from` lists the older versions a repo can also start from (§5), a `"*"` `bump_version` moves them too (§6), and registry CI checks them (§9). Manifest version `0.3.2` (the field is optional; older `0.3.x` files stay valid).
- v0.4 (version bump): §6 `bump_version` rules (the forms the codemod rewrites, Stripe's SDK pins, test expectations, a release-wide bump with no pin is `not_present`); §9 `"*"` targets also for `api-version-released`, as a header bump of the release's own versions.
- v0.4 (S9 PR 3): §4.3 `sdk` target; §6 `rename_symbol` (import rule, depth rule); §9 sdk-kind rules (an sdk target only for `sdk` kinds and every `sdk` kind uses one; `rename_symbol.from` must be one of the target's symbols).
- v0.4 (S9 PR 2): §6 `change_auth_header` operational rules (credential untouched, shared helper or client guard, the letters-only scheme check limit); §9 `"*"` targets (auth kinds, `request.header` only, existence check skipped).
- v0.4 (S9): §9 field-level checks for `change_default`, `change_enum`, `change_type`, `remove_field`, `move_field` and `add_optional_header`.
- v0.4 (S7): §9 webhook targets are checked against a `webhooks` object rather than the OpenAPI version, and a `payload_shape_change`'s `from` / `to` are checked as payload fields of the event.
- v0.4: `release.from_spec` / `to_spec` spec pins (§2, §5, §9); `adoption` implemented in the schema and its §9 checks; field-level target checks and the to_version rule made precise in §9; kinds governance names `registry/oasdiff-checks.yaml` (§10). Manifest version `0.3.1` (new fields are optional; `0.3.0` files stay valid).
- v0.3: Closed all open questions. Added registry-defined kinds v1 + governance (§10), auth-change policy and `change_auth_header` transform (§11). Example kinds aligned with the kinds list.
- v0.2: Added `fixability` routing field, `change_default` and `error_contract_change` transforms, `webhook` target type, and the feature-adoption policy.
- v0.1: Initial draft.

## 1. Format decision: standalone schema that points into OpenAPI

| Option | Verdict |
|---|---|
| **OpenAPI Overlay** | Rejected as the main format. An Overlay transforms one *spec* into another spec. We need to describe how *consumer code* must change, plus dates, evidence and trust. |
| **`x-` extensions inside OpenAPI** | Rejected. Most providers won't edit their spec for us, and many changes (behavioral, auth, rate limits) have nothing to attach to. |
| **Standalone schema** ✅ | Each change *references* OpenAPI (method + path or webhook name, `operationId`, JSON Pointer) and reuses existing vocabularies instead of inventing new ones. |

### Standards it reuses
- **Change kinds:** oasdiff check IDs wherever a change is visible in the spec diff. The Watcher can turn `oasdiff breaking --format json` output into draft manifests almost mechanically. Changes a spec diff can't show use registry-defined kinds (§10).
- **Deprecation/sunset semantics:** RFC 9745 (`Deprecation` header) and RFC 8594 (`Sunset` header). Same meaning, and a sunset can't be earlier than its deprecation.
- **Webhooks:** OpenAPI 3.1's top-level `webhooks` object.
- **Prior art to track:** IETF individual draft `draft-rmili-httpapi-deprecation-manifest` (June 2026) proposes a field-level deprecation manifest. Align field names where possible; consider contributing.

## 2. Structure

```
Manifest
├── provider          who + how the API is versioned
├── release           from/to version, date, sources, trust tier, pinned specs (from_spec / to_spec)
└── changes[]
    ├── target        where in the API: operation or webhook, location, pointer, SDK symbols
    ├── lifecycle     deprecated_at / sunset_at
    ├── fixability    auto | assisted | report_only   (routing for the Planner)
    ├── migration     language-agnostic transforms + optional per-language codemods + guidance
    ├── adoption      features only: when to suggest, what it replaces
    ├── verification  how to check the fix
    └── evidence      source URLs
```

**Key idea: transforms describe the HTTP payload change, not code.** `rename_field: source → payment_method` means the same thing in Python, TypeScript or Go. The Planner/Fixer translate it to each codebase. Per-language codemods are an optional fast path.

## 3. Fixability and routing

Every change declares how far automation can go. The Planner routes on this field instead of guessing.

| `fixability` | Meaning | Planner strategy | Max output |
|---|---|---|---|
| `auto` | Fully expressible as deterministic transforms/codemods | Codemod first, LLM only for glue | PR (subject to trust tier + config) |
| `assisted` | Needs judgment (e.g. error-handling branches, `manual` guidance) | LLM edit, Verifier mandatory | PR or draft PR |
| `report_only` | No code fix exists (rate limits, ordering, latency, consistency, admin-side auth actions) | No edit | Issue (or digest entry) only — never a PR |

The effective action is the **most conservative** of: `fixability`, trust tier (§7), Verifier result, and the repo's `autonomy` setting.

## 4. Target types

### 4.1 `operation` (consumer *sends* a request)
```yaml
target:
  type: operation
  operation: POST /v1/charges
  operation_id: CreateCharge
  location: request.body   # request.body | request.query | request.header | request.path | response.body | response.header
  pointer: /source
  sdk_symbols: { python: [acmepay.Charge.create] }
```

### 4.2 `webhook` (consumer *receives* a payload)
Direction is reversed: the code to fix is the **handler that parses the payload**, not a call site.
```yaml
target:
  type: webhook
  event: charge.succeeded       # key under OpenAPI 3.1 `webhooks`
  location: payload             # payload | header
  pointer: /data/object/source
  sdk_symbols: { python: [acmepay.Webhook.construct_event] }
```
- **Analyst:** finds handlers via event-type dispatch (`event.type == "charge.succeeded"`, routing tables, decorator registrations), not URL matching.
- **Verifier:** generates a fixture payload from the spec's examples/schema for `to_version` and runs the rewritten handler against it (contract test on the receiving side).
- **OpenAPI 3.0 providers** (no `webhooks` object): the target is allowed without a spec reference, but `evidence` is required and fixability is capped at `assisted`.

### 4.3 `sdk` (consumer calls an official SDK)
For changes that live in the SDK package, not in the HTTP API: a renamed or re-signed symbol. There is no operation, so there is no `operation`, `location` or `pointer` (the target's location is always `sdk`).
```yaml
target:
  type: sdk
  sdk_symbols: { python: [acmepay.Charge.create] }   # dotted paths, at least two parts, non-empty
```
- **Analyst:** returns only the deterministic `find_sdk_calls` sites (matched through the module's imports); no LLM step. Every site has `confidence=1.0`.
- **Verifier:** an SDK call sends no HTTP request, so the contract check does not expect one from these sites. For a `rename_symbol` plan the `stale_symbols` check fails the run while any call to the old symbol remains.
- **Kinds:** only for the `sdk` kind group (§10), which must use it (§9). `sdk-symbol-renamed` is at most `auto`, `sdk-signature-changed` at most `assisted`.
- **Transforms:** only `rename_symbol` and `manual`.

## 5. Example (hypothetical provider)

*Kind values marked `# oasdiff` are illustrative; registry CI validates every kind against the installed oasdiff check list or `kinds.yaml`.*

```yaml
manifest: 0.3.0
provider:
  id: acmepay
  name: AcmePay
  spec: https://api.acmepay.example/openapi.json
  versioning:
    scheme: header            # path | header | query | none
    header: Acme-Version
    # Optional, only with `scheme: header`, and only together: the version the provider
    # documents for a request that sends no `header`, and the hosts it serves the API on.
    # Leave both out when the default depends on the account, as Stripe's does.
    # default_version: "2026-05-01"
    # hosts: [api.acmepay.example]
release:
  id: acmepay-2026-11-01
  from_version: "2026-05-01"
  # Optional: older versions with no breaking change between them and from_version, so a
  # repo on one of them can take this release too. For Stripe, the earlier versions of the
  # named release that from_version belongs to.
  # also_from: ["2026-02-01", "2026-03-01"]
  to_version: "2026-11-01"
  published: 2026-10-15
  provenance: community       # provider | community | generated
  reviewed_by: ["@alice"]
  sources: [https://docs.acmepay.example/changelog#2026-11-01]
  # Optional: the exact spec bytes each version means. Versions are the provider's API
  # versions; a pin is a commit permalink plus the sha256 of its bytes.
  from_spec:
    url: https://raw.githubusercontent.com/acmepay/openapi/<commit>/openapi.json
    sha256: <64 hex>
  to_spec:
    url: https://raw.githubusercontent.com/acmepay/openapi/<commit>/openapi.json
    sha256: <64 hex>
changes:
  # 1. Breaking request change — fully automatable
  - id: acmepay/2026-11-01/charges-source-renamed
    kind: request-property-removed          # oasdiff
    category: breaking                      # breaking | deprecation | feature | behavioral
    severity: error                         # error | warn | info
    target:
      type: operation
      operation: POST /v1/charges
      operation_id: CreateCharge
      location: request.body
      pointer: /source
      sdk_symbols: { python: [acmepay.Charge.create] }
    lifecycle: { deprecated_at: 2026-05-01, sunset_at: 2027-05-01 }
    fixability: auto
    summary: "`source` replaced by `payment_method` on charge creation."
    migration:
      transforms:
        - rename_field: { from: /source, to: /payment_method }
      codemods:
        python: { engine: ast-grep, rule_ref: codemods/charges_source.yml }
      guidance: >
        If `source` held a card token (tok_*), it must first be exchanged
        for a PaymentMethod via POST /v1/payment_methods.
      confidence_hint: medium
    verification: { contract: true }
    evidence: [https://docs.acmepay.example/changelog#2026-11-01]

  # 2. Webhook payload change
  - id: acmepay/2026-11-01/webhook-charge-source-renamed
    kind: webhook-payload-changed           # registry
    category: breaking
    severity: error
    target:
      type: webhook
      event: charge.succeeded
      location: payload
      pointer: /data/object/source
    fixability: auto
    summary: "`charge.succeeded` payloads carry `payment_method` instead of `source`."
    migration:
      transforms:
        - payload_shape_change: { pointer: /data/object, from: /source, to: /payment_method }
    verification: { contract: true, fixture_from_spec: true }
    evidence: [https://docs.acmepay.example/changelog#2026-11-01]

  # 3. Behavioral: default changed — deterministic "pin the old value"
  - id: acmepay/2026-11-01/list-charges-default-limit
    kind: default-value-changed             # oasdiff if visible in spec, else registry
    category: behavioral
    severity: warn
    target: { type: operation, operation: GET /v1/charges, location: request.query, pointer: limit }
    fixability: auto
    summary: "Default `limit` changed from 10 to 100."
    migration:
      transforms:
        - change_default: { pointer: limit, from: 10, to: 100, preserve: explicit_old_value }

  # 4. Behavioral: new error contract — needs judgment
  - id: acmepay/2026-11-01/charges-new-error-code
    kind: error-code-added                  # registry
    category: behavioral
    severity: warn
    target: { type: operation, operation: POST /v1/charges, location: response.body, pointer: /error/code }
    fixability: assisted
    summary: "New `card_velocity_exceeded` error (HTTP 402) replaces some `card_declined` cases."
    migration:
      transforms:
        - error_contract_change: { status: 402, added_codes: [card_velocity_exceeded], related: [card_declined] }
      guidance: "Handle like card_declined but do not retry immediately."

  # 5. Behavioral: no code fix — report only
  - id: acmepay/2026-11-01/rate-limit-lowered
    kind: rate-limit-changed                # registry
    category: behavioral
    severity: warn
    target: { type: operation, operation: POST /v1/charges, location: request.header, pointer: "" }
    fixability: report_only
    summary: "Write rate limit lowered from 100 to 50 req/s in live mode."
    migration:
      transforms:
        - manual: { guidance: "Review retry/backoff and batch sizes." }

  # 6. Auth: header format changed — automatable, secrets untouched
  - id: acmepay/2026-11-01/auth-bearer
    kind: auth-header-format-changed        # registry
    category: breaking
    severity: error
    target: { type: operation, operation: "*", location: request.header, pointer: Authorization }
    lifecycle: { deprecated_at: 2026-11-01, sunset_at: 2027-11-01 }
    fixability: auto
    summary: "`Authorization: token <key>` is deprecated; use `Authorization: Bearer <key>`."
    migration:
      transforms:
        - change_auth_header: { header: Authorization, from_scheme: token, to_scheme: Bearer }

  # 7. Auth: new scope required — admin action, report only
  - id: acmepay/2026-11-01/refunds-scope
    kind: auth-scope-required               # registry
    category: breaking
    severity: error
    target: { type: operation, operation: POST /v1/refunds, location: request.header, pointer: Authorization }
    fixability: report_only
    summary: "Restricted keys need the new `refunds:write` scope."
    migration:
      transforms:
        - manual: { guidance: "An account admin must add `refunds:write` to the restricted key used by this service." }

  # 8. Feature
  - id: acmepay/2026-11-01/idempotency-keys
    kind: request-header-added-optional     # oasdiff
    category: feature
    severity: info
    target: { type: operation, operation: POST /v1/charges, location: request.header, pointer: Idempotency-Key }
    fixability: auto
    summary: "Optional Idempotency-Key header prevents duplicate charges on retry."
    adoption:
      suggest_when: "call site retries POST /v1/charges"
      benefit: "Prevents double-charging on network retries"
      replaces: null              # set to a change id if this supersedes a deprecated pattern
    migration:
      transforms:
        - add_optional_header: { name: Idempotency-Key, value_hint: "uuid4 per logical request" }
```

## 6. Transform vocabulary (v0.3)

| Transform | Fields | Example | Typical fixability |
|---|---|---|---|
| `rename_field` | `from`, `to` | `/source → /payment_method` | auto |
| `move_field` | `from`, `to` (location + pointer) | query param → body | auto |
| `remove_field` | `pointer`, `replacement_note?` | drop `/legacy_flag` | auto / assisted |
| `add_required_field` | `pointer`, `type`, `value_hint` | new required `/currency` | assisted |
| `add_optional_header` | `name`, `value_hint` | `Idempotency-Key` | auto |
| `change_type` | `pointer`, `from`, `to`, `convert?` | int cents → decimal string | auto / assisted |
| `change_enum` | `pointer`, `mapping` | `"pending" → "processing"` | auto |
| `change_default` | `pointer`, `from`, `to`, `preserve` | default `limit` 10 → 100; fix pins `limit=10` | auto |
| `error_contract_change` | `status`, `added_codes`, `removed_codes`, `related` | new 402 `card_velocity_exceeded` | assisted |
| `change_auth_header` 🆕 | `header`, `from_scheme`, `to_scheme`, `to_header?` | `token X` → `Bearer X` | auto |
| `replace_operation` | `from`, `to`, `param_mapping` | `GET /v1/orders/{id}` → `GET /v2/orders/{id}` | auto / assisted |
| `bump_version` | `header/path`, `from`, `to` | `Acme-Version: 2026-05-01 → 2026-11-01` | auto |
| `rename_symbol` | `from`, `to` (dotted Python paths) | `acmepay.Charge.create` → `acmepay.Charges.create` | auto |
| `payload_shape_change` | `pointer`, `from`, `to` | consumer *reads* `/data/items` → `/items` (responses and webhook payloads) | auto / assisted |
| `manual` | `guidance` | anything not expressible above | assisted / report_only |

**Rules**
- If a change can't be expressed with transforms, use `manual` + `guidance`. The Planner treats `manual` as LLM-edit-or-escalate, never as a deterministic codemod.
- `change_default` with `preserve: explicit_old_value` is the safe default: behavior stays the same, and the PR body tells the reviewer the new default exists.
- `report_only` changes may contain only `manual` transforms.
- Query pointers may be written `limit` or `/limit`; body pointers start with `/`.
- `change_default`'s `preserve` takes only `explicit_old_value` (v0.3): the fix pins the old default where the call does not send the field.
- `move_field`'s `from` and `to` are `{location, pointer}` objects with a `request.*` location (`request.body`, `request.query`, `request.header`, `request.path`).
- `error_contract_change` targets a `response.*` location; request-side transforms need a `request.*` location.
- `change_auth_header` changes only the scheme/header name around a credential reference; the credential expression itself (env var, secret manager call) is moved unchanged (§11).
- `change_auth_header` (S9 PR 2) in practice:
  - The codemod edits only header sources traced from the provider's own call sites (`headers=`, a local dict, a same-module or one-hop imported helper, a `requests.Session` / `httpx.Client` header store). It rewrites the scheme prefix or the key, never the credential expression.
  - A helper or client that something else also uses (a reference outside the traced sites, or a client that also serves a non-provider HTTP call) is not edited: the site is `unresolved`. A call-level header overrides the client's, unless the client adds auth the codemod can't see (`auth=`, `transport=`, `mounts=`, `event_hooks=` or `*` / `**` constructor arguments, `.mount()`, `.hooks`, `.event_hooks`, `.auth`): then every site through that client is `unresolved`, since that auth runs after the headers merge.
  - When the codemod refuses a raw HTTP site, the LLM Fixer is not given it either; the site stays `unresolved` for a human.
  - `from_scheme` / `to_scheme` are RFC 7235 tokens (`^[A-Za-z][A-Za-z0-9._~+-]*$`, at most 40 characters); `header` / `to_header` match `^[A-Za-z0-9-]+$` (at most 100). The schema and the codemod both check them.
  - Known limit: the Verifier checks that no request still sends the old scheme, but the recorder keeps only a letters-only scheme word. A scheme with digits or dots is recorded fully redacted, so a stale one can't be detected.
- `bump_version` with `header` (`tools/operation_transforms.py`) rewrites the old version where the code writes it: a literal in a dict entry or a `headers[...] =` store keyed by the header (annotated stores too), or the module constant such an entry uses (followed through one `from m import NAME`). For `Stripe-Version` it also rewrites `stripe.api_version = ...` (through `import stripe [as s]`), a `stripe_version=...` argument and a `"stripe_version"` key (`options={...}`): every form `apimend registry detect` reads. After a bump, test assertions that compare the header's value (`X[<header>]`, `X.get(<header>)`) with `==` to the old version literal are updated, in test files only (never `conftest.py`, never `!=`); the PR lists the files. The old version of a `"*"` bump is the release's `from_version` or any version in its `also_from`; a bump of one operation moves only its own `from`. In a release with `also_from`, the bump's `summary` says ``(was `<from_version>`)``: where a PR, an issue or a report shows the summary, apimend puts the versions the code had there.
  - A release-wide bump (`operation: "*"`, one per release) runs once over the repo; its sites are every resolved provider call. When the code pins no such version (the account's default, another version, or a form the codemod doesn't read) its sites are `not_present` and the change is skipped. A bump on one operation that finds nothing stays `unresolved`. Either way the Verifier fails a recorded request that still sends the old version.
  - A PR may hold only the bump (the rest of the release was merged earlier). While another change of the release is not in the code (sent to an issue, left with `unresolved` sites, or handled by an open PR, an issue or a declined PR), the bump stays in the PR but makes it a draft whose routing reason names those changes: merge it only once they are fixed.
  - The places that set the old version through stripe-python are its sites too, so a repo with no raw HTTP call to Stripe is reached. The PR is at most a draft when no recorded request sends the new version, or when a call another change of the release may break looks made on a `StripeClient` or a Stripe object the scan can't follow.
  - The PR is at most a draft when the LLM Analyst didn't finish another change of the release (model error, budget or time used up); the routing reason names those changes.
  - When the code sets no version and the locked stripe-python release sends the old one (`registry/sdk-pins.yaml`), its sites are the places that give stripe-python its key: the new version is written next to each `stripe.api_key = ...` and on each `StripeClient(...)`. With no such place the release gets an issue, not a PR.
- `rename_symbol` (S9 PR 3) is only for `sdk` targets, and `from` must be one of the target's `sdk_symbols.python`. Both paths are dotted Python names (`^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+$`, at most 200 characters, no keyword segment) and must differ, and both start with the same top-level package: a rename cannot point consumer code at another package (`acmepay.Charge.create` → `os.system` is rejected), and a package rename (`acmepay` → `newpay`) is a dependency change for a human, through `manual`. In YAML the key is `from`. Rules of the codemod (`tools/sdk_transforms.py`):
  - Every call to `from`, found through the module's imports, is rewritten to `to`; a call already on `to` is not a site.
  - An import is rewritten only when every use of the imported name is the renamed symbol. `from acmepay import Charge` used for both `Charge.create` (renamed) and `Charge.retrieve` (not) is left alone and its sites are `unresolved`, for a human.
  - Local names are kept: `from acmepay import Charge as AC` becomes `from acmepay import Charges as AC`, and the `AC.` uses stay as they are.
  - When `to` has a different number of dotted parts than `from`, an import is rewritten only if it is a `from` import whose module part is unchanged. Otherwise nothing shows the new module path is importable, and the site is `unresolved` ("the import of `L` would change depth").
  - When the change is in the attribute chain after the import (`import acmepay` and `acmepay.Charge.create`), the import is kept, and a plain `import` proves only the modules it names importable. So the site is `unresolved` when `to` has a different number of dotted parts than `from` (`acmepay.billing.Charge.create` may need `import acmepay.billing`), or when the import is `import a.b` without `as` and its path spells `from` through the changed segment (`import acmepay.v1` with `acmepay.v1.Charge.create` → `acmepay.v2.Charge.create`).
  - Known limit: a module that re-exports the imported name (listed in `__all__`, or imported from it by other modules) is rewritten like any other. The local name is kept, so the re-export silently follows the rename (`mymod.Charge` now is `acmepay.Charges`), and code that uses it through `mymod` is not a site and is not checked.

## 7. Trust tiers (`release.provenance`)

| Tier | Who writes it | How agents treat it |
|---|---|---|
| `provider` | The API vendor | Highest confidence; deterministic transforms applied directly |
| `community` | Contributors, reviewed via PR to the registry | Normal confidence |
| `generated` | Watcher, from oasdiff + LLM changelog extraction | Lower confidence; Liaison caps output at draft PR or issue |

This tiering also **solves registry bootstrapping**: the Watcher generates drafts for Stripe/GitHub/OpenAI automatically; humans promote them to `community` by reviewing the registry PR.

Later: signed provider manifests (e.g. Sigstore) so `provider` tier can't be spoofed.

## 8. Feature-adoption policy

Unsolicited feature PRs are the fastest way to get uninstalled, so features never get a standalone PR by default.

| Channel | When | Default |
|---|---|---|
| **Digest** | One "API opportunities" issue per repo, updated in place (never re-opened as new issues) | ✅ on |
| **Piggyback** | A migration PR already touches the same call site → add the suggestion as a note in that PR | ✅ on |
| **Standalone PR** | Repo opts in with `adoption: pr` | off |

**Exception:** if `adoption.replaces` points to a deprecated change, the feature is treated as that migration and follows normal migration routing (it can get a PR).

A feature without an `adoption` block is digested with its summary as the benefit.

Config (see design doc §8): `adoption: off | digest | pr`.

## 9. Implementation notes
- Source of truth: Pydantic models in `registry/schema.py` (discriminated unions on `target.type` and on transform name); JSON Schema exported for non-Python tooling and editor autocomplete: `schemas/manifest-0.3.json` (`$id` `https://raw.githubusercontent.com/manohosnyy/apimend/main/schemas/manifest-0.3.json`), generated by `apimend registry schema`. Editors pick it up with `# yaml-language-server: $schema=https://raw.githubusercontent.com/manohosnyy/apimend/main/schemas/manifest-0.3.json` at the top of a manifest.
- Files: `registry/providers/<provider>/<release-id>.yaml`.
- Registry CI validates every manifest:
  - schema check;
  - `kind` exists in the pinned oasdiff check list or in `kinds.yaml`;
  - `sunset_at ≥ deprecated_at`;
  - pinned specs (`release.from_spec` / `to_spec`) match their `sha256`; a manifest without pins is checked against local spec files (`apimend registry check --spec-dir`);
  - every `operation` target exists in the `from_version` spec (`"*"` is allowed only for auth kinds and for `api-version-released`, with `location: request.header`; the existence check is skipped for it, and the Analyst maps it to every resolved provider call). A `"*"` `api-version-released` change holds only `bump_version` transforms with a `header`, which is the target's `pointer` and the provider's `versioning.header` (case-insensitive), from the release's `from_version` to its `to_version`; `replace_operation` targets exist in `to_version` (a change's own target may be gone from `to_version`: removals are changes too);
  - field level: a `rename_field`'s `from` is a request field of the target operation in the `from_version` spec and its `to` one in `to_version`; an `add_required_field`'s `pointer` is a request field in `to_version` (parameters by location; body properties through local `$ref`s and `allOf`/`anyOf`/`oneOf`). `rename_field` and `add_required_field` never apply to `response.*` targets;
  - field level (S9): a `change_default`'s, `change_enum`'s and `change_type`'s `pointer` is a request field in both `from_version` and `to_version`; a `remove_field`'s `pointer` is one in `from_version`; a `move_field`'s `from` is a request field at its own location in `from_version` and its `to` one at its own location in `to_version`; an `add_optional_header`'s `name` is a request header in `to_version` (header names compared case-insensitively). A `response.*` target skips these field checks;
  - every `webhook` target exists under the spec's `webhooks` object, or has `evidence` (and `fixability` at most `assisted`) if the spec has none (decided by the object, not the OpenAPI version string); a `payload_shape_change`'s `pointer` + `from` is a field of the event's payload in `from_version` and `pointer` + `to` one in `to_version`;
  - sdk targets (S9 PR 3): an `sdk` target is allowed only for kinds whose registry group is `sdk` (`{id}: an sdk target is only for sdk kinds`), and every `sdk`-group kind must use one (`{id}: sdk kinds need an sdk target`); an sdk target takes only `rename_symbol` and `manual` transforms, and a `rename_symbol`'s `from` is one of the target's symbols;
  - each `also_from` version starts with a `YYYY-MM-DD` date and is older than `from_version`, with no duplicates (every command refuses a manifest that breaks this, not only registry CI); and no bundled release of the provider has a `to_version` later than the entry and up to `from_version`, or a repo on that entry would skip its breaking changes;
  - `versioning.default_version` and `versioning.hosts` come together and only with `scheme: header`, each host is a lower-case host name with no scheme, port or path (every command refuses a manifest that breaks this), and every manifest of a provider has the same ones;
  - `report_only` changes contain only `manual` transforms;
  - `fixability` doesn't exceed the kind's `max_fixability` (§10);
  - `adoption` appears only on `category: feature`; `adoption.replaces` must reference an existing change id; a kind whose `max_fixability` is null (adoption only) appears only with `category: feature` and `adoption`;
  - `provenance: generated` changes carry at least one `evidence` URL;
  - free text (`summary`, `guidance`, `replacement_note`, `convert`, `adoption.suggest_when` / `benefit`) is at most 500 characters and has no control or format characters (newlines allowed; bidi overrides and zero-width characters are not), URLs (links go in `evidence`), code fences, @-mentions (even inside backticks) or text addressed to an AI model ("ignore previous instructions", "you are an AI"): it reaches the Fixer's prompt and PR bodies (S10). The Watcher's drafts follow the same rules: oasdiff text is cut to 500 characters, and text the lint rejects is replaced, with a note;
  - the file is `<provider id>/<release id>.yaml`.
- Implemented in `registry/validation.py` and `registry/ci.py`; run with `apimend registry check`.
- Change `id` format: `<provider>/<release>/<slug>`; stable forever (used for dedup and repo memory).

## 10. Registry-defined kinds (v1)

Used **only** when a change can't be seen in an OpenAPI diff. If oasdiff has a check for it, the oasdiff id must be used instead (CI enforces no name collisions with oasdiff's list).

| Group | Kind | Default category | Max fixability |
|---|---|---|---|
| Behavioral | `default-value-changed` | behavioral | auto |
| | `error-code-added` | behavioral | assisted |
| | `error-code-removed` | behavioral | assisted |
| | `error-semantics-changed` | behavioral | assisted |
| | `rate-limit-changed` | behavioral | report_only |
| | `ordering-changed` | behavioral | report_only |
| | `pagination-changed` | behavioral | assisted |
| Webhooks | `webhook-payload-changed` | breaking | auto |
| | `webhook-event-renamed` | breaking | auto |
| | `webhook-event-removed` | breaking | assisted |
| | `webhook-event-added` | feature | — (adoption only) |
| | `webhook-signature-changed` | breaking | assisted |
| Auth | `auth-header-format-changed` | breaking | auto |
| | `auth-scope-required` | breaking | report_only |
| | `credential-format-changed` | breaking | assisted |
| | `auth-flow-changed` | breaking | assisted |
| Lifecycle | `api-version-released` | feature | auto (`bump_version`) |
| | `api-version-sunset` | deprecation | assisted |
| | `base-url-changed` | breaking | auto |
| SDK | `sdk-symbol-renamed` | breaking | auto |
| | `sdk-symbol-removed` | breaking | assisted |
| | `sdk-signature-changed` | breaking | assisted |
| | `sdk-package-renamed` | breaking | auto |

**`kinds.yaml` entry format**
```yaml
- kind: rate-limit-changed
  group: behavioral
  description: "Request rate or concurrency limits changed."
  default_category: behavioral
  max_fixability: report_only
  example_ref: acmepay/2026-11-01/rate-limit-lowered
```

**Governance**
- Adding a kind = PR to `kinds.yaml` with a description, defaults, and at least one real manifest using it.
- Kinds are never renamed or deleted, only marked `deprecated: true` with a `replaced_by`.
- oasdiff's check ids are pinned in `registry/oasdiff-checks.yaml` (regenerated on each oasdiff upgrade, with the command in its header). Each upgrade re-runs the collision check; if oasdiff adds an equivalent check, the registry kind is deprecated in favor of it.

## 11. Auth changes

**Hard rule:** agents may change *how* a credential is sent, never its value. They never read, write, generate, move or log secret values. `tools/secret_guard.py` rejects any Fixer diff that adds a literal credential, changes which secret/env var is referenced, or touches secret-store configuration.

| Kind | What happens |
|---|---|
| `auth-header-format-changed` | `change_auth_header` transform; `auto`. The credential expression is carried over unchanged. |
| `auth-scope-required` | `report_only`. Issue/digest entry lists the required scope and which call sites need it; an admin acts outside the repo. |
| `credential-format-changed` (e.g. new key prefix) | `assisted` if the repo validates key format (regexes, length checks) — the fix updates the validation only; otherwise `report_only`. |
| `auth-flow-changed` (e.g. OAuth flow, token endpoint) | `assisted`, capped at **draft PR**, regardless of trust tier or `autonomy`. Mandatory human review. |

Spec-visible security-scheme changes (e.g. an operation's security requirement added or removed) use oasdiff's own check ids and the same rules.

## 12. Open questions
None. New questions are logged here as they arise.
