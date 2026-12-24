# Changelog

All notable changes to apimend are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.6.2] - 2026-12-24

### Changed

- **A local `fix` that finds nothing now exits with 1 when the model didn't finish checking every change**, and says "Not fixed". It used to say "nothing to fix" and exit with 0, also when the model never answered. A run without a model, and one whose model finished, still exit with 0.
- The example workflows and the README pin `manohosnyy/apimend@v0.6.2`.

### Fixed

- When a PR, an issue or the report of a local `fix` moves your code to a new Stripe version, the change's description names the version your code had. It used to name the version the release starts from, such as `2026-08-26.dahlia` for code on `2026-03-25.dahlia`.
- When the model didn't finish checking some changes, a local `fix` says how many, in its result line and at the top of the report. Before, it said only "Verified" or "Not verified", and you had to find the rest in the report's notes. The Action's job summary no longer says "no affected call sites" for such a change.
- apimend asks for `pydantic-ai-slim` 2.75.0 or later and `typer` 0.19.0 or later. It allowed 1.0 and 0.12, but doesn't start with such old versions. An install now upgrades them, or is refused if something else pins the old version.

## [0.6.1] - 2026-12-24

### Added

- `budget.max_llm_minutes_per_run` in `.apimend.yml`: how long one run waits for model answers, 30 minutes by default. When the time is up, apimend asks no model again and finishes with what it has. A PR that moves a version is then a draft that names the changes the model didn't finish checking. Before, only `max_llm_cost_per_run` stopped a run, and it can't stop a model whose price isn't known: one run on a slow free tier was cancelled after two hours. apimend before 0.6.1 refuses a config that has this key.
- The Action's `prepare` and `respond` log a `model.asked` line each time a role starts on a change, with the change's id and the minutes left. Before, a slow model and a stuck job looked the same. They now run with `--log-level info`, so their logs also show the steps that need no model.

### Changed

- **A run that waits more than 30 minutes for models now stops asking them.** If your runs take longer, set `budget.max_llm_minutes_per_run` higher when you upgrade: a change that becomes an issue because the time was up isn't tried again later.
- When `max_llm_cost_per_run` or the new limit stops a `/apimend fix`, the reply names the setting to raise. Before, most words of the reason were masked.
- The example workflows and the README pin `manohosnyy/apimend@v0.6.1`.
- `docs/models.md` says that Nemotron Ultra, the only supported Fixer model, was down again on 2026-12-24: NVIDIA answered all 17 requests of a run with HTTP 404.

### Fixed

- When the budget was used up while the Critic checked an edit, or during a repair, the issue said the Critic hadn't accepted the edit and listed its call sites as fixed. It now says the work stopped and lists them as unresolved. If a check had failed before that, the issue shows it.

## [0.6.0] - 2026-12-23

### Added

- `registry detect` finds the exact stripe-python release in more files: `Pipfile.lock`, `stripe==X` in `pyproject.toml` (`[project]` dependencies, extras and dependency groups), and the `.txt` files in a `requirements` directory.
- A repo on any `basil`, `clover` or `dahlia` version of Stripe gets the next named release. From `2025-09-30.clover`, for example, `registry detect` now picks `stripe/stripe-2026-03-25.dahlia`, and the PR moves every `clover` version in the code. Before, it picked a release only from the version right before it, so most versions got nothing until you moved the pin yourself. Manifests list these versions in the new optional field `release.also_from` (manifest version `0.3.2`).
- `registry detect` lists the bundled releases your version is already past, and `registry detect --check` scans your code for each of them and picks those that may still affect it. An SDK upgrade moves the version your code sends, not your calls. `--check` downloads the releases' specs and uses no model; plain `detect` still works offline.
- `registry detect` also covers a repo that calls GitHub's REST API and never names `X-GitHub-Api-Version`: GitHub then uses `2022-11-28`. The release after it is picked only with `--check`, when the scan finds an affected call. Its PR is at most a draft that says to send the new version when you merge it; an issue and the report of a local `fix` say so too. Manifests hold the default in the new optional fields `provider.versioning.default_version` and `hosts` (manifest version `0.3.2`).
- `apimend prepare --analysis static`, and the Action input `analysis`, look for affected calls without a model. The Planner, Fixer and Critic still use theirs.
- The Action's `command: detect` has a second output, `static`: the ids to run with `analysis: static`.

