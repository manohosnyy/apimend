# apimend: Design Doc (v0.16)

*Open-source, model-agnostic agentic engine that turns API changes into verified Pull Requests. "Dependabot for APIs."*

**Changelog**
- v0.16: the query-string rule covers every payload codemod (`rename_field`, `change_enum`, `remove_field` too) and looks through names the URL uses; `rename_field` treats a store or read through a nested pointer's parent as unresolved, never writes a name Python rejects into `dict(...)`, and is unresolved for a payload it cannot see (§13).
- v0.15: S9 PR 1 (payload transforms) decisions: the payload walker and its hooks, the deterministic value codemods (`change_default`, `change_enum`, `remove_field`, inline-only `move_field`), the conditional-mapping rule, value literal rendering, the LLM-only transforms and their Verifier checks, the three-PR split of S9; `evals/fix_cases/ledger-*` (§13); after the final review, `change_default` refuses any query site whose URL shows a query string and writes bools in a query or form as wire strings, and a value that binds or suspends is never removed or moved (§13); layout adds `tools/value_transforms.py`.
- v0.14: model keys reach the Action's apimend process through a private file (`model-env` input), never the environment the repo's tests start from (§13).
- v0.13: S8 PR 3 (feature adoption) decisions: the `digest` action and feature routing, one digest issue per repo with its state in a hidden block (never replaced when closed or unreadable), digest entries keyed by change id with "Adopted in #N", piggyback notes, `adoption: pr` feature PRs from a second pass on `apimend/<release>-features`, render-time markup neutralising, feature-pass errors as notes, writers-only outcome learning, the live permission check runbook and its result, the feature pass waiting for open migration PRs (§8, §9, §13).
- v0.12: S8 PR 2 (`apimend respond`) decisions: head-ref check, reply identity, unanswered comments, merge base from GitHub, revision plans, Critic scope, exit codes, trigger filters, push lease, `conftest.py` protection, the instruction as the task, token isolation for authenticated git, untrusted meta parsing, no memory or PR-text writes; the comment classifier evals (`evals/classify_cases/`) (§10, §13). Review fixes: write-permission check (fail closed), reply retry after a push, classifier call cap, event filters before manifest and spec loading, scope check before the commit, meta block size bound (§10, §13).
- v0.11: S8 PR 1 (repo memory) decisions: Git Data API compare-and-swap store, `PRMeta` v2, outcome learning and the text scrubber, dedup digest rule, learned-rule ordering and `conventions.learn`, branch naming, `autonomy: report` writes nothing, memory writes and local reads (§9, §13), the outcome evals (`evals/outcome_cases/`).
- v0.10: S7 decisions: webhook as operation `webhooks.<event>.post`, handler sites and dispatch styles, the `payload_shape_change` codemod and its refusals, the `webhooks` check and its fixture, the `webhooks`-object rule for the OpenAPI 3.0 fallback, no LLM for webhooks, consumer tests not rewritten, a branch handler's shared code checked for stale reads, unfollowed handlers surfaced in `fix`/`run`, body-only fixture validation with the event name in the generated type (§13); layout adds `tools/payload_transforms.py`, `tools/webhook_fixtures.py`, `tools/webhook_check.py`, `tools/_webhook_harness.py`; `tools/webhook_resolver.py` is real.
- v0.9: S6 decisions: manifest versions are provider API versions pinned to spec permalinks, spec fetching and cache, oasdiff 1.41.0 pinned with its check list, check-id mapping and noise control, deterministic skeleton + LLM enrichment, promotion by `--only` and trimming, registry CI split offline/network, `--spec` optional with pins (§13); layout adds `registry/kinds.py`, `registry/oasdiff-checks.yaml`, `registry/ci.py`, `orchestrator/drafting.py`; `tools/sources.py` and `tools/openapi_diff.py` are real.
- v0.8: S5 decisions: secret guard on ASTs, LLM stages in `fix`/`run`, draft PR as the ceiling for LLM work, per-site grouping, Fixer edit scope, repair loop, codemod fallback, budget stop, `bump_version`, the Critic, fix evals (§13); layout adds `tools/workspace.py`, `tools/operation_transforms.py`, `agents/repo_tools.py`, `orchestrator/stages.py`, `orchestrator/repair.py`, `evals/fix_cases/` and the fix-eval repos.
- v0.7: S4 decisions: agent factory, model resolution and budget, provider extras, SDK call sites, verified LLM Analyst sites, Analyst scope (§13); layout adds `tools/repo_files.py`, `evals/` (cases, repos, scoring, runner), `examples/sample-repo-wrapped/`.
- v0.6: S3 decisions: GitHub mode (`apimend run`), action routing caps, dedup, delivery grouping, PR body safety, token handling in the Action (§13); layout adds `models/delivery.py`, `orchestrator/github_run.py`, `action/entrypoint.sh`.
- v0.5: S2 decisions: contract recording and coverage, sandbox environment, local fix delivery, `secret_guard` rules (§13); layout adds `models/fix.py`, `tools/transforms.py`, `tools/_contract_recorder.py`, `report.py`.
- v0.4: Closed all open questions. Name decided (**apimend**); repo-memory persistence designed (§9). Manifest-level questions closed in manifest spec v0.3.
- v0.3: Synced with manifest spec v0.2: `adoption` config key, action-routing rule, webhook handlers in Analyst scope; closed manifest-format and registry-bootstrap questions.
- v0.2: Decided framework (PydanticAI agents + plain-Python orchestrator); added package layout.
- v0.1: Initial design.

## 1. Problem
API providers ship breaking changes, deprecations and new features. Consumers find out late, usually when production breaks. Changelogs go unread. Coding agents have made it normal to let tools change a codebase, but nothing connects *a provider's change* to *the affected code in a consumer's repo*.

