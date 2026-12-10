# Changelog

All notable changes to apimend are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [0.1.0] - unreleased

First public release.

### Added

- Deterministic core: pydantic models for the pipeline state, an OpenAPI differ built on `oasdiff`, and a sandboxed command runner.
- Migration-manifest format, a versioned JSON Schema (`apimend registry schema`) and registry CI (`apimend registry check`).
- Bundled registry manifests for Stripe, GitHub and OpenAI (plus demo manifests for the fictional `acmepay` provider used by the sample repo), listed with `apimend registry list`; `--manifest` accepts a bundled registry id.
- Call-site finder (`apimend scan`) for `requests`, `httpx` and official SDK call styles in Python repos.
- Transform engine: field and endpoint renames, payload-shape changes, authentication changes and SDK migrations, each guarded by a secret guard that never touches credentials.
- Agent pipeline (Analyst, Planner, Fixer, Verifier, Liaison) with structured output and model-agnostic `provider:model` configuration (`apimend fix`).
- Manifest drafting: `apimend registry draft <provider> --from <v> --to <v>` diffs two provider spec versions with oasdiff and drafts a `generated` manifest (optionally enriched by an LLM) for human review.
- Webhook handlers: code that parses provider webhook payloads is found and fixed (`payload_shape_change`), verified against payloads generated from the new spec.
- Liaison delivery: verified pull requests, issues and digests with conservative autonomy routing, and `apimend respond` for review feedback.
- Repo memory kept as metadata only (`.apimend/` locally, the `apimend/state` branch in CI).
- GitHub Action (composite) and example workflows, and a migration eval benchmark.

### Changed

- Breaking: the Action moved from `action/` to the repository root (`uses: manohosnyy/apimend@...`). Existing SHA pins to `.../action@<sha>` keep working, but `uses: manohosnyy/apimend/action@main` no longer resolves.

[0.1.0]: https://github.com/manohosnyy/apimend/releases/tag/v0.1.0