### Changed

- **`apimend-auto.yml` can now open PRs and issues for releases your version is already past**, and for the release after GitHub's default version when your code names none, since `command: detect` always uses `--check`. It takes longer (20 to 45 seconds for each past Stripe release on a repository with 1,300 Python files) and downloads public specs, still without a token or model keys. Update your copy of `apimend-auto.yml` too: the old one works, but asks your Analyst model about those releases on every run. If you edited it, add only the `static` output of its `detect` job and the `analysis` input of its `prepare` job.
- The PR for a release your version is already past is titled `fix(stripe): update code for API <version>` and says that no version moves. When the code sends another version than the one a release starts from, the skipped version bump says so; it used to say that no version is pinned.
- A migration PR's first sentence names the version your code had, not the one the release starts from.
- One of the newly read files can disagree with your lock file, such as an old pin in `examples/pyproject.toml`. `registry detect` then chooses nothing and names both places. If you name the manifest yourself, the Action and `apimend run` open an issue that says to set `stripe.api_version` by hand; a local `fix` doesn't warn about it. Before, when two files disagreed, a run left out the version bump without saying so and could still open a PR with the release's other fixes.
- When NVIDIA, Anthropic, Google or Groq answers a model request with HTTP 400 or 413 because the model is down (NVIDIA), the account has no credit or reached its spend limit (Anthropic), the API key is wrong (Google) or a token limit is reached (Groq), the report says so. It used to say only the status.
- The example workflows and the README pin `manohosnyy/apimend@v0.6.0`. The README's Quickstart uses `registry detect --check`.
- `docs/models.md` says that no backup for the Fixer model has been measured, and that Nemotron Ultra, down on 2026-12-20, answered again on 2026-12-23.
- When a repo's version is the newest one apimend bundles or later, `registry detect` says that no later release is bundled and names the newest. It used to say that no release starts at a version later than the newest one.

### Fixed

- A model response without a completion in it, such as an error sent with HTTP 200, is reported as a failed request. The report used to blame the model: "no valid structured output after retries".
- A lock file with a number of more than 4,300 digits no longer stops `registry detect`, `scan` or `fix`. One with extremely long dotted keys, which took minutes to parse, is skipped. A file skipped for these reasons, or because it isn't valid TOML or JSON, is named in a warning.

## [0.5.4] - 2026-12-21

### Changed

- The example workflows and the README pin `manohosnyy/apimend@v0.5.4`.
- The README's Quickstart starts with `apimend registry detect` and shows what `scan` prints today. It no longer says the bundled Stripe releases form one path to the newest version: they are separate steps, and it says how to move between them.
- The README's links and demo image are absolute URLs, so they work on PyPI too.
- `docs/models.md` states the limits of the free-tier setup, checked on 2026-12-20, and how to check that a model is up. The guide says to draft manifests with oasdiff 1.41.0, since `brew` installs a newer version.

## [0.5.3] - 2026-12-20

### Changed

- The example workflows and the README pin `manohosnyy/apimend@v0.5.3`.

### Fixed

- When the model's check of a change fails (the service is down, or the budget is used up), the PR that moves the API version is a draft and its **Routing** line names the unchecked changes. With `autonomy: pr` it could open ready to merge, with the failure only under **Notes**. Runs with no model are unchanged.

## [0.5.2] - 2026-12-20

### Added

