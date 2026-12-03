# apimend

Dependabot for APIs: an open-source, model-agnostic agentic engine that turns API changes into verified pull requests.

> Status: pre-alpha (slice S4). `scan` reports call sites affected by a hand-written manifest; with a model it also finds the ones static rules miss (wrapper clients, URLs built across functions, base URLs from settings), each with a confidence and a reason, and every site the model claims is checked against the source. `fix --local` rewrites them, runs the repo's tests while checking every outgoing request against the new OpenAPI spec, and commits a local branch only if that passes. `run` does the same in GitHub mode: it opens a draft PR with the evidence, or an issue, or only a job summary, and never opens a second one for a change it already handled.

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

### LLM Analyst (S4)

```bash
uv sync --extra openai          # or anthropic, google, groq; the base install has no provider SDK
export OPENAI_API_KEY=...
uv run apimend scan examples/sample-repo-wrapped \
  --manifest src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml \
  --spec tests/fixtures/acmepay/openapi-2026-05-01.json \
  --model openai:<model>        # or --config <file> with models.analyst; --max-cost 0.50
uv run python -m evals.run --model openai:<model> --model anthropic:<model>   # see evals/README.md
```

The LLM runs only with `--model` or `--config`: the scanned repo's own `.apimend.yml` never picks a model or a budget. `fix` and `run` stay deterministic until S5.

## GitHub Action

Copy [`examples/workflows/apimend.yml`](examples/workflows/apimend.yml) to `.github/workflows/` in the repository to keep current, and put the manifest and both specs in the repository (specs are inputs until apimend fetches them itself). Enable *Settings → Actions → General → Allow GitHub Actions to create and approve pull requests*. Optional `.apimend.yml`:

```yaml
version: 1
autonomy: draft_pr   # report | issue | draft_pr | pr  (apimend never merges)
```

Locally, the same thing: `GITHUB_TOKEN=… uv run apimend run <repo> --github-repo OWNER/NAME --manifest … --spec … --to-spec …`.

Design: [`docs/design-doc.md`](docs/design-doc.md) · Manifest format: [`docs/manifest-spec.md`](docs/manifest-spec.md) · Build plan: [`IMPLEMENTATION_PLAN.md`](IMPLEMENTATION_PLAN.md)

Licensed under the [Apache License 2.0](LICENSE).
