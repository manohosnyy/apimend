# apimend Implementation Plan

Built in **vertical slices**, not dates. Each slice is a thin end-to-end path that works, can be demoed, and is tested, so the project is usable after every slice rather than only at the end.

The order is deliberate: **deterministic value first, LLMs only where determinism runs out.** Slices 1–3 ship a working tool with no model calls at all. That makes the core trustworthy and testable before any agent touches it.

Design references: `docs/design-doc.md`, `docs/manifest-spec.md`. Rules for working in the repo: `CLAUDE.md`.

---

## How to use this plan

- Work on **one slice at a time**, in order, unless the dependency map says slices can run in parallel.
- A slice is done only when every item in its **Done when** list and the global Definition of Done are met.
- If a slice reveals a design change, update the design doc and its decisions log in the same PR.
- Keep each PR to one task within a slice where possible.

### Global Definition of Done (every slice)
- [ ] `ruff check`, `ruff format --check`, `pyright` (strict) and `pytest` pass in CI.
- [ ] Unit tests make no network or real model calls.
- [ ] New behavior has fixture-based tests; new transforms have before/after tests.
- [ ] Hard rules in `CLAUDE.md` still hold (no LLM in `tools/`, agents use tools only, secrets untouched).
- [ ] The slice's demo runs from a clean checkout using the documented command.
- [ ] Docs updated if behavior or a decision changed; this plan's checkboxes ticked.

### Dependency map
```
S0 → S1 → S2 → S3 ─────────────→ S8
            │                     ↑
            ├→ S4 → S5 ─→ S7      │
            │         └─→ S9      │
            └→ S6 ────────────────┘
                                  S10 (after all)
```
- S4 and S6 can run in parallel after S2.
- S7 and S9 can run in parallel after S5.

### Planned runtime dependencies (pre-approved)
`pydantic`, `pydantic-ai` (installed as `pydantic-ai-slim`, provider extras added as needed), `httpx`, `typer`, `structlog`, `pyyaml`, `libcst` (Python code transforms), `ast-grep-py` (structural search), `openapi-core` (request/response validation against specs). External binary: `oasdiff`. Anything else: ask first. `semgrep` is deferred; add it only if ast-grep + libcst prove insufficient.

---

## S0: Walking skeleton

**Goal:** an empty but real project that installs, runs and passes CI.

**Tasks**
- [x] `pyproject.toml` (uv, Python 3.11+), `src/apimend/` package with all top-level modules from the design doc as empty packages.
- [x] CLI via `typer`: `apimend --version`, `apimend scan`, `apimend fix` (stubs).
- [x] CI workflow: ruff, pyright strict, pytest.
- [x] `tests/conftest.py` sets `pydantic_ai.models.ALLOW_MODEL_REQUESTS = False`.
- [x] `apimend.errors` exception hierarchy; `structlog` setup.
- [x] `examples/sample-repo/`: a tiny Python app calling a fake provider, **AcmePay**, with `requests` and `httpx`, plus its own pytest suite that mocks the API.
- [x] `tests/fixtures/acmepay/openapi-2026-05-01.json` and `openapi-2026-11-01.json` (hand-written old and new specs).