- `scan` finds calls on the objects stripe-python returns, without a model: `intent = stripe.PaymentIntent.retrieve(id)`, then `intent.confirm(...)`, or the two chained. If the code doesn't show where the object came from, the version-bump PR lists the call and is a draft, but only when the call names the changed field.
- `scan` also reads `save()` on those objects: in `c = stripe.Customer.retrieve(id)`, `c.email = x`, `c.save()`, the attributes set before the call are the fields it sends. A `save()` on an object from elsewhere is listed, and makes the version-bump PR a draft, only when the changed field is set on that object.
- `registry detect` works for a repo that sets no Stripe version. It reads the stripe-python release from `uv.lock`, `poetry.lock` or a `stripe==X` line in `requirements*.txt`, and looks up the API version that release sends in a bundled table (stripe-python 6.0.0 to 17.2.0). The migration PR then sets the version in the code: `stripe.api_version = "..."` after each `stripe.api_key = ...`, and `stripe_version="..."` on each `StripeClient(...)`. After that, upgrading stripe-python no longer changes the API version. With nowhere to add it, the release gets an issue that says what to set by hand.

### Changed

- The example workflows and the README pin `manohosnyy/apimend@v0.5.2`.

### Fixed

- With a model, an SDK call that doesn't send the changed field is no longer listed as "needs a human". The scan had ruled it out, but the model could report it again; HTTP calls were already protected.
- The contract and webhook check summaries in a PR name the API version the manifest migrates to ("3 requests matched the 2026-03-10 spec"), not the version written in the provider's OpenAPI file, which for GitHub is 1.1.4.
- A file name in a PR's **Routing** line can no longer form a link or mention someone.

## [0.5.1] - 2026-12-19

### Added

- The version bump of the bundled Stripe releases reaches repos that call Stripe only through stripe-python: `stripe.api_version`, `stripe_version=` on a call or on `StripeClient`, and `options={"stripe_version": ...}`, which `registry detect` now reads too. The PR is a draft when no test request sends the new version (a mocked SDK), or when a call the release may break looks made on a `StripeClient` the scan can't follow; the PR lists those calls.
- `scan` finds stripe-python calls made on a `StripeClient` object without a model, such as `client.v1.payment_intents.update("pi_1", {...})`, and reads the fields they send from `params`. A client with `base_addresses` and one passed in as a parameter are still left to the model.
- `scan` finds openai-python calls made on a client object without a model: `client = OpenAI()` or `AsyncOpenAI()`, at module level, in a function, in a `with` block or on `self`. A client with another `base_url` or `provider`, an `AzureOpenAI` client, and a client passed in as a parameter are still left to the model.

### Changed

- The bundled `openai/openai-2026-12-01` manifest is reviewed and now `community`. It drops 3 realtime `noise_reduction` changes OpenAI's changelog doesn't name, and reports the calls hit by OpenAI's 2026-11-30 shutdown of reusable prompts (`prompt`) and the Evals API: 17 `report_only` changes, each naming its openai-python call.
- A deprecated request-body field flags only the calls that may send it.
- The README links a merged real-world fix, and the guide and example workflows say to start manual runs from the default branch, since `prepare` refuses other commits.
- The example workflows and the README pin `manohosnyy/apimend@v0.5.1`.

### Fixed

- The contract check accepts valid Stripe requests. It failed every one to an operation with nested fields such as `expand`, so a Stripe fix whose tests send requests could never be verified. It also reports form fields those operations don't have, which it used to ignore.
- `publish` no longer fails with "already exists" when a manifest gains a change after its release's PR was opened and that PR's branch still exists, such as the version bump 0.5.0 added to the bundled Stripe and GitHub releases. The new PR goes to the next free branch, `apimend/<release>-r2`.

## [0.5.0] - 2026-12-18

### Added

