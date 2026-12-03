# CLAUDE.md

apimend is an open-source, model-agnostic agentic engine that turns API changes into verified pull requests ("Dependabot for APIs"). It watches API providers for breaking changes, deprecations and new features, finds affected code in a consumer repo, fixes it, verifies the fix against the new API contract, and opens a PR.

## Source of truth

- `docs/design-doc.md`: architecture, decisions, package layout, config.
- `docs/manifest-spec.md`: the migration-manifest format (registry entries).

Read the relevant section before changing architecture, schemas or agent behavior. If an implementation decision changes or adds to the design, update the doc in the same PR and add a row to its decisions log. If code and docs disagree, stop and ask.

## Commands

```bash
uv sync                          # install deps (Python 3.11+)
uv run pytest                    # unit tests (no network, no API keys)
uv run pytest -m integration     # needs oasdiff + network
uv run ruff check . && uv run ruff format .
uv run pyright                   # strict type checking
uv run apimend scan <repo>       # find affected call sites, no edits
uv run apimend fix <repo>        # full pipeline, local mode
uv run apimend registry draft <provider> --from <v> --to <v>  # draft a generated manifest
uv run apimend registry check    # registry CI (manifest spec §9)
uv run python -m evals.run       # migration benchmark (needs a model key)
```

External binaries: `oasdiff` 1.41.0 (OpenAPI diffing; pinned). `ast-grep` and `semgrep` come in through Python deps.

## Architecture in one screen

Pipeline (explicit state machine in `orchestrator/pipeline.py`):

```
Watcher → Analyst → Planner → Fixer ⇄ Verifier → Liaison
ChangeEvent → ImpactReport → MigrationPlan → diff → VerificationReport → PR/issue/digest/skip
```

- `models/`: Pydantic state passed between stages (`RunState` wraps everything).
- `agents/`: one PydanticAI `Agent` per role, prompts in `agents/prompts/*.md`.
- `tools/`: deterministic tools the agents call.
- `orchestrator/`: sequencing + `policy.py` (action routing, autonomy, budgets).
- `registry/`: manifest schema, `kinds.yaml`, provider manifests.
- `memory/`: repo memory (orphan branch `apimend/state` in CI, `.apimend/` locally).

## Hard rules (do not break these)

1. `models/` imports nothing from the package.
2. `tools/` never calls an LLM. Tools are deterministic and unit-testable without API keys.
3. Agents touch the filesystem, network and GitHub **only through `tools/`**.
4. Only `orchestrator/` sequences agents. Agents never call each other. The Verifier never sees the Fixer's reasoning, only its diff.
5. Model selection lives only in `agents/base.py`. No provider-specific SDKs or features anywhere else. Models are configured as `provider:model` strings.
6. Every agent returns a Pydantic model (structured output). No free-text parsing.
7. **Never touch secrets.** Code may change how a credential is sent, never its value, which env var or secret it comes from, or secret-store config. Every Fixer diff passes `tools/secret_guard.py`.
8. Never auto-merge. The Liaison's action is the most conservative of: change `fixability`, manifest trust tier, Verifier result, repo `autonomy`.
9. Memory stores metadata only: no code snippets, payloads or secrets.

## Code conventions

- Python 3.11+, full type hints, `pyright` strict must pass. Pydantic v2.
- Async for I/O (`httpx.AsyncClient`, async subprocess). Sync is fine for pure functions.
- Shell out via `tools/sandbox.py` only, never `subprocess` directly elsewhere. No `shell=True`.
- Raise specific exceptions from `apimend.errors`; never swallow exceptions silently.
- Logging via `structlog`; never log request bodies, headers or tokens.
- Domain names follow the docs exactly: `ChangeEvent`, `ImpactReport`, `MigrationPlan`, `VerificationReport`, `fixability`, `provenance`, transform names (`rename_field`, `payload_shape_change`, …).
- Change ids are `<provider>/<release>/<slug>` and never change once published.
- Ask before adding a new runtime dependency.

## Testing

- Unit tests must not hit the network or a real model. Set `pydantic_ai.models.ALLOW_MODEL_REQUESTS = False` in `conftest.py`; use `TestModel` / `FunctionModel` for agents.
- Every tool gets fixture-based tests (`tests/fixtures/`: sample specs, sample repos, oasdiff JSON output).
- Every transform gets a before/after test on a small Python snippet.
- Registry manifests are validated by `tests/registry/` (schema, kinds, dates, targets exist in specs).
- Agent quality is measured by `evals/`, not unit tests. Don't merge prompt changes that lower eval scores.

## MVP scope (don't expand without asking)

- Language: Python consumer repos only.
- Call styles: `requests`, `httpx`, official SDKs.
- Providers: Stripe, GitHub, OpenAI.
- Delivery: CLI + GitHub Action. No hosted service, no GitHub App yet.

## Build order

Follow `IMPLEMENTATION_PLAN.md`: vertical slices S0–S10, one at a time. Deterministic slices (S0–S3) come before any LLM agent. A slice is done only when its "Done when" list and the global Definition of Done are met; tick the checkboxes in the plan as part of the PR. Its pre-approved dependency list counts as asking first.

## Working style for Claude Code

- For changes spanning more than one package (e.g. `models/` + `agents/`), propose a short plan first.
- Keep PRs small and focused on one build step or one component.
- Run `ruff`, `pyright` and `pytest` before declaring a task done.
- Commit messages: Conventional Commits (`feat(registry): …`, `fix(tools): …`).