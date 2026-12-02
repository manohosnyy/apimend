# apimend

Dependabot for APIs: an open-source, model-agnostic agentic engine that turns API changes into verified pull requests.

> Status: pre-alpha (slice S2), no LLM yet. `scan` reports call sites affected by a hand-written manifest. `fix --local` rewrites them, runs the repo's tests while checking every outgoing request against the new OpenAPI spec, and commits a local branch only if that passes.

```bash
uv sync
uv run apimend --version
uv run pytest
uv run apimend scan examples/sample-repo \
  --manifest src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml \
  --spec tests/fixtures/acmepay/openapi-2026-05-01.json

uv sync --directory examples/sample-repo   # the sample repo's own test environment
uv run apimend fix examples/sample-repo --local \
  --manifest src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml \
  --spec tests/fixtures/acmepay/openapi-2026-05-01.json \
  --to-spec tests/fixtures/acmepay/openapi-2026-11-01.json
git show apimend/acmepay-2026-11-01         # the verified fix; details in apimend-report.md
```

Design: [`docs/design-doc.md`](docs/design-doc.md) · Manifest format: [`docs/manifest-spec.md`](docs/manifest-spec.md) · Build plan: [`IMPLEMENTATION_PLAN.md`](IMPLEMENTATION_PLAN.md)