- A manifest can bump the API version for a whole release: an `api-version-released` change with `operation: "*"` and a header `bump_version` from the release's `from_version` to its `to_version`. It also rewrites Stripe's `stripe.api_version` and `stripe_version=` pins, and test assertions that check the old version. When the code pins no version, the change is skipped. While other changes of the release aren't in the code yet (an issue, unresolved sites, or an earlier PR not merged), the PR is a draft that names them.
- The bundled Stripe (clover, dahlia, endive) and GitHub (2026-03-10) manifests move the pinned API version (`Stripe-Version`, `X-GitHub-Api-Version`) as part of their migration PR, so `apimend registry detect` moves on to the next release once it merges. A repo that calls Stripe only through stripe-python is not reached yet.

### Changed

- The example workflows and the README pin `manohosnyy/apimend@v0.5.0`.

## [0.4.0] - 2026-12-17

### Added

- `apimend registry detect [REPO]` finds the API versions a repository pins (a `Stripe-Version` or `X-GitHub-Api-Version` header value, `stripe.api_version`, `stripe_version=`) and names the bundled release that starts at each one; `--json` prints the manifest ids. The Action's `command: detect` sets a `manifests` output from it, `examples/workflows/apimend-auto.yml` runs `prepare` and `publish` once per id, and a new `plan-name` input keeps their plans apart.

### Changed

- The Action's `manifest` input is optional in its metadata, since `command: detect` takes none; `prepare`, `respond` and `publish` still refuse an empty one. The example workflows and the README pin `manohosnyy/apimend@v0.4.0`.

## [0.3.0] - 2026-12-17

### Added

- Two older Stripe releases in the bundled registry, `stripe/stripe-2025-09-30.clover` (from `2025-08-27.basil`) and `stripe/stripe-2026-03-25.dahlia` (from `2026-02-25.clover`), so a repository pinned to a basil or clover version has a path to endive. Both are `community` (reviewed): every change comes from the spec diff and is named in Stripe's changelog.
- `apimend registry list --json` prints a JSON array of bundled manifest summaries, with each manifest's change counts by fixability.
- `apimend registry list [PROVIDER]` accepts an optional provider filter.
- `apimend registry show <id>` lists the changes in a bundled manifest.

### Changed

- `apimend registry list` breaks down each manifest's change count by fixability.

### Fixed

- Agents send a string schema with a `pattern` to the model without its `maxLength`/`minLength`, and still check the length when the answer comes back. NVIDIA's structured-output engine refused the Watcher's output schema over such a string (`RenameSymbol`, HTTP 400 "Unable to determine if regex is empty"), so `apimend registry draft` failed on Nemotron; it drafts again.
- The bundled `stripe/stripe-2026-09-30.endive` manifest keeps only the 17 changes Stripe's changelog names and is now `community`: it drops 27 IGIC tax-registration options and the `/v1/link_account_sessions` filter, which only the spec diff showed, and its Radar Payment Evaluation score change is `report_only` (a response field that may be null). `openai/openai-2026-12-01` drops 16 entries that were the same value rewritten from `enum` to `const`, not breaking changes.
- The example workflows work when copied into a real repository: they use the bundled `stripe/stripe-2026-09-30.endive` manifest, which pins its specs, instead of AcmePay sample files a repository doesn't have, and say which bundled manifests need `model-env`. `docs/guide.md` and the README match.
- In the two-job Action, a run whose changes an earlier apimend PR already handles says so: prepare prints `Nothing to open: N already handled.` and publish `Nothing opened: N already handled.`, as a single `apimend run` does. Before, prepare printed `Planned digest issue update` even when the digest listed nothing, and publish said `no changes for this repository`.

## [0.2.0] - 2026-12-17

### Added

- `apimend demo`: fixes a bundled demo shop for an API change, end to end, with no model and
  no API key, and shows the verified diff. Install with the `demo` extra:
  `uvx --from 'apimend[demo]' apimend demo`.
- `docs/models.md`: the models that have passed each role's evals, and a tested free setup.
- The keyless scan finds API URLs held in variables: a local variable assigned once, a module constant, or a module constant inside an f-string (`f"{API_BASE}/v1/charges"`). Ambiguous names are still left to the LLM Analyst.
- `tests:` in `.apimend.yml` chooses which tests the Verifier runs (`paths`, extra pytest `args` such as `-n auto`) and its time limit (`timeout`, up to an hour). The report names the selection.