## 2. Positioning (from the stress-test)
- **Not competing on package bumps.** GitHub (Dependabot alerts assignable to Copilot/Claude/Codex, since Apr 2026) and GitLab (auto-remediation, Jul 2026) already fix failing dependency bumps natively and for free.
- **Wedge: HTTP-level API changes that never show up as a package bump.** Raw `requests`/`httpx` calls, versioned APIs (e.g. Stripe's dated versions), endpoint deprecations with sunset dates, webhook payload changes, and SDK regeneration breaks.
- **Moat: knowledge + verification, not the agent loop.**
  1. An open **migration-manifest spec** plus a community **change registry** (like DefinitelyTyped, but for API changes). Spec: `claude/manifest-spec.md`.
  2. A **Verifier** that checks fixes against the new API contract, not just the consumer's (often mocked) tests.

### Landscape
| Category | Players | Gap we fill |
|---|---|---|
| Platform-native | GitHub Dependabot + agents, GitLab Duo | Only triggered by package bumps |
| Migration infra | Codemod.com, Moderne/OpenRewrite, Infield | Library/framework focused, not HTTP API contracts |
| RFS clones | Patch (TS/JS), ApiPatch, others | Thin agent loop, no contract verification, no shared registry |

## 3. Design principles
1. **Tools establish facts, LLMs handle ambiguity.** Anything checkable deterministically (diffs, AST matches, schema validation, tests) is checked deterministically.
2. **Explicit orchestration.** A typed state machine, not free-form agent chat.
3. **Calibrated autonomy.** Agents decide, but every decision has a confidence score and a fallback (draft PR → issue → skip). Never auto-merge.
4. **Model-agnostic.** No dependence on any single provider's features.
5. **Evidence in every PR.** Reviewers see why the change was needed and how it was verified.
6. **Never touch secrets.** Agents may change *how* a credential is sent, never read, write, generate, move or log its value.

## 4. Architecture

```
Sources (OpenAPI specs, SDK releases, changelogs, migration manifests)
      │
 ① Watcher ──► ChangeEvent
      │
 ② Analyst ──► ImpactReport
      │
 ③ Planner ──► MigrationPlan
      │
 ④ Fixer ◄──► ⑤ Verifier/Critic   (repair loop, max N rounds)
      │
 ⑥ Liaison ──► PR / draft PR / issue / digest / skip  ◄──► human reviewers
```

| Agent | Reasons about | Tools | Decides | Output |
|---|---|---|---|---|
| Watcher | Is the change real and relevant? | oasdiff, release feeds, changelog fetcher, manifest registry | Emit or ignore; drafts `generated`-tier manifests when none exist | `ChangeEvent` (kind, target, before/after, sunset date, fixability, source evidence) |
| Analyst | Which code is affected: call sites (incl. wrappers, string-built URLs, env base URLs) **and webhook handlers** (event-type dispatch)? | tree-sitter / ast-grep, semgrep, repo index | Affected sites + confidence | `ImpactReport` |
| Planner | Safest fix per site, routed by the change's `fixability`; PR grouping; whether a feature is worth suggesting | Manifest transforms + codemods, repo memory + configured conventions | Codemod / LLM edit / report only | `MigrationPlan` |
| Fixer | Edit code + tests in the repo's style | Sandboxed git worktree, file edit tools | The patch | Diff |
| Verifier/Critic | Is the fix *correct*, not just green? | Test runner, type checker, linter, **schema validation of outgoing requests against the new OpenAPI spec**, **webhook fixture payloads generated from the spec**, optional vendor sandbox replay, critic LLM | Pass / reject with reasons | `VerificationReport` |
| Liaison | Overall confidence; what a reviewer needs | GitHub API | PR / draft PR / issue / digest entry / skip; replies to review comments | PR with evidence |

The Verifier is independent: it sees the Fixer's output, never its reasoning.

### Action routing
The Liaison's action is the **most conservative** of four signals:
1. the change's `fixability` (`auto` / `assisted` / `report_only`; `report_only` never produces a PR),
2. the manifest's trust tier (`provider` / `community` / `generated`; `generated` is capped at draft PR),
3. the Verifier's result,
4. the repo's `autonomy` setting.

Feature suggestions follow the adoption policy (§8): digest by default, piggyback notes on migration PRs, standalone PRs only if opted in. A feature whose manifest sets `adoption.replaces` is routed as a migration.

### State and memory
- **Shared state:** Pydantic models passed through the pipeline (`ChangeEvent` → `ImpactReport` → `MigrationPlan` → `VerificationReport`), wrapped in a single `RunState`.
- **Repo memory:** conventions, handled changes, accepted/rejected PRs and reasons, so agents learn what each team accepts. Persistence design in §9.
- **Change registry:** versioned manifests per provider, with trust tiers. This is the long-term moat.

## 5. Framework and orchestration (decided)
**Decision: PydanticAI for agents + a small plain-Python orchestrator behind an interface.**

Why:
- **Runs are short-lived.** A CLI or GitHub Action run takes minutes and exits, so LangGraph's main strength (durable resume/checkpointing) adds little.
- **Human-in-the-loop happens through GitHub, not in-process.** A reviewer comment triggers a new run (GitHub event), which rebuilds `RunState` from the PR/branch. GitHub is the checkpoint store.
- **Typed handoffs are the core need.** PydanticAI's structured outputs match the `ChangeEvent → … → VerificationReport` chain.
- **Light dependency footprint** for users installing in CI.
- **Readable for contributors.** An explicit state machine is easy to debug and review.

Escape hatch: the orchestrator implements an `Orchestrator` protocol. A future hosted service with long-running jobs can swap in Temporal (PydanticAI integrates with it) or LangGraph without touching agents or tools.

Rejected for now: **LangGraph** (heavier, durability not needed for ephemeral runs); **pydantic-graph** (optional later if we want auto-generated diagrams; the pipeline is mostly linear with one loop).

## 6. Model-agnostic layer
- **PydanticAI's built-in multi-provider support** is the model layer (hosted APIs and local models such as Ollama/vLLM). LiteLLM only if a needed provider is missing.
- **Structured outputs everywhere.** Every agent returns a Pydantic schema, validated with a retry on parse failure.
- **Per-role model config.** Cheap/fast models for Watcher classification; stronger models for Analyst, Fixer and Critic. Resolved in one place (`agents/base.py`) from config.
- **Capability floor + eval harness.** A benchmark of real migrations (before/after repos plus expected diffs). A model is "supported" for a role only if it passes.
- **No provider-only features** (server-side tools, proprietary agent SDKs) in the core path.

## 7. Package layout

```
apimend/
├── pyproject.toml
├── src/apimend/
│   ├── cli.py                  # `apimend scan | fix | run | registry draft | registry check`
│   ├── config.py               # loads + validates .apimend.yml
│   ├── errors.py               # exception hierarchy (ApimendError and subclasses)
│   ├── log.py                  # structlog setup; redacts headers, bodies, tokens
│   ├── report.py               # apimend-report.md for local `fix` runs
│   ├── models/                 # shared typed state — depends on nothing else
│   │   ├── change.py           # ChangeEvent
│   │   ├── impact.py           # ImpactReport, CallSite
│   │   ├── plan.py             # MigrationPlan, FixStrategy
│   │   ├── fix.py              # Patch, SiteOutcome (what the Fixer changed; no reasoning)
│   │   ├── verification.py     # VerificationReport
│   │   ├── delivery.py         # Autonomy, Action, Decision, Delivery (policy + Liaison output)
│   │   ├── memory.py           # RepoMemory, PROutcome, PRMeta
│   │   └── run.py              # RunState
│   ├── agents/                 # one PydanticAI Agent per role
│   │   ├── base.py             # agent factory: per-role model, retries, budget
│   │   ├── watcher.py  analyst.py  planner.py
│   │   ├── fixer.py    verifier.py liaison.py   # verifier.py also holds the Critic
│   │   ├── repo_tools.py       # read-only tools shared by the LLM agents
│   │   └── prompts/            # system prompts as .md files
│   ├── tools/                  # deterministic tools — never call an LLM
│   │   ├── openapi_diff.py     # oasdiff wrapper (pinned 1.41.0), check id → manifest fields
│   │   ├── sources.py          # provider versions → pinned spec permalinks; fetch + cache specs and changelogs
│   │   ├── code_search.py      # tree-sitter, ast-grep, semgrep
│   │   ├── repo_files.py       # read-only repo access for agents (list, read, search)
│   │   ├── http_resolver.py    # resolve URLs, wrappers, env base URLs
│   │   ├── openapi_spec.py     # index of a spec's servers and operations; request fields
│   │   ├── webhook_resolver.py # find handlers via event-type dispatch (table, decorator, branch)
│   │   ├── sandbox.py          # git worktree + subprocess isolation
│   │   ├── transforms.py       # deterministic manifest transforms (libcst)
│   │   ├── operation_transforms.py # replace_operation / bump_version codemods
│   │   ├── payload_transforms.py # payload_shape_change codemod for webhook handlers
│   │   ├── value_transforms.py # change_default / change_enum / remove_field / move_field codemods
│   │   ├── workspace.py        # the LLM Fixer's only write path (exact, unique replacements)
│   │   ├── checks.py           # pytest, type checker, ruff
│   │   ├── contract_check.py   # validate requests / webhook fixtures against OpenAPI
│   │   ├── _contract_recorder.py # stdlib-only pytest plugin injected into the repo's tests
│   │   ├── webhook_fixtures.py # build a `to_version` webhook payload from the spec (validated)
│   │   ├── webhook_check.py    # run rewritten handlers on the fixture, judge the recorded reads
│   │   ├── _webhook_harness.py # stdlib-only runner in the repo's interpreter (Python 3.9 syntax)
│   │   ├── secret_guard.py     # blocks diffs that touch secret values (principle 6)
│   │   └── github.py           # PRs, issues, digest issue, comments
│   ├── orchestrator/
│   │   ├── interface.py        # Orchestrator + stage protocols (swap points)
│   │   ├── pipeline.py         # explicit state machine
│   │   ├── github_run.py       # GitHub mode: dedup → pipeline → push + PR / issue
│   │   ├── drafting.py         # registry draft: specs → oasdiff → skeleton → LLM Watcher → checks
│   │   ├── stages.py           # which implementation runs each stage (static or LLM)
│   │   ├── repair.py           # Verifier report → RepairFeedback for the Fixer
│   │   └── policy.py           # action routing (§4), autonomy, adoption, budgets
│   ├── registry/
│   │   ├── schema.py           # migration-manifest spec (Pydantic → JSON Schema)
│   │   ├── kinds.yaml          # registry-defined change kinds beyond oasdiff
│   │   ├── oasdiff-checks.yaml # oasdiff's check ids, pinned at the version apimend uses
│   │   ├── kinds.py            # loads both; collision check
│   │   ├── loader.py           # local + remote registry
│   │   ├── validation.py       # manifest spec §9 checks (kinds, fixability, adoption, targets, fields)
│   │   ├── ci.py               # registry CI: every manifest against its pinned or local specs
│   │   └── providers/          # stripe/, github/, openai/ manifests
│   └── memory/
│       ├── store.py            # MemoryStore protocol
│       ├── branch_store.py     # orphan-branch backend (CI)
│       ├── local_store.py      # .apimend/ backend (CLI)
│       └── rebuild.py          # reconstruct memory from PR/issue metadata
├── action/                     # GitHub Action (composite action.yml + entrypoint.sh)
├── evals/                      # cases/ + fix_cases/*.yaml, repos/, scoring.py, run.py (python -m evals.run)
├── examples/sample-repo/       # demo consumer repo pinned to old API shapes
├── examples/sample-repo-wrapped/ # S4 demo: wrapper client, URL helpers, env base URL, SDK
└── tests/
```

### Dependency rules
1. `models/` imports nothing from the package. Everything else imports `models/`.
2. `tools/` never calls an LLM. Tools are deterministic and unit-testable without API keys.
3. `agents/` reach the filesystem, network and GitHub **only through `tools/`**.
4. Only `orchestrator/` sequences agents. Agents never call each other.
5. Model selection lives only in `agents/base.py`.
6. Every Fixer diff passes `tools/secret_guard.py` before it reaches the Verifier.

Rule 2 enforces principle 1 in code. Rule 4 keeps the Verifier independent of the Fixer. Rule 6 enforces principle 6.

## 8. Configuration (`.apimend.yml`)
```yaml
version: 1
providers: [stripe, github, openai]
autonomy: draft_pr        # report | issue | draft_pr | pr
adoption: digest          # off | digest | pr   (piggyback notes on migration PRs are on unless `off`)
schedule: daily
models:
  default: <provider:model>
  fixer: <provider:model>
budget:
  max_llm_cost_per_run: 2.00
  max_repair_rounds: 3
conventions:              # optional, human-written; always beats learned memory
  http_client: app.clients.http.session   # use this wrapper, never raw requests
  test_style: pytest
  notes:
    - "Money amounts are Decimal, never float."
```

| Key | Effect |
|---|---|
| `autonomy` | Upper bound on what any change can produce (see action routing, §4) |
| `adoption` | `off`: no feature suggestions. `digest` (default): one "API opportunities" issue per repo, updated in place, plus piggyback notes. `pr`: features may also get standalone PRs, from a second pipeline pass (§9) |
| `conventions` | Explicit team rules fed to the Planner and Fixer. Override anything learned (§9) |

## 9. Repo memory persistence (decided)

Problem: every GitHub Action run starts on a fresh machine, but agents must remember what they already handled and what the team accepts.

**Decision: three layers, each with one job.**

| Layer | Where | Written by | Holds | Why |
|---|---|---|---|---|
| 1. Declared | `conventions:` in `.apimend.yml` | Humans | Team rules | Reviewable in normal PRs; always wins over learned memory |
| 2. Learned (primary store) | Orphan branch `apimend/state` → `memory.json` | The Action, one commit per run | Handled change ids, PR outcomes + rejection reasons, learned conventions, digest issue number | Durable, versioned, no noise on the main branch, no extra infra |
| 3. Recovery | Hidden `<!-- apimend:meta {...} -->` block in every PR/issue body | The Liaison | Change ids, manifest release, run id, action taken | If the branch is deleted or corrupt, `memory/rebuild.py` reconstructs layer 2 from PR/issue history via the GitHub API |

**Rejected:**
- *File committed to the main branch:* every memory update becomes a commit or PR; merge conflicts; noisy history.
- *Actions cache / artifacts:* both expire, so they can't be the source of truth.
- *PR labels alone:* too little structure; kept only as the recovery layer (as metadata, not labels).

**Rules**
- **Metadata only.** Memory never stores code snippets, payloads or secrets. Rejection reasons are short summaries of reviewer comments.
- **Concurrency.** The workflow uses a `concurrency` group so one run writes state at a time; writes are compare-and-swap (push fails if the branch moved → re-read, merge, retry).
- **Dedup.** A change id already in memory with an open or merged PR is skipped. A closed-unmerged PR records the reason; the same change is not re-proposed unless the manifest changes or a human asks.
- **Operations.** The job needs `contents: write` for `apimend/state` (a 403 on save fails the run after its PRs were opened); with a PAT, state commits trigger `on: push` workflows, so those need `branches-ignore: [apimend/state]`; a ruleset on `apimend/state` makes every save fail as "not saved after 3 conflicts". README, "GitHub Action".
- **CLI mode.** Local runs use `.apimend/state.json` (git-ignored) through the same `MemoryStore` protocol.
- **Schema-versioned.** `memory.json` has a `version` field; older versions are migrated on read.
- **Branch store.** `apimend/state` is an orphan-rooted chain written through the Git Data API (blob, tree, commit, then `PATCH` of the ref with `force: false`), one commit per run. A ref update that is not a fast-forward fails, which is the compare-and-swap; the run then re-reads, re-applies only its own changes and retries.
- **Outcome learning.** When an apimend PR closes or merges, the Liaison's OutcomeLearner reads its human review comments (from authors with write access) once and records a short reason and up to 5 team rules on the PR's metadata block and in memory. Learned rules reach the Planner, Fixer and Liaison (PR bodies list them with their source PR). `conventions:` always wins; `conventions.learn: false` stops both learning (outcomes are recorded with `learned: false`) and use. If the learning budget runs out, this and the remaining PRs of the run are recorded with `learned: false`; if the model fails on one PR, only that PR is, and later PRs are still attempted.
- **Adoption.** `category: feature` changes with call sites in the repo go to one "API opportunities (apimend)" issue per repo, regenerated each run and updated in place (`PATCH`, body only). Its state is a hidden `<!-- apimend:digest {...} -->` block, and its number is in `RepoMemory.digest`. Entries are keyed by change id, persist across releases (at most 50) and carry the manifest's summary, benefit, `suggest_when` and call sites. A migration PR that touches a feature's call site gets a "Related API opportunities" note. Under `adoption: pr` a second pipeline pass opens a standalone feature PR on `apimend/<release>-features`. That pass waits while a migration PR of the same manifest is open: the feature stays in the digest, with "feature PR waits until <PR URL> is merged or closed" as its reason and as a run note. Closing the digest issue turns the digest off. Under `autonomy: report` nothing is written.

## 10. Delivery
1. **CLI** (`apimend scan`, `apimend fix`). Runs locally, easy to debug.
2. **GitHub Action.** Scheduled runs plus PR-comment triggers, no hosting needed. The best fit for OSS adoption.
3. Later: a GitHub App and a hosted registry API.

### Responding to review comments (S8)
`apimend respond` runs from `issue_comment` and `pull_request_review` events (`examples/workflows/apimend-respond.yml`). It pushes at most one verified revision to an open apimend PR and replies.

1. **Filter.** Act only on a new comment from an `OWNER`, `MEMBER` or `COLLABORATOR` who is not a Bot, whose body has no reply marker. These event filters run before the manifest and specs are loaded. The association is only a pre-filter (a member or collaborator can be read-only): the commenter must also have write access, read from `GET /repos/{repo}/collaborators/{login}/permission` (`permission` is `admin` or `write`; maintain reports as write). The check fails closed: an error or malformed answer is no access, so a token that can't read repository metadata makes `respond` ignore every comment. The PR must be open, carry the `apimend` label, have a valid meta block, come from the same repo, and have a head ref equal to `meta.branch` (or `apimend/<meta.release>` when absent). Anything else is ignored. A release mismatch gets a reply.
2. **Collect.** The unanswered comments are the trusted human comments whose id is in no apimend reply's `answered` list; comments by anyone without write access are dropped and never answered. A reply is apimend's only if it has the marker and was written by the PR's author. `/apimend fix <instruction>` at the start of a comment's first line is a request as is, in any kind of comment. Conversation (issue) comments act only with `/apimend fix`; review bodies and inline review comments without it go to the `CommentClassifier`, which decides whether they ask for a code change (at most 20 classifier calls per run, newest first). At most 10 requests (the newest) go into one revision, each cut to 1,000 characters. Known limitation: the classifier treats requests to delete, skip or disable tests or checks as `other`; those are done by hand.
3. **Revise.** The Fixer edits the PR head by instruction. It may touch files in the PR's diff and test files, never `conftest.py`. The Verifier and Critic check the result, with plans from the static Analyst and Planner. The secret guard runs on the revision and on the whole PR diff. Before the commit, every changed file must be in that scope, or the revision fails a `scope` check. If a repair round reverts every edit, the reply shows the last failed checks.
4. **Push and reply.** Push with `--force-with-lease` and fast-forward only. Replies are fixed templates, never model text, and end with the marker. If the reply fails after a push, it is retried once. A revision never changes the PR's title, body, meta block or draft state, and never writes memory.

## 11. MVP scope
- **Language:** Python.
- **Call styles:** `requests`, `httpx`, and the official SDKs.
- **Providers:** Stripe, GitHub, OpenAI (all publish OpenAPI specs).
- **Demo scenario:** a sample repo pinned to an old API shape → engine detects the change → opens a draft PR with code + test updates and a verification report.

## 12. Risks and mitigations
| Risk | Mitigation |
|---|---|
| Consumer tests mock the API, so wrong fixes pass | Contract validation against the new OpenAPI spec; webhook fixtures from spec; sandbox replay; independent Critic |
| No reliable change feed; behavioral changes missing from diffs | OpenAPI diff + changelog LLM extraction + community manifests; every claim carries source evidence; `report_only` for unfixable behavior |
| Missed or false-positive call sites | AST + semgrep first, LLM for wrappers; confidence-gated output |
| PR noise erodes trust | Conservative defaults (draft PRs), grouping, adoption digest, memory-based dedup, no re-proposing rejected changes |
| Agent mishandles credentials | Principle 6 + `secret_guard` on every diff; auth scope/key changes are `report_only` |
| Platform absorption | Stay on HTTP/contract layer + open registry, which platforms don't own |
| Weak models degrade quality | Per-role capability floor enforced by the eval harness |

## 13. Decisions log (all questions closed)
| Question | Decision | Where |
|---|---|---|
| Orchestration framework | PydanticAI agents + plain-Python orchestrator | §5 |
| Manifest format | Standalone schema referencing OpenAPI | Manifest spec §1 |
| Registry bootstrap | Watcher drafts `generated` manifests; reviewers promote to `community` | Manifest spec §7 |
| Repo memory persistence | Config + orphan state branch + PR metadata recovery | §9 |
| Name | **apimend** (PyPI name free as of 2026-12-02; CLI `apimend`, config `.apimend.yml`) | — |
| Registry-defined kinds | v1 list + governance | Manifest spec §10 |
| Auth changes | `change_auth_header` transform + secret-safety policy | Manifest spec §11 |
| pydantic-ai distribution | `pydantic-ai-slim`; provider extras added per need, so installs don't pull every provider SDK | §5, §6 |
| Spec source for `scan` before S6 | `--spec <file>`: the OpenAPI spec of the manifest's `from_version`; `scan` refuses a spec that lacks a manifest target or has no absolute, variable-free server URL (it would otherwise report a false all-clear). Since S6, optional when the manifest pins its specs (`release.from_spec` / `to_spec`): they are fetched, cached and sha256-checked | §7, plan S1 |
| Stage interfaces | `Watcher` / `Analyst` protocols in `orchestrator/interface.py`; deterministic `StaticWatcher` / `StaticAnalyst` in `agents/` (S1); LLM agents implement the same protocols from S4. Agents satisfy them structurally and never import `orchestrator/` | §4, §7 |
| `ChangeEvent` contents | Flattened manifest change (target, lifecycle, fixability, provenance, evidence); transforms are added when the Planner needs them (S2) | §4 |
| Static scan file safety | `code_search` never follows symlinks, skips virtualenvs (any dir with `pyvenv.cfg`), hidden and build dirs, and files over 2 MiB: scanned repos may be untrusted PR contents | §7 |
| Contract recording | A stdlib-only pytest plugin (`tools/_contract_recorder.py`) is injected into the repo's own interpreter via `PYTHONPATH` + `-p`. It records each request at `requests.Session.send` / `httpx.Client.send` / `httpx.AsyncClient.send` (above `responses`/`respx` mocks) into a private JSONL file. Credentials are redacted to their scheme (`token <redacted>`) before they are written. Validation runs in apimend's process with `openapi-core`, so nothing is installed in the repo's environment | §4, §12 |
| Contract coverage | Every rewritten call site must be reached: the recorder notes the repo frames each request came from, and an `applied` site whose call no recorded request was sent from fails the contract check. Frames outside the worktree never count, so code imported from another checkout (an editable install) can't stand in for the fix. A changed operation no request reaches, and unrecordable requests, also fail it | §4 |
| Contract check vs. lenient specs | The spec alone is not enough: without `additionalProperties: false`, or while the old field is still listed as deprecated, a request that still sends it validates. So any recorded request to the operation that still sends a `rename_field`'s `from` field is a violation too | §4 |
| External `$ref`s | Specs whose `$ref`s, `$dynamicRef`s or `$recursiveRef`s are not in-document (`#...`), or that set a schema `$id`, are refused before validation: resolving them would read files or fetch URLs named by a possibly untrusted spec (`$id` moves the base URI, so even `"#"` beneath it resolves to the named document). `discriminator.mapping` values count as references too (the validator resolves the matched one as a `$ref`). That denylist only gives a clear error up front: the guarantee is that the validator's resolver is built with handlers that refuse every URI scheme (jsonschema_path falls back to `urlopen` for schemes it has no handler for), so a reference keyword the denylist misses still cannot load anything. Inlining comes with S6 if a provider needs it | §7 |
| Consumer interpreter | `--python`, else `<repo>/.venv`. The worktree (and its `src/`) go first on `PYTHONPATH`, so they shadow an editable install of the original checkout | §7 |
| Sandbox environment | Subprocesses get an allowlisted environment (`PATH`, `HOME`, locale, temp dirs) plus explicit additions: apimend's own credentials never reach the repo's tests. `--pass-env NAME` passes a variable the user names (by name; an unset name is an error). Timeouts kill the whole process group. Not yet: a baseline run at `HEAD`, generated or gitignored files, submodules. Those fail closed as "Not verified" | §3, §7 |
| Spec source for `fix` before S6 | `--spec` (from_version) and `--to-spec` (to_version) files, like `scan`; since S6 optional with pins | plan S2 |
| Local fix delivery | The fix runs in a detached worktree of `HEAD` in a temp dir, so the user's working tree is never touched. Branch `apimend/<release-id>` is committed only when verification passes, and holds only the files the Fixer changed, staged as literal paths. The staged diff must equal the verified diff, or nothing is committed: the repo's tests ran in the same worktree and could have changed the files after verification and the secret guard. The commit is made on the worktree's detached `HEAD` and the branch created afterwards with `update-ref` (refusing an existing ref), so a failed commit leaves no branch. The repo's commit hooks and signing are skipped: hooks could change verified files, and signing agents aren't passed into the sandbox. The branch name and the to-spec are checked before any test runs. The report is written to `apimend-report.md` | §10 |
| `secret_guard` rules | Diff-based: literal credentials on added lines; per-file env/secret names on removed vs added lines (non-literal access counts as its own name); secret config paths (old and new names, case-insensitive). Binary or malformed diffs fail closed (`uninspectable_change`). The per-line gaps (a renamed name on the middle line of a multi-line call, an alias, `settings.X`) are closed in S5 by the AST comparison below | §7 rule 6 |
| Lint and types in verification | ruff / mypy / pyright run only if the repo configures them, only on changed files, and are skipped when not installed in its environment | §4 |
| `ChangeEvent` transforms | `ChangeEvent` now carries the manifest's `transforms` (as `RenameFieldSpec`) and `guidance`. `rename_field` rewrites dict literals, `dict(...)` calls and once-bound local names passed as `json=` / `data=` / `params=`. A local name is followed only when all its uses are visible: passed to a helper, aliased, used in a method call or a nested scope, read by the old/new key, or in a lambda makes the site `unresolved` | §4, manifest spec §6 |
| Spec source for `run` before S6 | `--spec` / `--to-spec` files (Action inputs `spec` / `to-spec`), like `fix`; since S6 both flags and both inputs are optional with pins | plan S3 |
| GitHub mode entry point | `apimend run` (the design's `scan \| fix \| run`). `fix` without `--local` is an error that points to `run` | §10 |
| Routing caps in S3 | `auto` → `pr`, `assisted` → `issue` until the LLM Fixer (S5), `report_only` → `issue`; `generated` tier → `draft_pr`; Verifier: a change with no applied site, or an unverified patch → `issue`, applied but with unresolved sites → `draft_pr`; no call sites → `skip`. The action is the most conservative cap; `pr` is ready for review, never merged | §4, manifest spec §3, §7 |
| Delivery grouping | One release → at most one PR (changes routed `draft_pr`/`pr`; draft unless all are `pr`) and one issue (changes routed `issue`). `skip` and `report` appear only in the job summary. The branch is `apimend/<release-id>` | §4 |
| Liaison and GitHub | The Liaison returns `Delivery` models (title, body, change ids); only `orchestrator/github_run.py` calls `tools/github.py`, so agents never touch GitHub | §7 rule 3 |
| Dedup (S3, before repo memory in S8) | Read from GitHub: every item with the `apimend` label and a valid `apimend:meta` block, in any state, PR or issue. A change id found there is skipped (`already handled in <url>`): open or merged PRs, and per §9 closed-unmerged PRs and issues too. Read before any work, so a fully handled release creates no worktree | §9 |
| Metadata block | `<!-- apimend:meta {json} -->`, last block in the body wins; `<`, `>`, `&` are JSON-escaped so no value can close the comment; malformed blocks are ignored | §9 |
| PR and issue body safety | Bodies can be public. Manifest text, outcome details and messages are HTML-escaped (nothing can open a comment that hides the evidence); only http(s) evidence links are rendered; text in code spans cannot end the span. Contract-violation messages are masked deny-by-default: only validator vocabulary, JSON pointers and quoted snake_case field names survive, since validators quote request values | §3 principle 5 |
| Push | Create-only: `git push --force-with-lease=<ref>: …` fails if the remote branch exists, even as a fast-forward. The branch is first copied (no token) into a fresh staging bare repo, and the authenticated push runs from there with hooks off (`core.hooksPath=/dev/null`, `--no-verify`) and no global or system config: the repo's tests ran as the same user and could have planted a hook, credential helper or proxy in `.git` or `~/.gitconfig`. The token goes through `GIT_CONFIG_*` env (an empty `extraheader` first clears one the checkout persisted), never argv; git's stderr is scrubbed of the token and its base64 form. If the PR cannot be opened after the push, the branch is deleted again (leased on the pushed sha), so a rerun is not blocked; a rejected push says the branch already exists and what to do | §10 |
| Token in the Action | The example workflow checks out with `persist-credentials: false`. The Action writes the token to a private file in `RUNNER_TEMP`; `apimend run` reads and deletes it before any test runs, and an `always()` step removes it, so the process that starts the repo's tests never has it in its environment. `--pass-env` refuses `GITHUB_TOKEN`, `GH_TOKEN`, `ACTIONS_*`, `APIMEND_GITHUB_*`. Not yet: running the tests as another OS user or in a container (they share apimend's user, so e.g. its process memory is reachable where ptrace is allowed) | §3 principle 6 |
| GitHub API pagination | At most 20 pages; a `Link: next` outside the API host is refused, so the token is never sent elsewhere | §7 |
| GitHub host | `APIMEND_GITHUB_API_URL` / `APIMEND_GITHUB_SERVER_URL`, else the runner's `GITHUB_API_URL` / `GITHUB_SERVER_URL` (Enterprise Server), else github.com: a GHES token never goes to github.com | §10 |
| Model resolution | `agents/base.py` only: `--model` override, else `models.<role>`, else `models.default`, else no LLM for that role. A model that can't be built (unknown provider, provider extra not installed, missing API key) is a `ConfigError` naming the fix. `scan` reads models and budget only from `--model` / `--config` / `--max-cost`, never from the scanned repo's own `.apimend.yml`: a repo (possibly untrusted PR contents) must not choose a model or a budget that spends the user's credits | §6, §8 |
| Budget (S4) | One `RunBudget` per run from `budget.max_llm_cost_per_run`; each agent run gets the remainder as pydantic-ai's `cost_limit` plus a request limit (30). Costs come from the library's price table; a model it can't price (e.g. local) is counted as unpriced, logged once, and bounded only by the request limit. Agent errors never carry prompts or response bodies | §6, §8 |
| Provider extras | `apimend[openai]`, `apimend[anthropic]`, `apimend[google]` (Gemini via AI Studio) and `apimend[groq]` install `pydantic-ai-slim`'s provider extras; the base install pulls no provider SDK. Google and Groq were added for their free tiers, so the evals can run on two providers at no cost | §6 |
| Unparseable model output | Every agent's model is wrapped in `agents/base.py` so that a provider's "output could not be parsed" error (Groq's 400 `output_parse_failed`, seen with gpt-oss when it writes prose instead of calling the output tool) becomes a plain-text answer. The agent then retries it as invalid output within the usual 2 output retries. pydantic-ai recovers Groq's `tool_use_failed` the same way but not this code. Any other 4xx/5xx still fails the run. No rate-limit retries: a 429 ends the run with the static sites kept and a note | §6 |
| SDK call sites | A change's `sdk_symbols.python` are matched deterministically through the module's imports (`import pkg [as p]`, `from pkg import A [as X]`, `from pkg.A import b`); these sites are certain (`confidence=1.0`, `found_by=static`, `url` empty). The S2 codemods only rewrite raw HTTP calls, so the static Fixer marks SDK sites `unresolved`; from S5 the LLM Fixer can edit them | §4, manifest spec §4.1 |
| LLM Analyst sites are verified | The LLM Analyst runs the static analysis first; static sites are authoritative (never removed or rescored). The model gets the change, the confirmed sites and leads (unresolved HTTP calls, lines mentioning the path prefix or API host, modules importing an HTTP library) inside a `<repo-data>` block it is told never to obey, and explores through read-only tools (`tools/repo_files.py`: only the files `code_search` scans). A claimed site is kept only if its confidence is ≥ 0.5, its file is one apimend scans, and a call starts on or spans the line (reported at the call's start, column from the source). Model text (`client`, `url`, `reasoning`) has control, format and separator characters replaced and is truncated before it is stored or printed. On a model error or an exhausted budget the static sites are kept and `ImpactReport.notes` says why | §3, §4 |
| LLM Analyst scope | S4: `scan` and `evals` only. S5: also `fix` and `run` when a model is configured, now that the Critic and the LLM routing caps exist (an LLM-found site is capped at a draft PR) | plan S4, S5 |
| Secret guard on ASTs (S5) | Closes the S2 gaps before the LLM Fixer: Python files are also compared on their ASTs, before vs after (`find_python_violations`), alias-aware, so a name changed on the middle line of a multi-line call, through `E = os.environ` or via `settings.X` / `config(...)` is caught. Besides environment reads it records credential-like names (secret words, or a part such as `KEY`, `SK`, `AUTH`, `TOKEN`) read from a settings-like store (`config("STRIPE_KEY")`, `settings.ACME_SK`), passed as an UPPER_SNAKE string to any call (`get_secret("ACME_KEY")`) or read as an UPPER_SNAKE name (`ACME_KEY`); URL settings stay editable. It compares which of these are read and in what order; bulk or dynamic store access counts as dynamic, and in a file with a dynamic read any AST change is a violation | §7 rule 6 |
| Stages from config (S5) | `orchestrator/stages.py` `build_stages` picks each stage's implementation. A role gets an LLM agent only when a model resolves for it (§6). No fixer model: the deterministic pipeline (assisted changes are escalated to an issue). A fixer without a critic model still runs, but its edits fail the `critic` check, so they become issues. `fix --local` takes models only from `--model` / `--config`, like `scan`; `run` reads the repo's own `.apimend.yml` (it is the owner's Action) | §6, §8 |
| Routing caps in S5 | `assisted` → at most `draft_pr` (was `issue`). Any change with an LLM-found site or an LLM-edited outcome → at most `draft_pr`. A patch with LLM edits (claimed or not: `Patch.llm_edits`) needs a passed `critic` check, else `issue` | §4, manifest spec §3 |
| Planner (S5) | Deterministic routing first: `report_only` → report; `auto` with only deterministic transforms → codemod; otherwise LLM edit when a fixer model exists, else escalate. The model is asked only about assisted LLM-edit plans: it can escalate named sites (they go to the issue) and write up to 8 edit steps. At most 20 sites per LLM edit; the rest are escalated. A model error edits every site | §4 |
| PR grouping (S5) | Still one PR per release (S3). The Planner "groups" by deciding per site: edit it (it goes in the PR) or escalate it (it goes in the issue) | §4 |
| Fixer edit scope (S5) | The LLM Fixer edits existing Python files only, through `tools/workspace.py`: an exact, unique replacement that must leave the file parseable, at most 60 edits and 20,000 new characters per run, never a secret-named file. Only the sites' files and test files (never `conftest.py`) may be edited. It can't create, delete or rename files. Claims are checked: an `applied` site whose file is unchanged, or whose call no longer exists, becomes `unresolved`. A repair round's report that leaves a site out keeps the earlier round's claim, checked again the same way | §3, §7 rule 3 |
| Critic (S5) | A separate agent reviews the diff, the change events and spec excerpts for the changed operations; its prompt builder takes only those three, so the Fixer's reasoning and notes can't reach it (a test proves it). It runs only after the static checks pass, fails closed on a diff over 40,000 characters, and a rejection without objections counts as one | §4 |
| Repair loop (S5) | Up to `budget.max_repair_rounds` (default 3). Only `failed` tests / contract / lint / types / critic start a repair; a secret-guard failure or an `error` result ends the loop at once. The worktree keeps the last edit; the Fixer gets the failed checks, contract violations, Critic objections, test output and its own diff. Rounds are shown in the report and the PR body | §4 |
| Codemod fallback (S5) | When the loop ends unverified (or the budget runs out) and codemod plans exist, the worktree is reset, only the codemods are re-applied and verified again. Auto changes still get their PR; the LLM changes go to the issue, with a note | §4 |
| Budget stop (S5) | `BudgetExceededError` from any LLM stage is caught by the orchestrator, recorded in `RunState.notes` and treated as an unverified LLM attempt: the Planner falls back to static routing, the Fixer to the codemod fallback | §6, §8 |
| `bump_version` (S5) | Implemented for `header` versioning as a repo-wide codemod on version-header literals. `path` versioning goes to the LLM. `"*"` operation targets stay unsupported until S9, so a version bump is declared per operation | manifest spec §6 |
| Fix evals (S5) | `evals/fix_cases/*.yaml` + `evals/repos/`, pinned to the 2026-11-01 shape; the repos' tests run on the sample repo's interpreter. A case passes as `verified` only when routed to a PR with every check and the Critic passed; any PR with an unpassed verification is a bad PR (must be 0). Target: ≥ 80% verified | plan S5 |
| Finding an LLM-edited call (S5) | The Fixer re-locates a claimed site through the edit: an unchanged line maps 1:1; a line inside a replaced block maps to the call to the same function that starts in the replacement (`tools/workspace.relocate_call`), else to the call on the block's first line. Found on the fix evals, where reflowing the `def` or wrapping the call in a loop dropped verified fixes | §4 |
| Agent failure messages (S5) | `AgentError` names the tool when a run ends because one tool kept failing (`tool edit_file failed 3 times in a row`); other invalid output stays `no valid structured output after retries`. Only a plain identifier is taken from the library's message | §6 |
| Eval model endpoints (S5) | Any OpenAI-compatible endpoint runs the evals without code: `openai-chat:<model>` plus `OPENAI_BASE_URL` / `OPENAI_API_KEY` in a separate env file. The S5 target was measured this way (NVIDIA's free endpoint), since Groq's free tier allows about 2.5 fix cases per model per day | §6, `evals/RESULTS.md` |
| Manifest versions (S6) | A manifest's `from_version` / `to_version` are the provider's API versions (what consumer code pins): Stripe's `info.version` (e.g. `2026-09-30.endive`), GitHub's API date, OpenAI's spec snapshot date (its `info.version` stays `2.3.0` across weeks, so the last commit touching `openapi.yaml` on or before that day). On the CLI a version is `<version>[@<git ref>]`; the ref resolves to a commit and the spec URL is that commit's raw permalink. Versions and refs are validated before any URL or path is built | Manifest spec §2, `tools/sources.py` |
| Spec pins (S6) | `release.from_spec` / `to_spec: {url, sha256}` in the manifest itself (no separate pins file). Registry CI and `scan`/`fix`/`run` fetch exactly those bytes and refuse a mismatch. Fetching is https-only to `api.github.com`, `raw.githubusercontent.com` and each provider's changelog hosts, every redirect re-checked, at most 5 redirects, spec ≤ 64 MiB, page ≤ 8 MiB, no credential sent. Cache at `$APIMEND_CACHE_DIR` → `$XDG_CACHE_HOME/apimend` → `~/.cache/apimend`, verified on read, atomic writes | §7 |
| oasdiff (S6) | Pinned to 1.41.0 (`OASDIFF_VERSION`); `oasdiff changelog --format json --allow-external-refs=false`, level ≥ 2 kept in Python (a superset of `breaking`). Its 792 check ids are committed in `registry/oasdiff-checks.yaml`; an integration test compares them with the installed binary. A different installed version is a draft note; ids missing from the pinned list are skipped with a note. `sandbox.run_command` takes `max_output_bytes` (oasdiff: 512 MiB) since a full Stripe changelog is tens of MB | §7 |
| Check id → manifest fields (S6) | `kind` = check id; severity from level; category `deprecation` for ids containing `deprecated`/`sunset`, else `breaking`; location from the id family (`request-property`/`request-body` → body, `request-parameter` → query/path/header by its `in`, `response-*` → response). The pointer is parsed from the backticked name in oasdiff's text and kept only when every segment is a plain name. Webhooks, cookie parameters, security changes and entries without an operation are skipped and counted in the notes | `tools/openapi_diff.py` |
| Noise control (S6) | Response-side checks are drafted only when the id contains `removed` or `became-optional` (Stripe 2026-08-26 → 2026-09-30: 19,999 of 22,869 entries are `response-property-enum-value-added`). Entries with the same (kind, operation, pointer) merge. A draft over 200 changes is refused with a hint to narrow it with `--only <path-prefix>` | `agents/watcher.py` |
| Drafting (S6) | A deterministic skeleton from oasdiff (targets, kinds, evidence = the to-spec permalink, `manual` transforms, `provenance: generated`); the LLM Watcher may only enrich it (summary, transforms, guidance, fixability, evidence) or add changelog-only changes with registry kinds. Every item is re-validated (evidence ⊆ fetched changelog URLs ∪ spec permalinks, `auto` only with deterministic transforms, §9 checks against both specs); a failing item is dropped with a note and the skeleton change stays. Batches of 20, at most 100 changes sent; provider text and spec excerpts sit in `<provider-data>` the model is told never to obey. Without a model the draft is the skeleton | §4 |
| Promotion (S6) | Filter when drafting (`--only`), trim before promoting: the reviewer deletes every change they did not check, then sets `provenance: community` and `reviewed_by`. Unpromoted drafts may be committed as `generated` (policy caps them at a draft PR) | Manifest spec §7 |
| Registry CI (S6) | `apimend registry check`: every §9 rule, as a library function, a command and a CI job. Unit tests check every packaged manifest offline (AcmePay against its fixture specs); the `registry` job installs oasdiff 1.41.0 (sha256-pinned tarball), caches fetched specs and checks pinned manifests over the network. A change's own target must exist in from_version; only `replace_operation` targets must exist in to_version (a removal is a valid change) | Manifest spec §9 |
| Removed operations in `fix`/`run` (S6) | A change whose own operation is gone from to_version (and not moved by `replace_operation`) runs as `report_only`: reported in the issue or summary, never edited, since no code edit migrates a removal. The run no longer refuses the whole manifest for it. A missing `replace_operation` destination still refuses it. If the repo's tests still call the removed operation, the contract check fails and the run ends as an issue with that evidence (found in the S6 final review; the owner left the call to Claude) | `orchestrator/pipeline.check_fix_inputs` |
| Feature drafts (S6) | Not in S6: drafts hold level ≥ 2 entries only. Feature targets exist only in the to-spec and adoption is S8 | plan S8 |
| Webhook as operation (S7) | A webhook is the operation `webhooks.<event>.post`: `WebhookRef(event)` sits beside `OperationRef` in the `operation` fields (`str()` is `webhook charge.succeeded`) and `WebhookLocation = Literal["payload", "header"]` beside `Location`, so there is no parallel pipeline; consumers narrow with `isinstance` | manifest spec §4.2 |
| Webhook handler sites (S7) | Function handlers (routing-table value, decorator registration) are reported at their `def` keyword (`async` for async defs); branch handlers (`if`/`elif` comparison, `match` case) at the comparison expression or the case pattern. Client labels `webhook:table`, `webhook:decorator`, `webhook:branch` | §7 |
| Webhook dispatch styles (S7) | A type read is `<v>["type"]`, `<v>.get("type")` or `<v>.type` (keys `type`, `event_type`), or a name bound once in the same function to one; compared with `==` (either side) to the event literal, or matched by `case "<event>":`. Tables: dict-literal entries `"<event>": <name>` whose name is a module-level `def` in the same file. Decorators: a call whose first positional argument is the event literal. Anything else (imported table values, lambdas, header-based dispatch such as GitHub's `X-GitHub-Event`) gives no site and, for tables, a note. Notes are not an all-clear: the pipeline copies every `ImpactReport` note into the run notes (`<change id>: <note>`), so the `fix` report and the PR/issue body show them; a webhook change with no sites but resolver notes is routed `issue` (capped by `autonomy`), not `skip`, and `fix` says "Not fixed: no call sites found, but N handler reference(s) could not be followed", prints the notes and exits 1. An HTTP change's notes (an LLM pass that stopped) don't change its routing | manifest spec §4.2 |
| `payload_shape_change` codemod (S7) | Renames one key in place (`from` and `to` share their parent; a move is `unresolved`). In the handler scope it rewrites string-literal subscripts, `.get("k", ...)`, `"k" in x` and attribute access whose payload path is `pointer + from`, following aliases bound once in the enclosing function. It changes nothing, and reports the site `unresolved`, when an ancestor of the renamed field escapes (passed to a call, returned, stored, iterated, spread, method-called other than `.get`), a key at that level is computed, or the payload variable is rebound. It also refuses a function handler that handles another event too (table key, stacked decorator, or a branch on another event literal in its body; same-file registrations only). A branch handler is rewritten in its `if`/`case` body only, but the whole function runs for its event, so the site is also `unresolved` ("… is also read outside the `<event>` branch", or an escape "… outside the `<event>` branch") when the rest of the enclosing function (or module) reads `pointer + from`, directly or through an alias, or lets an ancestor escape. Exempt is code that cannot run for the event: the later `elif`/`else` links and, for an unguarded case, the later `case`s of the branch's own dispatch, and any `if` body or `case` that dispatches on the same type read to another event literal | manifest spec §6 |
| `webhooks` check (S7) | Runs each rewritten handler once on the `to_version` fixture with every payload read recorded. `failed` when the handler raises, still reads `pointer + from`, never reads `pointer + to`, or enumerates the old field's direct parent (iterates, lists, copies via `dict()` / `{**}` / `.items()`: a stale read on a copy cannot be ruled out; `json.dumps` of the payload is exempt; a JSON round-trip copy is a known remaining gap). `error` when the handler is not a module-level function taking the payload as its first parameter (others defaulted; checked by the Verifier before the harness runs), the module cannot be imported, the harness times out (120 s total), no valid fixture can be built, or the site's plan has no `payload_shape_change` to check the run against. `skipped` when the `to_version` spec has no `webhooks.<event>` (the 3.0 fallback). When one handler fails and another errors the check is `failed` (the concrete finding wins; error lines stay in the details). Present only when a webhook plan was edited, so operation-only reports are unchanged | §4 |
| Webhook fixture (S7) | Built in apimend's process: a payload with every declared property (local `$ref`s, `allOf` merged, first of `oneOf`/`anyOf`, first non-null type, `const` > `enum[0]` > `example` > `default` > type default, depth <= 8, <= 2,000 schema nodes, cycles cut), overlaid with the media type's `example` or first `examples` value. The generated payload sets a top-level string `type`/`event_type` to the event name, so a branch handler's body runs on a spec-only fixture; the plain generated payload follows it as a fallback for a schema that refuses the name. The first of overlay, example, generated (named, then plain) that openapi-core's `validate_webhook_request` accepts wins; none is a `ToolError`. Only the body is validated: the validator sees a copy of the spec in which that webhook (its path item inlined) has no parameters and `security: []`, since a signature header or root-level security is the receiver's to check, not part of the payload | §7 |
| OpenAPI 3.0 fallback (S7) | "Has a `webhooks` object" decides, not the version string; `SpecIndex.webhooks` lists only events that have an HTTP operation, an operation-less entry counts as absent, and `None` means no `webhooks` object. Without one, a webhook target needs `evidence` and `fixability <= assisted` (registry CI), and at run time an `auto` webhook change is capped to `assisted` (escalated without a fixer model) | manifest spec §4.2, §9 |
| No LLM for webhooks (S7) | `route()` sends an `auto` webhook change with only `payload_shape_change` transforms to `codemod` with `llm_glue=False`, every other non-report webhook change to `escalate`; `LLMAnalyst` returns the static report for webhook events, since the LLM Fixer's claim check relocates calls and a handler site is a `def` or a comparison. Webhook check details are not fed into `RepairFeedback`: a run whose only failed check is `webhooks` gets no repair round, and in a mixed run with LLM edits whose only failure is `webhooks` the codemod fallback (`_codemod_only`) resets the worktree, re-applies only the codemods and marks every LLM site `unresolved` ("LLM fix not verified"); the codemods are then verified again, so the webhook failure is still reported. LLM edits of webhook handlers are listed under "Later" in the plan | §4, plan S7 |
| Consumer tests and payload shape (S7) | Consumer tests are not rewritten. Test literals in the old payload shape fail after the codemod, so that change goes to an issue: the same trade-off as `rename_field` (S2). The sample repo's tests cover the endpoint, not the payload shape; the fixture check covers the shape | plan S7 |
| `autonomy: report` writes nothing (S8) | It loads (or rebuilds in memory) and dedups, but never PATCHes bodies or saves `apimend/state`; "only report" means its token may be read-only | §9 |
| Learned rules ride on `RunState` (S8) | `RunState.learned_rules`, not stage constructors: the Planner, Fixer and Liaison read them from the state they already get | §9 |
| Text scrub drops, never rewrites (S8) | A reason or rule that fails any check is dropped whole (counted in a run note); nothing is partially redacted | §9 |
| Empty human thread (S8) | Not sent to a model: the outcome is `learned: true`, `reason: None`, `rules: []` | §9 |
| Failed body PATCH (S8) | That item's outcome is skipped for this run (note), so memory never holds an outcome the recovery layer lacks | §9 |
| Memory store via Git Data API CAS (S8) | Blob, tree, commit, `PATCH` ref with `force: false` (no checkout or `git push`); a non-fast-forward fails, which is the compare-and-swap; the run re-reads and retries | §9 |
| `PRMeta` v2 (S8) | Adds `change_digests`, `outcome` and `branch` (PRs only; issues have no branch); v1 blocks still parse, and recording an outcome on a v1 block rewrites it as v2. The digest issue has its own block type so dedup never reads it as handling a change (PR 3) | §9 |
| Outcome learning and scrub (S8) | One model read per closed or merged PR; the reason is set only for closed PRs; output is length-limited, single-line, with no backticks, angle brackets, URLs, code or credential-like text; a separate scrubber runs before model validation | §9 |
| Dedup digest rule (S8) | A change id is skipped when memory has an open item, a merged PR, or a closed item whose recorded manifest digest equals the current one; a closed item with a different digest is re-proposed with a note; a closed v1 item (no digest) is read as unchanged. The digest is the first 16 hex chars of sha256 over `Change.model_dump(mode="json", by_alias=True, exclude_defaults=True)` (sorted keys, no whitespace): aliases keep the manifest's key names, and leaving defaulted fields out means a later optional field with a default does not change every digest (which would re-propose every closed change) | §9 |
| Learned-rule ordering and `conventions.learn` (S8) | Learned rules come from items' outcomes, newest PR first, deduplicated case-insensitively, at most 20; prompts give declared rules first ("these always win") and learned rules after; `conventions.learn: false` stops learning and use | §9 |
| Branch naming (S8) | First proposal `apimend/<release>`; a re-proposal `apimend/<release>-r<N>` (N = 2, 3, ..., first free locally and on GitHub); a feature PR `apimend/<release>-features` (PR 3); old branches are never deleted | §9 |
| Only trusted commenters are learned from (S8) | Superseded by writers-only outcome learning (S8 PR 3): only comments from authors with write access (`has_write_access`, after the OWNER, MEMBER or COLLABORATOR pre-filter) reach the learner, so an outsider cannot poison learned rules | §9 |
| Memory text scrubber details (S8) | Drops a whole reason or rule that mentions "bearer", contains `//` or `](` (protocol-relative or Markdown links), mixes Latin with Cyrillic or Greek letters in one word, or has a credential word (token, password, passwd, pwd, passphrase, secret, credential, api/access/private key, client secret; plurals and compounds such as `client_secret` or `STRIPE_SECRET` included) followed by a value-like word. Residual accepted: a short lowercase letter-only value after a credential word | §9 |
| Where learned rules and notes are shown (S8) | Learned rules in PR bodies have `@` mentions, `#N` and `GH-N` references neutralised with U+2060; memory notes and decision reasons (which can carry a recorded outcome reason) in the job summary are Markdown-neutralised the same way | §10 |
| Memory save conflict (S8) | A run re-applies only the items it changed (opened, outcome recorded, outcome stripped) on top of the newer state | §9 |
| Learning budget exhausted (S8) | When the budget runs out, this and the remaining PRs of the run get `learned: false` (spec 5.4); when the model fails (`AgentError`), only that PR does and later PRs are still attempted. Later runs do not go back, keeping it one read per PR | §9 |
| Local `fix` and memory (S8) | Reads `.apimend/state.json` read-only for learned rules, refuses a symlink, never saves | §9 |
| Records GitHub no longer lists (S8) | Kept in memory: memory is a cache, so a truncated listing never erases it, and an item GitHub does list always replaces its record. Accepted | §9 |
| Outcomes read back from meta blocks (S8) | Re-scrubbed with the memory scrubber on every sync (anyone who can edit a body can write a block), and only PRs supply learned rules; an issue's outcome never does | §9 |
| Respond: head-ref check (S8) | The PR's head ref must equal `meta.branch`, or `apimend/<meta.release>` when absent, so re-proposals on `-rN` branches can be revised | §10 |
| Respond: whose reply counts (S8) | A reply is apimend's only with the marker and when its author is the PR's author. A marker in anyone else's comment is ignored, so nobody can hide requests. Known gap: another workflow in the repo running as the same identity that echoes user text into a comment could spoof a marker and mark requests answered (denial of service only; it cannot trigger work) | §10 |
| Respond: unanswered comments (S8) | Trusted human comments whose id is in no apimend reply's `answered` list. No time cut-off: a comment posted while a run worked is answered next time. Ids are not namespaced by comment kind (a collision is vanishingly rare) | §10 |
| Respond: merge base (S8) | Taken from the PR head and base fetched from GitHub, not from the checkout (on review events the checkout is a merge ref). The checkout must be non-shallow (`fetch-depth: 0`) | §10 |
| Respond: revision plans (S8) | The static Analyst and Planner run on the PR head and are used only for verification. The plan may be empty on an already-migrated head | §10 |
| Respond: Critic scope (S8) | An LLM-edited patch with no LLM site outcomes is reviewed by the Critic against every change of the run | §10 |
| Respond: exit codes (S8) | 0 when ignored, nothing to do or replied; 1 only on an error before a reply could be posted. Known errors after the filters pass (GitHub, sandbox, agent, budget, branch moved) get a masked failure reply, "Nothing was pushed" | §10 |
| Respond: trigger filters (S8) | Event: trusted association, not a Bot, no marker, `issue_comment` created on a PR or `pull_request_review` submitted. Commenter: write access by the permission check below. PR: open, `apimend` label, valid meta, same repo, head ref as above. A release mismatch replies. The workflow's job `if:` also requires the `apimend` label, only to save runner minutes | §10 |
| Respond: write-permission check (S8) | `author_association` is a pre-filter only (`MEMBER` and `COLLABORATOR` can be read-only). The triggering commenter, and the author of every unanswered comment, must have `permission` `admin` or `write` from `GET /collaborators/{login}/permission` (maintain maps to write, triage to read, custom roles to their base role; `role_name` is not read). One request per login per run. Fails closed: an empty login, `ghost`, any GitHub error or a malformed answer is no access, with a warning, so a token without metadata read makes `respond` ignore everything. A non-writer's comment is dropped from the batch and left out of `answered` | §10 |
| Respond: reply after a push (S8) | If posting the reply fails after the revision was pushed, the comments would stay unanswered and the next trigger would re-apply them. apimend logs the pushed sha, PR and answered ids, retries the reply once, and fails the run if that fails too | §10 |
| Respond: classifier cap (S8) | At most `MAX_CLASSIFIED = 20` classifier (model) calls per run, counted newest first. `/apimend fix` comments past the cap still count; they need no model call | §10 |
| Respond: event filters first (S8) | The CLI reads the event and applies the static event filters (`screen_event`) before it loads the manifest or fetches pinned specs, so an ignored comment costs no network and can't exit 1 | §10 |
| Respond: scope check before the commit (S8) | Tests that verification runs can write any tracked file, and a repair round's diff picks the change up. Before the commit every changed file must be in the PR's files or a test file (`is_test_file`, never `conftest.py`); otherwise the revision fails a `scope` check and nothing is pushed. A repair round that reverts every edit replies with the last failed checks, not "no change" | §10 |
| Respond: meta block size (S8) | `parse_meta` reads at most 60,000 characters of JSON (a PR's meta lists every change id it delivers), then `json.loads` with `RecursionError` caught. A smaller bound made PRs with ~140+ changes invisible to dedup | §10 |
| Respond: revision push lease (S8) | `--force-with-lease=refs/heads/<branch>:<fetched head sha>`, fast-forward only (checked locally before the push), never a force-push. A rejected lease replies "the branch moved; comment again". A protected-branch rejection is a plain error, not "moved" | §10 |
| Respond: `conftest.py` (S8) | Never editable by a revision, even when in the PR's diff: it controls the verifying test run | §10 |
| Respond: the instruction (S8) | Goes into the revision prompt outside `<repo-data>` as the task, since the commenter passed the trust filter. Rules, the PR diff and failures stay inside `<repo-data>`. A classifier `change_request` with an empty instruction counts as `other` | §10 |
| Respond: token isolation (S8) | Staging repos are created with `init --template=` under an isolated env. The token-free copy into staging runs with `GIT_CONFIG_NOSYSTEM=1` and a `GIT_CONFIG_GLOBAL` holding only `safe.directory=<checkout>`. A planted `init.templateDir` or a global `core.hooksPath` hook cannot write `http.proxy` or `sslVerify` into the config the token-bearing command reads. Also fixes the same leak in `push_branch` and `delete_branch` | §10 |
| Respond: untrusted meta and reply text (S8) | `parse_reply_meta` and `parse_meta` size-bound the text before `json.loads`, catch `RecursionError` and never raise. `answered` holds at most 100 ids and `run_id` at most 64 characters. The writer keeps to the same limits: a run answers only the newest 100 unanswered comments, and `render_reply_meta` refuses a bigger marker, so a marker always parses back whole and nothing is acted on without being recorded. Older comments wait for a later run | §10 |
| Respond: writes (S8) | Never writes memory (`apimend/state`) or the PR's title, body, meta or draft state. Replies are deterministic templates with no model text, so Critic objections are not shown | §10 |
| Comment classifier evals (S8) | `evals/classify_cases/`: 8 synthetic comments scored on accuracy (>= 0.85), instruction keyword recall (>= 0.8) and a payload leak count that must be 0 | `evals/README.md` |
| `digest` action and feature routing (S8) | New `Action` value `digest`, ordered `skip < report < digest < issue < draft_pr < pr`. A feature with `adoption.replaces` is routed as a migration; one with no call sites is skipped; `adoption: off` skips and maintains no digest (an existing digest issue is neither opened nor `PATCH`ed; memory keeps its digest state; closing the issue is up to the team); `digest` lists; `pr` makes a standalone PR from a second pass, and anything in that pass that would be an issue becomes `digest` (features never open issues) | §4, §8 |
| Digest issue lifecycle (S8) | One issue per repo, titled "API opportunities (apimend)", body regenerated each run and `PATCH`ed; state in a hidden `<!-- apimend:digest -->` block that rebuild restores. A closed digest issue is left closed and no new one is opened (the team turned it off); the run summary says so. The body is capped at 60,000 characters, dropping the oldest entries to fit | §9 |
| Digest issue identity (S8) | The issue numbered in `RepoMemory.digest` counts if listed, else the highest-numbered issue with a readable digest block, else the highest-numbered labelled issue titled exactly "API opportunities (apimend)"; others are ignored. A labelled issue with that title is a digest issue even when a person deleted its block, and an issue that merely quotes the marker under another title is never chosen unless memory names it. An issue whose block is unreadable or gone is still the digest issue and is never replaced: the run rebuilds state from memory and its own entries with a note, and the next `PATCH` replaces the block. A closed digest issue, or one memory knows that GitHub no longer lists, is never replaced by a new one | §9 |
| Feature call sites (S8) | Come from the run's own Analyst, run once per run over the feature changes, read-only on the migration worktree, before the migration pass. Every run re-analyses the features still listed (not yet handled): one Analyst pass, so a model call per feature under an LLM Analyst | §9 |
| Digest entries (S8) | Keyed by change id and persist across releases. An entry for a change in this run's manifest is refreshed (summary, benefit, `suggest_when`, sites) and removed when the run finds no call sites for it. Entries from other releases stay. `first_seen_run` never changes | §9 |
| Adopted in #N (S8) | Marks an entry whose change is in an open or merged apimend PR (a feature PR or a `replaces` migration); such entries stay in the digest. Piggyback notes don't count | §9 |
| Piggyback match (S8) | A feature call site (file, line) equal to an applied migration `SiteOutcome` (file, line); both are pre-edit coordinates | §9 |
| Feature pass budget (S8) | The feature pass reuses the migration stages and budget, so the run's LLM budget covers both passes | §9 |
| Local `fix` and features (S8) | `apimend fix` keeps fixing every change in the manifest: feature routing is a GitHub-mode policy, and `fix` is an explicit request on a local branch | §4 |
| Digest text and markup (S8) | Digest text is checked for length and single line only. Markup is neutralised at render time (backslashes, brackets, mentions, refs) in the digest body and in piggyback notes, since manifest text may come from a community registry | §9 |
| Feature pass and pending migrations (S8) | The feature pass keeps the full contract check from HEAD, so it doesn't run while an apimend migration PR carrying a change of the same manifest is open (opened this run, or open in memory): the candidates go to the digest with "feature PR waits until <URL> is merged or closed", and the run notes say so. No LLM budget is spent on a pass that would fail; the feature PR comes on the first run after the migration PR merges, built on the migrated code. A migration PR closed without merging, or a migration that went to an issue, doesn't hold the pass (a report-only issue may stay open for good). Cost: when both fixes could verify side by side, the feature PR comes one merge later. Owner decision, 2026-12-06 | §9 |
| Feature pass errors (S8) | An error in the feature pass becomes a note: the migration PR and memory are kept, and a feature PR that opened is always recorded | §9 |
| Writers-only outcome learning (S8) | Outcome learning reads only comments from authors with write access, using the same permission check as `respond`; it replaces the association-only filter (row above, marked superseded). A known non-writer's comment is dropped. When a commenter's permission can't be read (`GitHubClient.write_access` is None: a GitHub error such as a 403, or a malformed answer), the learner is not called and no outcome is recorded: outcomes are learned once, so the PR stays pending, with a run note, and a later run retries it | §9, docs/runbooks/live-checks.md |
| Live permission check (S8) | Verified live on 2026-12-06 (private demo repo, the example workflows' permissions block): the default `github-token` reads `GET /collaborators/{login}/permission`, 200 with `admin` for the owner and 200 with `none` for a non-collaborator (so `has_write_access` is False, not unknown). No follow-up needed. Details in `docs/runbooks/live-checks.md` | docs/runbooks/live-checks.md |
| Model keys in the Action | The `model-env` input (`NAME=value` lines) goes to a private file in `RUNNER_TEMP`, like the token. `apimend run` / `respond` read and delete it at start and set the values in their own process only: `/proc/<pid>/environ` shows a process's starting environment, so the repo's tests (the sandbox's allowlisted environment, same OS user) can't read them there, and a Linux CI test checks this. Refused names: the sandbox allowlist (they would reach the tests), `GITHUB_TOKEN`, `GH_TOKEN`, `ACTIONS_*`, `APIMEND_*`; an empty value is an error (a missing secret); `--pass-env` refuses the names loaded. Error messages quote only names from fixed lists (the allowlist, `GITHUB_TOKEN`, `GH_TOKEN`), else the line number, since a secret that spans lines yields name-shaped fragments. A key in the step's `env:` is still readable by the tests; the examples and README say so. The process-memory caveat of the row above still applies | §3 principle 6 |
| S9 payload codemods | `change_default`, `change_enum`, `remove_field` and `move_field` are deterministic and share one payload walker (`PayloadAnalysis` in `tools/transforms.py`, extracted from `rename_field`, which is unchanged). A site is rewritten only when its mapping is provable: an inline dict literal or `dict(...)`, or a once-bound local name passed as `json=` / `data=` / `params=`. A hook that returns or raises "unresolved" discards the whole site's edits (no partial edits). `change_default` pins the old value in the literal (also when a later subscript store sets the key) and adds `params={...}` only on query sites with no positional payload and no `*args` / `**kwargs`; a query site whose URL literal shows a `?` is unresolved whether or not the call has a `params=` mapping, because the URL may already send the key and a duplicate parameter's meaning is the server's choice (final review C1; the same conservative rule as `move_field`, not a parse of the URL's keys); `change_enum` rewrites string literals only and keeps the quote style; `remove_field` is unresolved next to `**spread` or when the key is stored or deleted elsewhere; `change_default`, `change_enum` and `remove_field` are unresolved at a body site that passes `files=` / `content=`, which requests and httpx send in place of `json=`; `remove_field` and `move_field` are unresolved when the value holds `:=`, `yield` or `await` (dropping or reordering it would unbind a name or change when the function suspends), and `move_field` also when any argument of the call holds `:=` (final review I2); any access through a nested pointer's top-level parent makes a value codemod's site unresolved. `move_field` needs inline mappings on both sides, creates the destination (`params=` / `json=`, or `data=` if present) and is unresolved with both `json=` and `data=`, with `files=` / `content=` on a body side, or with a `?` URL literal when either side is query; header and path locations are unresolved. The value expression moves verbatim | Manifest spec §6, `tools/value_transforms.py` |
| Conditional mapping rule (S9) | A payload written `A if c else B` is followed only by the value codemods (`change_default`, `change_enum`, `remove_field`, `move_field`): both branches are edited and the worst status wins (one unresolved branch leaves the site untouched). `rename_field` is unchanged | `tools/transforms.py` |
| Value literal rendering (S9) | New values from a manifest are written as Python literals by `python_literal`: JSON scalars render as `True` / `False` / `None`, `repr` for numbers and `json.dumps` for strings. `NaN`, infinities and lone surrogates raise `ToolError` (the site is unresolved) instead of producing invalid or lossy code. A pinned default keeps its wire meaning per payload keyword (final review I1): in `json=` the Python literal is right, because JSON serialization turns `True` / `None` into `true` / `null`; in `params=` and `data=` the client sends `str(value)`, so a bool is written as the string `"true"` / `"false"`, and a `None` pin is unresolved (requests drops the key and httpx sends it empty, so neither sends the default) | `tools/value_transforms.py` |
| LLM-only transforms (S9) | `change_type`, `add_optional_header` and `error_contract_change` have no codemod: the Planner routes them to the LLM Fixer. Their before/after unit tests are Verifier checks: an old-shape recording must fail and the fixed one pass. `validate_requests` covers `change_type` (the new schema type), `find_missing_header` covers `add_optional_header`, and `error_contract_change` relies on the repo's tests plus the Critic. The Verifier also checks the codemods: `find_stale_values` (`change_enum`), `find_stale_fields` with no replacement, worded "which this migration removes" (`remove_field`), a stale field at the source plus a missing one at the destination (`move_field`, body and query) and `find_missing_fields` (`change_default`). In the Watcher's drafting, the four codemod transforms count as deterministic for the `auto` clamp and every model-written string in them is sanitized | `agents/verifier.py`, `tools/contract_check.py` |
| URL query strings and nested parents (S9 follow-up) | Every payload codemod (`rename_field`, `change_default`, `change_enum`, `remove_field`, `move_field`) is unresolved at a query site whose URL shows a `?` (`PayloadAnalysis.url_shows_query`): in a string literal in the URL, or in what a name the URL uses is bound to (`=`, `: T =`, `+=`, `:=`, and for tuple unpacking, `for` and `with` the whole source expression), followed through further names, in every scope the call can see (its own, enclosing functions, the module, and `global` / `nonlocal` stores in other functions). A URL from a parameter, an import, an attribute (`self.url`) or a function call is not visible, the same limit as an interpolated f-string part; refusing those would leave most real calls (`requests.get(API_URL, params=...)`) to a human. Any `?` bound to any name in the URL counts, which over-refuses in rare code (safe direction). `rename_field` now follows the value codemods' nested-pointer rule: a read or store through the top-level parent (`body["card"][...] =`, `body["card"] = {...}`, `body["card"].update(...)`, `del body["card"]`) makes the site unresolved, a rename into a `dict(...)` call refuses a name Python rejects or rewrites (`class`, `None`, `__debug__`, a name NFKC normalisation changes; soft keywords such as `match` are valid), and like the value codemods `rename_field` is unresolved when a call without a payload keyword has `*args` / `**kwargs` or an extra positional argument that may carry the payload | `tools/transforms.py`, final review of S9 PR 1 |
| S9 PR split | S9 ships in three PRs. PR 1 (payload): the transforms above, their Verifier checks, Liaison notes and the `ledger-*` fix evals. PR 2 (auth): `change_auth_header`, `"*"` operation targets, the §11 policy, `report_only` admin instructions and the malicious-header `secret_guard` test. PR 3 (SDK): `rename_symbol` (added to manifest spec §6), `sdk-symbol-renamed` and `sdk-signature-changed`, and the demo | `IMPLEMENTATION_PLAN.md` S9 |

New questions go here as they arise.
