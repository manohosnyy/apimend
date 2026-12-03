# S6 design: Watcher on real providers and generated manifests

*Status: draft for approval (builder check done 2026-12-03). Slice: `IMPLEMENTATION_PLAN.md` S6. Source of truth for the format: `docs/manifest-spec.md` (v0.3); architecture: `docs/design-doc.md` (v0.8).*

## 1. Intent

Stop hand-writing manifests. Given two real spec versions of Stripe, GitHub or OpenAI, apimend diffs them with oasdiff, reads the provider's changelog, and writes a `generated`-tier draft manifest that a human reviews and promotes to `community` (manifest spec §7: this is how the registry bootstraps). Registry CI then enforces every rule in manifest spec §9, so a draft that is wrong in a checkable way never lands.

**Success (plan "Done when")**
1. Drafts for one real release per provider pass registry CI.
2. A human reviews one, promotes it to `community`, and S3's flow (`apimend run`, draft PR) uses it on a test repo.

## 2. Goals, non-goals, anti-goals

**Goals**
- `tools/openapi_diff.py`: oasdiff wrapper, pinned version, structured output, check id → manifest fields.
- `tools/sources.py`: resolve a provider API version to an immutable spec location, fetch and cache it; fetch changelog pages as text.
- `registry/kinds.yaml` v1 (the 23 kinds of manifest spec §10) and a committed, pinned oasdiff check list; collision check.
- Registry CI: every §9 validation, as a library function, a CLI command and a CI job.
- Watcher drafting: deterministic skeleton from oasdiff, enriched by an LLM agent (approach 1, §4).
- `apimend registry draft <provider> --from <v> --to <v>` and `apimend registry check`.
- `scan` / `fix` / `run`: `--spec` / `--to-spec` become optional when the manifest pins its specs (design doc decision "Replaced by `tools/sources.py` fetching in S6").

**Non-goals (later slices or later work)**
- Webhook targets and `payload_shape_change` (S7). oasdiff webhook changes are dropped from drafts with a note.
- `"*"` operation targets and auth kinds as real targets (S9). Security-scheme changes are dropped with a note.
- New transforms in the schema (`remove_field`, `change_type`, `change_enum`, …). Drafts use the five existing transforms; anything else is `manual` + `guidance`.
- Scheduled watching / a feed of new releases. S6 drafts on demand.
- Feature drafts (`api-path-added` and other info-level entries): their targets exist only in the to-spec, and adoption handling is S8. Drafts hold breaking and deprecation entries (oasdiff level ≥ warn) only.
- A Watcher eval suite in `evals/`. Draft quality is judged by registry CI and the human review in S6; an eval comes when prompt changes need measuring.
- Authenticated GitHub API calls from `sources.py`.

**Anti-goals (would be a failure even if it works)**
- A draft whose targets, kinds or evidence are model guesses rather than facts from the spec diff or a fetched page.
- A generated manifest that can route to more than a draft PR (the policy cap for `generated` must keep holding).
- A cached spec that silently changes under a released manifest.
- Provider text (changelog, spec descriptions) steering the model or reaching the terminal unsanitized.
- Any network or model call in unit tests.

## 3. Constraints