### Changed

- The scan no longer reports a call for a removed, retyped or narrowed request-body field when the call certainly doesn't send that field (for example, code that already sends `assignees` is not flagged for GitHub's removed `assignee`). Calls whose body it can't read are still reported.
- A request-body field that becomes required no longer flags calls that certainly escape it: for a nested field (Stripe's `billing_cycle_anchor.type`), calls that don't send the parent; for a top-level field, calls that already send it.
- The scan reads a body dict that the code builds up by key (`data["description"] = ...`), also when it is passed to an SDK call as `**data`: a call no longer gets flagged for a removed field it can never send.
- The lint and type checks fail a fix only on problems it added: problems already in the changed files, or in the modules they import, no longer make every fix "Not verified".
- The Fixer no longer adds a field the call didn't send, unless the API change makes that field required: a fix changes only what the change needs.
- A fixed SDK call that the repo's tests mock (so no request is ever sent) is checked from its source: once it no longer sends a removed field, or always sends a newly required one, it passes the contract check, and the report says how many calls were checked this way.

### Fixed

- `docs/models.md` recommends `openai-chat:nvidia/nemotron-3-ultra-550b-a55b` for the Planner, Fixer and Critic: NVIDIA retired Mistral Large 4, which the tested setup used before, and Nemotron Ultra passed the full fix suite (17/18 expected fixes verified, 0 bad PRs).
- `apimend demo` runs on a machine with no git identity configured (`user.name`, `user.email`): it commits as apimend.
- The Stripe `2026-09-30.endive` manifest names each change's stripe-python call (`sdk_symbols`), so the scan finds code that calls Stripe through the SDK, such as `stripe.checkout.Session.create(payment_method_types=...)`. Before, it found only raw HTTP calls.
- A failing test is named in the report again when the repo's pytest config forces colored output (`addopts = --color=yes`): the Verifier runs pytest with `--color=no`.

## [0.1.0] - 2026-12-15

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
- Documentation for launch: a README with a keyless quickstart, `docs/guide.md` (every command, Action input and setting), `CONTRIBUTING.md` with a manifest-writing guide, `SECURITY.md` (reporting, the two-job security model, accepted risks and best-effort limits) and issue forms for new providers, new kinds and bugs.
- Liaison delivery: verified pull requests, issues and digests with conservative autonomy routing, and `apimend respond` for review feedback.
- Repo memory kept as metadata only (`.apimend/` locally, the `apimend/state` branch in CI).
- GitHub Action (composite) and example workflows, and a migration eval benchmark.

### Changed

- Breaking: the Action moved from `action/` to the repository root (`uses: manohosnyy/apimend@...`). Existing SHA pins to `.../action@<sha>` keep working, but `uses: manohosnyy/apimend/action@main` no longer resolves.

[Unreleased]: https://github.com/manohosnyy/apimend/compare/v0.6.2...HEAD
[0.6.2]: https://github.com/manohosnyy/apimend/compare/v0.6.1...v0.6.2
[0.6.1]: https://github.com/manohosnyy/apimend/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/manohosnyy/apimend/compare/v0.5.4...v0.6.0
[0.5.4]: https://github.com/manohosnyy/apimend/compare/v0.5.3...v0.5.4
[0.5.3]: https://github.com/manohosnyy/apimend/compare/v0.5.2...v0.5.3
[0.5.2]: https://github.com/manohosnyy/apimend/compare/v0.5.1...v0.5.2
[0.5.1]: https://github.com/manohosnyy/apimend/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/manohosnyy/apimend/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/manohosnyy/apimend/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/manohosnyy/apimend/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/manohosnyy/apimend/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/manohosnyy/apimend/releases/tag/v0.1.0