**Done when**
- [x] `uv run apimend --version` works and CI is green. *(First green GitHub run: PR #6, 2026-12-02.)*
- [x] The sample repo's own tests pass against the *old* API shape.

**Demo:** `uv run apimend --version` and a green CI run.

---

## S1: Report one breaking change (no LLM)

**Goal:** given a hand-written manifest, find every affected call site in the sample repo and print a report.

**Scope:** `models/`, `registry/schema.py` (subset), `tools/code_search.py`, `tools/http_resolver.py`, `orchestrator/` skeleton, deterministic Watcher and Analyst.

**Tasks**
- [x] `models/`: `ChangeEvent`, `ImpactReport`, `CallSite`, `RunState`.
- [x] `registry/schema.py` subset: `Manifest`, `Provider`, `Release`, `Change`, `operation` target, `rename_field` transform, `fixability`, `provenance`. JSON Schema export.
- [x] Hand-written manifest `src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml` with one change: `rename_field /source → /payment_method` on `POST /v1/charges`.
- [x] `tools/code_search.py`: ast-grep queries for `requests.*` / `httpx.*` calls and `Session`/`Client` method calls.
- [x] `tools/http_resolver.py`: resolve **literal** URLs and f-strings with literal hosts to `(method, path)`; match against OpenAPI paths including path templates.
- [x] `orchestrator/pipeline.py`: state machine with Watcher → Analyst stages (both deterministic functions for now, behind the agent interface).
- [x] `apimend scan <repo> --manifest <file> --spec <from_version spec>` prints a table plus JSON output (`--json`).

**Done when**
- [x] `scan` finds 100% of the literal-URL call sites in the sample repo, with zero false positives, verified by a test.
- [x] Manifest validation tests: schema, `sunset_at ≥ deprecated_at`, target exists in the `from_version` spec.

**Demo:** `uv run apimend scan examples/sample-repo --manifest src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml --spec tests/fixtures/acmepay/openapi-2026-05-01.json` (`--spec` until S6 fetches specs; see design doc §13)

---

## S2: Fix it deterministically and verify the contract (no LLM)

**Goal:** apply the fix, run the repo's tests, and prove the rewritten requests match the **new** spec even though the tests mock the API.

**Scope:** deterministic Planner and Fixer, `tools/sandbox.py`, `tools/checks.py`, `tools/contract_check.py`, `tools/secret_guard.py`, Verifier (deterministic part).

**Tasks**
- [x] `models/`: `MigrationPlan`, `FixStrategy`, `VerificationReport`.
- [x] `tools/sandbox.py`: git worktree per run; async subprocess with timeout and no `shell=True`; the only place allowed to shell out.
- [x] Transform engine: `rename_field` implemented with `libcst` for dict literals and keyword args passed as `json=` / `data=` / `params=`.
- [x] `tools/checks.py`: run pytest, ruff, and the repo's type checker if configured; parse results.
- [x] **`tools/contract_check.py` (the moat):** a pytest plugin injected during verification that records outgoing requests at the client layer (`requests.Session.send`, `httpx.Client.send`, `httpx.AsyncClient.send`), *before* mocking libraries intercept them, and validates each against the `to_version` spec with `openapi-core`.
- [x] `tools/secret_guard.py`: reject diffs that add literal credentials, change which env var or secret is referenced, or touch secret config.
- [x] Planner: route by `fixability` (only `auto` handled now). Fixer: apply transforms. Verifier: checks + contract check + secret guard → `VerificationReport`.
- [x] `apimend fix <repo> --local`: creates a local branch with the diff and writes `apimend-report.md`.

**Done when**
- [x] After `fix`, the sample repo's tests pass **and** the contract check passes against the new spec.
- [x] Negative test: a deliberately wrong fix (e.g. renamed to the wrong field) passes the repo's mocked tests but **fails** the contract check.
- [x] Negative test: a diff touching an API key reference is blocked by `secret_guard`.

**Demo:** `uv run apimend fix examples/sample-repo --local --manifest src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml --spec tests/fixtures/acmepay/openapi-2026-05-01.json --to-spec tests/fixtures/acmepay/openapi-2026-11-01.json`, then `git show apimend/acmepay-2026-11-01` and `apimend-report.md` (`--spec`/`--to-spec` until S6; the run commits a local branch in this repo, so delete it with `git branch -D apimend/acmepay-2026-11-01` before running again).

---

## S3: Open a draft PR from a GitHub Action

**Goal:** the full loop on GitHub: scheduled Action → draft PR with evidence.

**Scope:** deterministic Liaison, `tools/github.py`, `orchestrator/policy.py`, `config.py`, `action/`.

**Tasks**
- [x] `config.py`: load and validate `.apimend.yml` (`providers`, `autonomy`, `adoption`, `schedule`, `models`, `budget`, `conventions`).
- [x] `orchestrator/policy.py`: action = most conservative of fixability, trust tier, Verifier result, autonomy.
- [x] `tools/github.py`: create branch, push, open draft PR or issue; hidden `<!-- apimend:meta {...} -->` block in every body.
- [x] Liaison (templated, no LLM yet): PR body with summary, evidence links, sunset date, affected call sites, verification results.
- [x] Dedup from PR metadata: skip a change id that already has an open or merged apimend PR.
- [x] `action/action.yml` + entrypoint; example workflow with a `concurrency` group and least-privilege permissions.
- [x] Push the sample repo to a public test GitHub repo for the demo. *([manohosnyy/apimend-demo-shop](https://github.com/manohosnyy/apimend-demo-shop).)*

**Done when**
- [x] A scheduled run on the test repo opens exactly one draft PR; a second run opens none (dedup). *(The scheduled workflow in apimend-demo-shop, started by hand on 2026-12-02: one run opened [draft PR #1](https://github.com/manohosnyy/apimend-demo-shop/pull/1), the next reported "1 already handled". Its first run found the shallow-clone push bug fixed in 0d69501.)*
- [x] `autonomy: issue` produces an issue instead of a PR; `report` produces only the Action summary. *(`tests/orchestrator/test_github_run.py`)*

**Demo:** run the Action manually on the test repo and open the resulting draft PR.

> **Milestone: deterministic MVP.** After S3, apimend works end-to-end for hand-written manifests with `auto` fixes and no model at all.

---

## S4: First LLM agent — the Analyst handles real-world code

**Goal:** find call sites that static rules miss: wrapper clients, URLs assembled across functions, base URLs from env or settings, and SDK calls.

**Scope:** `agents/base.py`, `agents/analyst.py`, `evals/` (first version).

**Tasks**
- [x] `agents/base.py`: agent factory, per-role model resolution from config (`provider:model`), retries on structured-output failure, budget tracking.
- [x] Analyst agent: takes static candidates plus repo context via tools, returns `ImpactReport` with per-site confidence and reasoning. Static matches stay; the LLM adds and scores ambiguous ones.
- [x] Extend `examples/` with `sample-repo-wrapped/` (an internal `AcmeClient` wrapper, env base URL, SDK calls via `sdk_symbols`).
- [x] `evals/` v1: cases (repo + manifest + expected call sites), runner, precision/recall scoring, per-model results table.
- [x] Unit tests for the agent with `TestModel` / `FunctionModel`.

**Done when**
- [x] Analyst recall ≥ 95% and precision ≥ 90% on the eval set with at least two different model providers. *(2026-12-03: `groq:openai/gpt-oss-120b` and `groq:qwen/qwen3.8-27b` both scored 100% recall and 100% precision; see `evals/RESULTS.md`. Both are on Groq: two model families from one provider, which the project owner accepted for S4. Google's free tier was rate-limited.)*
- [x] Unit tests pass with no model calls.

**Demo:** `apimend scan examples/sample-repo-wrapped` finds wrapper-based call sites that S1 missed, with confidence scores.

---

## S5: LLM Fixer, Critic and the repair loop

**Goal:** handle `assisted` changes that need judgment, with a self-correcting loop.

**Scope:** `agents/planner.py`, `agents/fixer.py`, `agents/verifier.py` (Critic), orchestrator repair loop.

**Tasks**
- [x] Planner agent: choose codemod vs LLM edit vs escalate; group sites into PRs; respect `conventions`. *(Grouping is per site: edit it (PR) or escalate it (issue); one PR per release stays, design doc §13.)*
- [x] Fixer agent: edits through sandbox file tools only; updates tests; follows `migration.guidance`. *(`tools/workspace.py` is its only write path; only the sites' files and test files.)*
- [x] Critic agent: reviews the diff against the manifest and spec **without** seeing the Fixer's reasoning; returns structured objections.
- [x] Repair loop: Verifier fail → structured feedback → Fixer, up to `max_repair_rounds`; then downgrade to issue. *(Plus a codemod-only fallback so auto changes in the same release still get their PR.)*
- [x] Transforms: `add_required_field`, `replace_operation`, `bump_version`, `manual`. *(`replace_operation` and header `bump_version` have codemods; `add_required_field`, path `bump_version` and `manual` go to the LLM Fixer, and the contract check enforces each.)*
- [x] Budget enforcement: stop cleanly with a report when `max_llm_cost_per_run` is reached.
- [x] Evals v2: fix cases with expected outcomes; score = contract-valid + tests pass + Critic accept. *(`python -m evals.run --suite fix`, 5 cases.)*

**Done when**
- [x] ≥ 80% of `assisted` eval cases end with a verified fix; the rest end as issues, never as bad PRs. *(2026-12-03: 5/5 verified, 0 bad PRs, with Mistral Large 4 on NVIDIA's free endpoint at `8061ee3`; one run per case. Groq and Gemini free tiers could not finish the suite. See `evals/RESULTS.md`.)*
- [x] A test proves the Critic never receives the Fixer's reasoning. *(`tests/agents/test_critic.py::test_critic_never_receives_fixer_reasoning`.)*

**Demo:** an `add_required_field` change fixed end-to-end with one visible repair round in the report. *(Scripted: `tests/test_fix_assisted.py`. Real model: qwen3.8-27b on `evals/repos/refund-desk`, see `evals/RESULTS.md`.)*

---

## S6: Watcher on real providers and generated manifests

**Goal:** stop hand-writing manifests. Detect real changes for Stripe, GitHub and OpenAI and draft manifests automatically.

**Scope:** `tools/openapi_diff.py`, `tools/sources.py`, `agents/watcher.py`, `registry/kinds.yaml`, registry CI.

**Tasks**
- [x] `tools/openapi_diff.py`: run `oasdiff breaking` / `changelog` with JSON output; map check IDs to manifest `kind`s.
- [x] `tools/sources.py`: fetch spec versions for the three providers from their public spec repos; fetch changelog pages; cache by version.
- [x] Watcher agent: turn oasdiff output + changelog text into `generated`-tier manifests, filling `migration`, `guidance`, `fixability`, and `evidence` for every claim.
- [x] `registry/kinds.yaml` v1 (the 23 kinds from the spec) + collision check against the pinned oasdiff check list.
- [x] Registry CI: all validations from manifest spec §9.
- [x] `apimend registry draft <provider> --from <v> --to <v>` writes draft manifests for review.

**Done when**
- [x] Drafts for one real release per provider pass registry CI. (2026-12-03: `stripe-2026-09-30.endive`, `github-2026-03-10`, `openai-2026-12-01`, drafted with `nvidia/nemotron-3-ultra-550b-a55b`)
- [x] A human reviews and promotes at least one of them to `community`, and S3's flow uses it on a test repo. (2026-12-03: `github-2026-03-10` promoted by @manohosnyy; `apimend run` with no `--spec` opened https://github.com/manohosnyy/apimend-demo/pull/1, contract-verified against the pinned 2026-03-10 spec)

**Demo:** diff two real spec versions of one provider → draft manifest → reviewed → used.
Recorded 2026-12-03: `uv run apimend registry draft github --from 2022-11-28 --to 2026-03-10 --only '/repos/{owner}/{repo}/issues' --model openai-chat:nvidia/nemotron-3-ultra-550b-a55b` → 23 changes; review kept the two request-side `assignee` removals; `GITHUB_TOKEN=… uv run apimend run <demo> --github-repo manohosnyy/apimend-demo --manifest src/apimend/registry/providers/github/github-2026-03-10.yaml` → draft PR switching `assignee` to `assignees: [login]` (private demo repo).

---

## S7: Webhooks

**Goal:** fix the receiving side: handlers that parse provider webhook payloads.

**Tasks**
- [x] Schema: `webhook` target type, `payload_shape_change` transform.
- [x] `tools/webhook_resolver.py`: find handlers via event-type dispatch (`event.type == "..."`, dict routing tables, decorator registration).
- [x] Verifier: generate fixture payloads from the `to_version` spec's `webhooks` schemas/examples and run handlers against them.
- [x] OpenAPI 3.0 fallback: evidence required, fixability capped at `assisted`.
- [x] Sample repo: add a Flask or FastAPI webhook endpoint for AcmePay events.

**Done when**
- [x] A webhook payload rename is detected, fixed and verified against a spec-generated fixture.

**Demo:** `apimend fix` on the sample repo produces a PR that updates a webhook handler.
Recorded 2026-12-04: `uv run apimend fix <copy of examples/sample-repo> --local --manifest src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml --spec tests/fixtures/acmepay/openapi-2026-05-01.json --to-spec tests/fixtures/acmepay/openapi-2026-11-01.json --python examples/sample-repo/.venv/bin/python --report <report>.md` (the copy is a fresh `git init` + commit, as in `tests/test_fix_sample_repo.py`) printed `Verified: 4 call sites rewritten in 3 files. Branch apimend/acmepay-2026-11-01 (f76f4f4448fd). Report: <report>.md`; `git diff --name-only main apimend/acmepay-2026-11-01` lists `acme_shop/billing.py`, `acme_shop/checkout.py` and `acme_shop/webhooks.py`; the report's `webhooks` row reads `passed | 1 webhook handler ran against the 2026-11-01 fixtures` and the site row `acme_shop/webhooks.py:12:1 | webhook:table | applied`. Webhook handlers are codemod-only in S7 (design doc §13).

---

## S8: Memory and working with reviewers

**Goal:** apimend learns what each team accepts and responds to review comments.

**Tasks**
- [x] `memory/store.py` protocol; `branch_store.py` (orphan branch `apimend/state`, compare-and-swap writes); `local_store.py`; `rebuild.py` from PR/issue metadata.
- [x] Record outcomes: merged, closed-unmerged with a short summary of the reason; never re-propose rejected changes unless the manifest changes.
- [x] Learned conventions fed to Planner/Fixer; `conventions:` in config always wins.
- [x] Comment-triggered runs: `/apimend fix <instruction>` and review comments on apimend PRs → Liaison/Fixer update the same PR.
- [x] Adoption policy: digest issue updated in place, piggyback notes on migration PRs, `adoption: pr` opt-in.

**Done when**
- [x] Deleting the state branch and re-running rebuilds equivalent memory from PR metadata (test).
- [x] A review comment asking for a change results in a new commit on the same PR.
- [x] Memory contains no code, payloads or secrets (test scans the stored JSON).

**Demo:** reject a PR with a comment, run again (no re-proposal), then ask for a change on another PR and watch it update.

Recorded 2026-12-06 on [manohosnyy/apimend-demo](https://github.com/manohosnyy/apimend-demo) (private), from GitHub Actions with the example workflows (action pinned to f737215) and `openai-chat:nvidia/nemotron-3-ultra-550b-a55b`: the first run reported "2 already handled" and rebuilt memory on `apimend/state` from PR #1's metadata; `/apimend fix add a short comment above each assignees line …` on PR #1 pushed verified commit `5281db1` (tests, contract and Critic passed) with a reply; closing PR #1 with "we're moving this bot to the GraphQL API" and running again recorded `outcome: closed` with that reason (`learned: true`) in memory and the PR's meta block, and opened nothing. Same PR for both halves, in the opposite order.

---

## S9: Behavioral, auth and SDK changes

**Goal:** cover the remaining change kinds from the manifest spec.

**Tasks**
- [x] Transforms: `change_default`, `error_contract_change`, `change_auth_header`, `change_type`, `change_enum`, `move_field`, `remove_field`, `add_optional_header`.
- [x] `report_only` routing to issues/digest with clear admin instructions (scopes, rate limits).
- [x] Auth policy from manifest spec §11, including the draft-PR cap for `auth-flow-changed`.
- [x] SDK kinds: `sdk_symbols` matching and `sdk-symbol-renamed` / `sdk-signature-changed` fixes.
- [x] Evals cover at least one case per transform.

**Done when**
- [x] Every transform in the spec has a before/after unit test and at least one eval case.
- [x] `secret_guard` blocks a crafted malicious `change_auth_header` attempt (test).

**Demo:** one release with a header-format change (auto PR), a new required scope (issue) and a default change (pinned old value).

Run as a test, not live: `test_s9_demo_one_release_three_outcomes` (manifest `tests/fixtures/manifests/acmepay-s9-demo.yaml`) runs one release with a header-format change, a new required scope and a default change on the unmodified sample repo. It gives one verified non-draft PR (the auth scheme, the pinned `limit=10` and the updated test expectation) and one admin issue (the scope). SDK changes are covered by `sdk-symbol-renamed` and `sdk-signature-changed`.

---

## S10: Launch readiness

**Goal:** something strangers can install and trust.

**Tasks**
- [ ] README: problem, 60-second quickstart, how verification works, safety guarantees, comparison with Dependabot and coding agents.
- [ ] Model capability matrix published from evals (which models pass which roles).
- [ ] Dogfood on 3–5 real open-source Python repos that use Stripe, GitHub or OpenAI APIs, running on **forks**; only open upstream PRs with maintainer interest.
- [ ] `CONTRIBUTING.md` with a "write a manifest" guide; issue templates for new providers and kinds.
- [ ] Release: PyPI package, GitHub Marketplace Action, versioned JSON Schema for manifests.
  - Plumbing done in PR 1; publishing is the owner's per `docs/runbooks/release.md`.
- [ ] Security review of the Action's permissions, sandbox and secret guard.
  - PR 2 (sandbox and Action hardening) done; PR 2b (secret guard, prompt data blocks and registry free-text lint hardening) done; the two-job split and docs follow.

**Done when**
- [ ] A new user goes from zero to a draft PR on their repo in under 10 minutes following the README.
- [ ] At least one real-world fix PR merged by an outside maintainer.

---

## Later (not planned yet)
- More languages (TypeScript first), more providers.
- GitHub App and hosted registry API.
- Signed `provider`-tier manifests (Sigstore).
- Vendor sandbox replay in the Verifier.
- LLM edits of webhook handlers; header-based dispatch (e.g. GitHub's `X-GitHub-Event`).