- CLAUDE.md hard rules: `tools/` never calls an LLM; agents reach network/filesystem only through `tools/`; only `orchestrator/` sequences agents; models only in `agents/base.py`; structured output only; logging never carries bodies, headers or tokens.
- Shell-outs only via `tools/sandbox.py` (`run_command`, no shell).
- No new runtime dependency. HTML → text uses stdlib `html.parser`; HTTP uses `httpx`.
- External binary: `oasdiff`, pinned to **1.41.0** (Homebrew stable on 2026-12-03; OpenAPI 3.1 is GA since 1.15, so OpenAI's 3.1.0 spec diffs fully).
- Real specs are large (GitHub ≈ 12 MB, Stripe ≈ 7 MB): never committed; unit tests use small fixtures.

## 4. Approaches (decided: 1)

| # | Approach | Trade-off |
|---|---|---|
| **1 ✅** | Deterministic skeleton from oasdiff; the LLM only fills summary, transforms, guidance, fixability, and may add changelog-only changes that cite a fetched changelog URL. Everything re-validated; invalid model output is dropped with a note. Works without a model (skeleton only). | More code, but targets/kinds/evidence are facts. Same pattern as the LLM Analyst (static sites authoritative, LLM sites verified). |
| 2 | LLM writes the whole manifest from oasdiff output + changelog; validate after. | Less code; the model can drop or invent spec changes, and targets/kinds become guesses. |
| 3 | Deterministic drafts only, no LLM in S6. | Fastest; misses the plan's "Watcher fills migration/guidance" task and leaves all writing to the reviewer. |

Chosen by the user: **1**. Also decided with the user: **manifest versions are provider API versions**, each resolved to an immutable spec location (§5).

**Promotion (Claude's call, delegated by the user): filter when drafting, trim before promoting.** `registry draft --only <path-prefix>` (repeatable) narrows a draft to the operations under those prefixes. Before setting `community`, the reviewer deletes every change they did not check, so a promoted manifest is small and fully reviewed. Unpromoted drafts are committed to the registry as `generated` (the policy caps them at draft PR, manifest spec §7). Rejected: promote whole releases only (rules out large jumps such as GitHub 2022-11-28 → 2026-03-10); keep drafts out of the package (registry CI would never see them).

## 5. Versions and sources (`tools/sources.py`)

**A version is the provider's API version** (what consumer code pins), written on the CLI as `<version>[@<git-ref>]`:

| Provider | Version | Spec repo / file | Version check | Default ref |
|---|---|---|---|---|
| `stripe` | `info.version`, e.g. `2025-11-17.clover` | `stripe/openapi`, `openapi/spec3.json` | spec `info.version` == version | default branch |
| `github` | API date, e.g. `2026-03-10` | `github/rest-api-description`, `descriptions/api.github.com/api.github.com.{version}.json` | the file exists at the ref | default branch |
| `openai` | spec snapshot date, e.g. `2026-11-24` (`info.version` stays `2.3.0` across weeks of commits, so it can't name a release) | `openai/openai-openapi`, `openapi.yaml` | the last commit touching `openapi.yaml` on or before that day (UTC) on the ref; with an explicit sha, its commit date must be that day | default branch |

- The ref (tag, branch or sha; default: the repo's default branch) is resolved to a **commit sha** once (`GET https://api.github.com/repos/<repo>/commits/<ref>`, unauthenticated). The spec URL is then the permalink `https://raw.githubusercontent.com/<repo>/<sha>/<path>`. A version check failure is an error that says which `@ref` to pass (older Stripe/OpenAI versions need an explicit tag or sha).
- **Pins live in the manifest.** Schema adds optional `release.from_spec` / `release.to_spec`: `{url, sha256}`. The draft writes both. Registry CI and `scan`/`fix`/`run` fetch exactly those bytes and refuse a sha256 mismatch. No separate pins file; a manifest is self-contained. Hand-written manifests without pins (AcmePay) keep using local spec files.
- The provider table is Python data in `sources.py` (`ProviderSource`: id, name, repo, path template, version check, versioning scheme + header for the `provider:` block, API base, default changelog URLs).
- **Fetching:** `httpx.AsyncClient`, https only, host allowlist (`api.github.com`, `raw.githubusercontent.com`, plus each provider's changelog hosts), redirects followed only within the allowlist, size caps (spec 64 MiB, page 8 MiB: Stripe's changelog index is 3.9 MB), timeouts. No token is sent anywhere. Logs carry URL host/path and sizes, never bodies. Unit tests use `httpx.MockTransport`.
- **Cache:** `$APIMEND_CACHE_DIR`, else `$XDG_CACHE_HOME/apimend`, else `~/.cache/apimend`. Specs at `specs/<provider>/<version>-<sha[:12]>.<ext>`, verified against the pin's sha256 on read (a mismatch is refetched once, then an error). Atomic writes (temp file + rename). Changelog text at `changelogs/<provider>/<to_version>/<sha256(url)[:16]>.txt`; `--refresh` bypasses it.
- **Changelog pages:** default URLs per provider (verified during implementation, e.g. Stripe's changelog, GitHub's REST "breaking changes" page, OpenAI's changelog), plus repeatable `--changelog URL` (must be https on an allowlisted host or a host added by that flag). Defaults (checked 2026-12-03): Stripe `https://docs.stripe.com/changelog/<codename>` (the version's suffix after `.`, e.g. `endive`), GitHub `https://docs.github.com/en/rest/about-the-rest-api/breaking-changes`, OpenAI `https://developers.openai.com/api/docs/changelog`. HTML → text with stdlib `html.parser` (drop `script`/`style`/`nav`), whitespace collapsed, capped at 60,000 chars per page. A page that fails to fetch is a note in the run, not an error.

## 6. oasdiff (`tools/openapi_diff.py`)

- `OASDIFF_VERSION = "1.41.0"`. `oasdiff_version()` runs `oasdiff --version`. A different version: `registry draft` warns and records it in the run notes; the collision check (§8) is pinned to the committed list regardless. A missing binary is a `ToolError` naming how to install it.
- `diff_specs(base: Path, revision: Path) -> list[OasdiffChange]` runs `oasdiff changelog --format json --allow-external-refs=false <base> <revision>` through `sandbox.run_command` (timeout 300 s). `changelog` is used rather than `breaking` because it is a superset (levels error/warn/info); `breaking` = level ≥ warn, filtered in Python. Field names are taken from `oasdiff schema` at the pinned version and frozen in a fixture.
- `OasdiffChange` (Pydantic, frozen): check `id`, `level`, `text`, `operation` (method), `path`, `operation_id`, `section`, source location, plus whatever structured detail the JSON offers (e.g. parameter `in`, property name).
- **Check id → manifest fields** (`map_change`): `kind` = check id (manifest spec §1: oasdiff ids are the kinds); `severity` from level (error/warn/info); `category`: ids containing `deprecated`/`sunset` → `deprecation`, level error/warn → `breaking`, info → `feature`; `location` from the id prefix (`request-property-*`/`request-body-*` → `request.body`, `request-parameter-*` → `request.{query,path,header}` by `in`, `response-property-*`/`response-body-*` → `response.body`, `response-header-*` → `response.header`, path/operation-level ids → `request.path` with pointer `""`, matching the AcmePay precedent). The pointer comes from structured fields when present, else from the quoted name in `text` for known check families, else `""`. Never guessed further.
- Unmappable entries (no operation: components, security, info; webhooks, which oasdiff reports with path `webhook:<event>`; cookie parameters) return `None` with a reason; the draft lists them in its notes (counted per check id, not one line each).
- **Output facts (1.41.0, verified):** each entry has `id`, `text`, `level` (1 info, 2 warn, 3 error), `operation`, `operationId`, `path`, `section`, `fingerprint`, optional `comment`, `baseSource`/`revisionSource`. There is no structured argument field, so the pointer is parsed from `text`: the backticked name next to `request property` / `response property` / `property` / `request parameter` (e.g. ``removed the request property `source` ``, ``to the `error/code` response property``, ``for the `query` request parameter `limit` ``). The parameter's `in` is the backticked word before `request parameter`. A name becomes a pointer (`/a/b`) only if every segment matches `[A-Za-z0-9_.-]+`; names with `anyOf[...]` and similar give `""`.
- **Noise control (measured 2026-12-03):** Stripe `2026-08-26.dahlia` → `2026-09-30.endive` gives 22,869 entries at level ≥ warn, 19,999 of them `response-property-enum-value-added` and 44 on the request side; GitHub 2022-11-28 → 2026-03-10 gives 253; OpenAI a week of commits gives 485 (mostly `enum` → `const` refactors). So response-side checks are drafted only when their id contains `removed` or `became-optional` (a field the consumer reads may be gone); other response-side changes (widening, type and composition changes) are counted in the notes. Entries with the same (kind, operation, pointer) are merged into one change (the per-status duplicates). A draft over 200 changes is refused with a message to narrow it with `--only`.

## 7. Kinds (`registry/kinds.yaml`, `registry/kinds.py`)

- `kinds.yaml` v1: the 23 kinds of manifest spec §10, entry format as there (`kind`, `group`, `description`, `default_category`, `max_fixability` — `null` for `webhook-event-added`, which is adoption-only — `example_ref` optional, `deprecated`, `replaced_by`).
- `registry/oasdiff-checks.yaml`: the pinned oasdiff check list (`id`, `level`, `description`), generated by `oasdiff checks` at 1.41.0. Regenerate on each oasdiff upgrade (manifest spec §10 governance); the command is documented at the top of the file.
- `kinds.py` loads both (Pydantic models, cached). Collision check: no `kinds.yaml` kind is an oasdiff check id — a unit test over the committed files, plus an integration test that the installed oasdiff's `checks` output equals the committed list.

## 8. Registry CI (`registry/validation.py`, `apimend registry check`)

`validate_manifest(manifest, *, kinds, oasdiff_checks, from_spec, to_spec, known_change_ids) -> list[str]` returns every problem (it never stops at the first):
1. schema (already enforced when loading);
2. `kind` is in the pinned oasdiff list or `kinds.yaml`;
3. `sunset_at ≥ deprecated_at` (schema);
4. operation targets exist in the `from_version` spec; replaced/added targets exist in `to_version` (existing functions). Field level: a `rename_field`'s `from` is a request property in the from-spec and its `to` one in the to-spec; an `add_required_field`'s `pointer` is a request property in the to-spec. Properties are found by `tools/openapi_spec.request_properties(doc, operation, location)`, which walks the operation's parameters and request body (JSON and form media types) through local `$ref`s and `allOf`/`anyOf`/`oneOf`. `rename_field` and `add_required_field` are refused on `response.*` locations (the Fixer only rewrites outgoing requests);
5. webhook targets: not in the schema yet (S7); nothing to check;
6. `report_only` → only `manual` (schema);
7. `fixability` ≤ the registry kind's `max_fixability` (order `report_only` < `assisted` < `auto`); a kind with `null` max may appear only with `category: feature` and `adoption`;
8. `adoption` only on `category: feature`; `adoption.replaces` references a change id in the registry (or this manifest).
Plus the existing file rules (file stem = release id, parent dir = provider id) and, for `generated` provenance, every change has ≥ 1 evidence URL.

Schema additions: `Change.adoption: Adoption | None` (`suggest_when`, `benefit`, `replaces`) and `Release.from_spec` / `to_spec: SpecPin | None`. Both optional; existing manifests stay valid. `ChangeEvent` does not carry `adoption` yet (adoption policy is S8).

**Where specs come from in CI:** pinned specs via `sources.py` (cache, network on miss); unpinned manifests via `--spec-dir DIR` (`<dir>/<provider>/openapi-<version>.json`, the AcmePay fixture layout). A manifest with neither fails check 4 ("no spec to check targets against").

- `apimend registry check [PATH…]` (default: every manifest under the package's `registry/providers/`), exit 1 on any problem, one line per problem.
- Unit tests (`tests/registry/`): every manifest runs checks 1–3, 6–8 offline; AcmePay also runs check 4 against its fixtures. Real-provider manifests run check 4 only in the network job.
- New CI job `registry`: installs oasdiff 1.41.0 from its GitHub release (checksum-verified), restores the spec cache (`actions/cache`), runs `apimend registry check --spec-dir tests/fixtures` and the oasdiff-list integration test.

## 9. Watcher drafting

**Deterministic skeleton** (`agents/watcher.py`, pure function `skeleton(...)`): one `Change` per mappable oasdiff entry at level ≥ warn whose path matches `--only` (all paths when absent).
- id `<provider>/<to_version>/<slug>`, slug from check id + path + pointer (lowercased, `[a-z0-9-]`, ≤ 60 chars, `-2`, `-3` for collisions in diff order); `operation_id` from oasdiff.
- `fixability: assisted` (`report_only` if the kind's max says so); transforms `[manual: {guidance: <oasdiff text>}]`; summary = oasdiff text (sanitized, ≤ 300 chars); evidence = `[to_spec permalink]`; lifecycle from deprecation/sunset details when oasdiff gives them.
- `release`: id `<provider>-<to_version>`, `provenance: generated`, `reviewed_by: []`, `published` = `--published` (default: today), `sources` = changelog URLs fetched, pins for both specs. `provider:` block from the source table.

**LLM enrichment** (`LLMWatcher`, `agents/prompts/watcher.md`, role `watcher` in `agents/base.py` resolution): batches of 20 skeleton changes, at most 100 sent per run (the rest stay skeleton, with a note). The prompt holds the skeleton changes (id, kind, target, oasdiff text), the supported transform vocabulary, the registry kinds, and the changelog text inside a `<provider-data>` block the model is told never to obey. Read-only tool `operation_schema(version, operation, location)`: the request/response schema excerpt from either spec, ≤ 6,000 chars (built on `tools/openapi_spec.py`).

Output (structured): `enrichments[]` keyed by skeleton change id (summary, transforms, guidance, fixability, confidence_hint, evidence URLs) and `added[]` (changelog-only changes: a registry kind, an operation that exists in the from-spec (and matches `--only`), all fields, ≥ 1 changelog URL as evidence).

**Validation after the model** (deterministic, per item; a failing item is dropped and noted, the skeleton change stays):
- ids refer to skeleton changes; `added` kinds are registry kinds (oasdiff-visible changes must come from oasdiff);
- evidence URLs ⊆ fetched changelog URLs ∪ the two spec permalinks; every change ends with ≥ 1;
- fixability ≤ kind max; `auto` only if every transform is deterministic (`rename_field`, `replace_operation`, header `bump_version`); `report_only` ⇒ only `manual`;
- the whole `Change` validates against the schema, and its targets and fields against the specs (§8 check 4, including the field-level rule). A transform that fails is dropped, and the change keeps its `manual` skeleton transform.
- Model text is sanitized (`repo_tools.sanitize`) before it is stored; the YAML is written with `yaml.safe_dump`.

Budget, errors: as for other agents (`run_structured`, `RunBudget`). A model error or exhausted budget keeps the skeleton and notes why. No model configured → skeleton only.

**Sequencing** lives in `orchestrator/drafting.py` (`draft_release(...) -> DraftResult(manifest, notes)`): resolve both versions → fetch specs + changelogs → `diff_specs` → skeleton → `LLMWatcher` (if a model resolves) → validate (§8) → return. The CLI writes the YAML and prints notes.

## 10. CLI

- `apimend registry draft <provider> --from <v[@ref]> --to <v[@ref]> [--out DIR] [--only PATH_PREFIX]… [--changelog URL]… [--published DATE] [--refresh] [--model M] [--config FILE] [--max-cost USD]` → writes `<out>/<provider>/<provider>-<to_version>.yaml` (default `--out registry-drafts`), refusing to overwrite an existing file. Models and budget only from flags/`--config`, like `scan`.
- `apimend registry check [PATH…] [--spec-dir DIR] [--refresh]`.
- `scan` / `fix` / `run`: `--spec` / `--to-spec` optional; when absent and the manifest pins the spec, it is fetched (cached, sha256-checked); when absent and unpinned, the existing "needs --spec" error.

## 11. Demo and the human step

1. Install oasdiff 1.41.0. Draft one release per provider, narrowed with `--only` where the diff is large (pairs chosen during implementation from recent versions with real breaking changes), with a model from `~/.config/apimend/eval-nvidia.env`.
2. `apimend registry check` passes on all three drafts; commit them under `src/apimend/registry/providers/<provider>/`.
3. **The user** reviews one, deletes the changes they did not check, and sets `provenance: community` and `reviewed_by`. Provenance is per release and a release has one file, so the trimmed manifest replaces the draft; the deleted changes leave the registry and can be re-drafted later under the same ids (slugs are deterministic).
4. A small test repo with raw `requests`/`httpx` calls hit by that change, pushed to a GitHub repo the user owns; `apimend run` (or the Action) opens a draft PR from the promoted manifest, with specs fetched from its pins.

## 12. Docs to update in the same PR

Design doc: changelog v0.9, layout (`tools/sources.py`, `tools/openapi_diff.py`, `registry/kinds.py`, `registry/oasdiff-checks.yaml`, `orchestrator/drafting.py`), decisions log rows (versions = API versions + pins in manifests; oasdiff pin and `changelog` over `breaking`; skeleton + LLM enrichment; registry CI split offline/network; `--spec` optional with pins; changelog fetching and cache). Manifest spec v0.4: `release.from_spec`/`to_spec`, `adoption` implemented, kinds governance pointer to `oasdiff-checks.yaml`. Plan: tick S6 boxes. CLAUDE.md commands: `apimend registry draft|check`.

## 13. Left to the builder

- Exact oasdiff JSON field names and the pointer extraction per check family (from `oasdiff schema` and real output).
- The default changelog URLs per provider and which pages are fetchable.
- The concrete release pairs for the three drafts.
- Prompt wording, batch sizes within the stated caps, slug details.
- How the CI job installs oasdiff (release tarball + checksum is the expectation).
- The manifest version string for the new optional fields (`0.3.x` patch is fine: existing files stay valid).
- Whether the Action's `spec` / `to-spec` inputs become optional too (expected: yes, matching the CLI).
