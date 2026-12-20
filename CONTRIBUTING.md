# Contributing to apimend

Thanks for helping. The most useful contributions are migration manifests for real API
releases, new kinds and transforms, and bug reports with a small reproduction. Open an issue
with one of the templates first for anything larger than a fix, so we can agree on the shape
before you write it.

Security problems go through [SECURITY.md](SECURITY.md), never a public issue.

## Set up

You need Python 3.11+, [uv](https://docs.astral.sh/uv/) and, for registry work,
[oasdiff](https://github.com/oasdiff/oasdiff) 1.41.0.

```bash
uv sync                          # install dependencies
uv run pytest                    # unit tests: no network, no API keys
uv run pytest -m integration     # needs oasdiff and network
uv run ruff check . && uv run ruff format .
uv run pyright                   # strict type checking
uv run apimend registry check    # registry CI (manifest spec §9)
```

A pull request needs `ruff`, `pyright` and `pytest` clean.

## How the code is organised

The pipeline is Watcher → Analyst → Planner → Fixer ⇄ Verifier → Liaison, sequenced by
`orchestrator/`. The [design doc](docs/design-doc.md) is the source of truth for architecture
and decisions; read the relevant section before changing behaviour, and update it in the same
pull request when a decision changes.

The rules that keep apimend safe, in short:

- `tools/` is deterministic and never calls a model. Agents reach the filesystem, network and
  GitHub only through `tools/`.
- Only `orchestrator/` sequences agents. The Verifier sees the Fixer's diff, never its
  reasoning.
- Model selection lives only in `agents/base.py`; no provider-specific SDK anywhere else.
- Every agent returns a Pydantic model. No free-text parsing.
- Never touch secrets: code may change how a credential is sent, never its value, where it
  comes from, or secret-store config. Every Fixer diff passes `tools/secret_guard.py`.
- Never auto-merge. The routing decision is the most conservative of `fixability`, the
  manifest's trust tier, the verification result and the repo's `autonomy`.
- Memory stores metadata only: no code snippets, payloads or secrets.
- Shell out only through `tools/sandbox.py`, never with `shell=True`.

Ask in an issue before adding a runtime dependency.

## Tests

- Unit tests never reach the network or a real model (`ALLOW_MODEL_REQUESTS = False`); agents
  are tested with pydantic-ai's `TestModel` / `FunctionModel`.
- Every tool gets fixture-based tests (`tests/fixtures/`). Every transform gets a before/after
  test on a small Python snippet.
- Agent quality is measured by `evals/`, not unit tests. A prompt change must not lower the eval
  scores: run the suites it affects (see [evals/README.md](evals/README.md)) and add the result
  to [evals/RESULTS.md](evals/RESULTS.md).

## Commits and pull requests

- Use [Conventional Commits](https://www.conventionalcommits.org/): `feat(registry): …`,
  `fix(tools): …`, `docs: …`.
- Keep a pull request to one change: one manifest, one transform, one fix.
- Add a line to [CHANGELOG.md](CHANGELOG.md) for anything a user would notice.

## Write a manifest

A manifest describes one API release: what changed between two spec versions, how each change
affects calling code, and how to fix it. The format is in
[docs/manifest-spec.md](docs/manifest-spec.md); bundled manifests live in
`src/apimend/registry/providers/<provider>/`.

1. **Draft it.** `apimend registry draft` diffs the two real spec versions with oasdiff and
   writes a `generated` manifest, optionally enriched by a model:

   ```bash
   uv run apimend registry draft stripe \
     --from 2026-08-26.dahlia@v2500 --to 2026-09-30.endive@v2603 --model <provider:model>
   ```

   The draft pins both specs by permalink and sha256.
2. **Review every change.** For each one, check the `category`, the `fixability`
   (`auto`, `assisted`, `report_only`), the transform and its fields, and the notes against the
   provider's changelog. Delete any change you did not check. A wrong `auto` change is the
   worst kind of mistake: it is applied without a model.
   Add each operation's SDK call to `sdk_symbols.python` (for example
   `stripe.checkout.Session.create`); the draft leaves it empty, and without it the scan
   finds no code that calls the API through the provider's SDK.
3. **Promote it.** Set `provenance: community` and `reviewed_by`. The trust tiers
   (manifest spec §7) decide how far apimend goes on its own: `generated` manifests never get
   more than a draft PR or an issue.
4. **Check it.** Run `uv run apimend registry check <file>` until it passes, then
   `uv run pytest tests/registry`.
5. **Open the pull request** using the new-provider issue template's details (provider, API
   versions, spec sources).

After a new stripe-python release, `uv run python scripts/update_sdk_pins.py` refreshes
`src/apimend/registry/sdk-pins.yaml`, the API version each release sends by default.

Change ids are `<provider>/<release>/<slug>` and never change once published: repositories
remember what they handled by id. Fix a published change by editing it under the same id
(apimend notices the digest change); never rename it.

## Add a kind or transform

- **A kind** names a change an OpenAPI diff can't show (manifest spec §10). Add it to
  `src/apimend/registry/kinds.yaml` with its group, default category and maximum fixability. If
  oasdiff already has a check for it, use oasdiff's id instead; registry CI refuses collisions.
  Tests: `tests/registry/test_kinds.py`.
- **A transform** is the deterministic rewrite for a change (`rename_field`,
  `payload_shape_change`, …). Add it to the manifest schema (`src/apimend/registry/schema.py`)
  and the matching module in `src/apimend/tools/` (`transforms.py` for `rename_field`,
  `operation_transforms.py`, `payload_transforms.py`, `auth_transforms.py`,
  `sdk_transforms.py`, `value_transforms.py`),
  with a before/after test on a small snippet and a secret-guard check. Document it in the
  manifest spec in the same pull request.

Use the new-kind issue template to propose one first.
