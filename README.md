# apimend

Dependabot for APIs: an open-source, model-agnostic engine that turns API changes into verified
pull requests.

![apimend demo: an API change fixed and verified in seconds, with no model and no API key](https://raw.githubusercontent.com/manohosnyy/apimend/main/docs/assets/demo.gif)

> Early release (0.x). Python repositories that call Stripe, GitHub or OpenAI through
> `requests`, `httpx` or the official SDKs.

## See it work (10 seconds)

No model, no API key (apimend 0.2.0 and later):

```bash
uvx --from 'apimend[demo]' apimend demo
```

It copies a small shop that calls AcmePay (a fictional payments API) into a temporary git
repository, rewrites its calls for a release that renamed `source` to `payment_method`, runs
the shop's tests while checking every request against the new OpenAPI spec, and commits the fix
to a branch.

Real-world run: apimend found and verified
[a Stripe fix in TimeTracker](https://github.com/DRYTRIX/TimeTracker/pull/1066), and the
maintainers merged it.

## The problem

APIs change under your code. A field is renamed, a parameter becomes required, an endpoint
moves, a webhook payload changes shape. Dependabot and Renovate bump the SDK version, but they
don't touch the calls your code makes, so the breakage shows up in production or in a
deprecation email.

apimend reads what changed in the provider's API (a migration manifest for each API release,
built from the two OpenAPI specs), finds the call sites in your repository that the change
affects, fixes them, checks the fix against the new API contract, and opens a pull request with
the evidence. It never merges. A manifest reviewed by contributors (`community`) can go as far
as your settings allow; an unreviewed `generated` draft never gets more than a draft PR or an
issue.

## Quickstart (60 seconds)

No API keys, no workflow, no changes to your code:

```bash
pipx install apimend          # or: uv tool install apimend
cd your-repo
apimend registry detect . --check   # the API versions you use, and the releases to look at
apimend scan . --manifest github/github-2026-03-10   # use an id that detect printed
```

```text
github: 2022-11-28, GitHub's default; the code sends no X-GitHub-Api-Version (issue_bot/issues.py:15)
  next release: github/github-2026-03-10
  affects your code: github/github-2026-03-10 (2 call sites)

github/2026-03-10/request-property-removed-repos-owner-repo-issues-assignee  POST /repos/{owner}/{repo}/issues  fixability=assisted
  issue_bot/issues.py:15:13  requests  POST /repos/{owner}/{repo}/issues
github/2026-03-10/request-property-removed-repos-owner-repo-issues-issue  PATCH /repos/{owner}/{repo}/issues/{issue_number}  fixability=assisted
  issue_bot/issues.py:26:13  requests  PATCH /repos/{owner}/{repo}/issues/{issue_number}
github/2026-03-10/api-version-bump  *  fixability=auto
  issue_bot/issues.py:15:13  requests  POST /repos/{owner}/{repo}/issues
  issue_bot/issues.py:26:13  requests  PATCH /repos/{owner}/{repo}/issues/{issue_number}
4 affected call sites across 3 changes.
```

`--check` runs that scan for the release after GitHub's default version, as here, and for every
release your version is already past: upgrading stripe-python moves the version your code sends, not
the parameters it passes. It downloads the public OpenAPI specs and uses no model. On a large
repository it can take a few minutes. Without `--check`, `detect` stays offline and can't tell which
of those releases affect your code. The release after a version your code or your SDK sets is always
the next one to adopt, so `--check` doesn't scan for it: `scan` shows what it affects.

In the scan, every change of the release is listed by its id, with the operation it affects and its
`fixability`: `auto` changes are fixed by a deterministic rewrite, `assisted` ones need a model,
`report_only` ones need a human. Under each change are the call sites it affects, as
`file:line:column` and call style, or `(no affected call sites)` when your code doesn't use it.
`api-version-bump` is the move to the release's API version, so a call can appear there and under
another change. This example sends no version, and apimend doesn't add GitHub's header: its PR tells
you to send `2026-03-10` when you merge. `scan` makes no edits. Without a model it also prints
`note: LLM analysis off: no model chosen`: the deterministic analysis above needs none.

If `detect` finds no next release, it says why. `apimend registry list` shows every bundled
manifest, and `scan` takes any of those ids. OpenAI's API has no version to detect, so pick its
manifest from that list.

## Get draft PRs (about 10 minutes)

The GitHub Action runs apimend on a schedule and opens a draft PR for each API release your
code needs to adopt.

1. Copy [`examples/workflows/apimend.yml`](https://github.com/manohosnyy/apimend/blob/main/examples/workflows/apimend.yml) to
   `.github/workflows/` in your repository, and edit it. From your repository's root:

   ```bash
   mkdir -p .github/workflows
   curl -fsSL -o .github/workflows/apimend.yml \
     https://raw.githubusercontent.com/manohosnyy/apimend/v0.6.1/examples/workflows/apimend.yml
   ```

   - The example sets `manifest:` in both jobs to the bundled Stripe release
     `stripe/stripe-2026-09-30.endive`. Change both to the release you need: a bundled id (from
     `apimend registry list`) or a manifest file in your repository.
   - Or let apimend pick: copy `examples/workflows/apimend-auto.yml` instead, which runs the next bundled release for each API version your code pins, or, for Stripe, the version your locked stripe-python release sends, and any release that version is already past but your code isn't ready for. If your code sends GitHub no version, it runs the release after GitHub's default when that affects your code ([guide](https://github.com/manohosnyy/apimend/blob/main/docs/guide.md#let-apimend-pick-the-manifest)).
   - Bundled Stripe, GitHub and OpenAI manifests pin their OpenAPI specs. For a manifest that
     doesn't (your own, or the AcmePay sample), add the `spec` and `to-spec` inputs.
   - The `prepare` job installs your repository with `uv sync --locked`, so its tests run in
     `.venv`. If you don't use uv, replace that step with your own install and set the
     action's `python` input to the interpreter it creates.
2. `assisted` changes need a model. Add its key as a repository secret and pass it through the
   `prepare` step's `model-env` input, never the step's `env:` (see the commented lines in the
   example), and name the model in `.apimend.yml` (below). Use a dedicated key with a spend
   cap. For an OpenAI-compatible endpoint, also pass `OPENAI_BASE_URL` and use an
   `openai-chat:<model>` name ([docs/guide.md](https://github.com/manohosnyy/apimend/blob/main/docs/guide.md#models)).
3. Turn on *Settings → Actions → General → Allow GitHub Actions to create and approve pull
   requests*.
4. Run the workflow from the Actions tab (or wait for the daily schedule).

A PR carries the changed call sites, the verification results and the cost. To ask for a change,
copy [`examples/workflows/apimend-respond.yml`](https://github.com/manohosnyy/apimend/blob/main/examples/workflows/apimend-respond.yml) too (with
the same edits, and the same `model-env` on its `respond` step) and comment
`/apimend fix <instruction>` on the PR: apimend pushes one verified revision and replies.

The examples pin `manohosnyy/apimend@v0.6.1`; for the strictest setup, pin that release's
commit SHA instead. Every command, input and option is in
[docs/guide.md](https://github.com/manohosnyy/apimend/blob/main/docs/guide.md).

## What needs a model

Many API changes can be fixed without any model or API key. A change is fixed by a deterministic
rewrite when its manifest marks it `auto` and every step is one of these transforms:
`rename_field`, `replace_operation`, `bump_version`, `change_default`, `change_enum`,
`remove_field`, `move_field`, `change_auth_header` and `rename_symbol`, plus
`payload_shape_change` in webhook handlers. Even then, a call site the rewrite can't prove safe
is left alone.

Of the bundled manifests, only the AcmePay sample `acmepay/acmepay-2026-11-01` (the one
`apimend demo` uses) is fixed without a model. In the others, only the Stripe and GitHub version
bumps are `auto`; the rest are `assisted` and need a model, or `report_only` and become an issue
for a human. Every OpenAI change is `report_only`: OpenAI shut down the Evals API and reusable
prompts, and no code edit can replace them.

The three bundled Stripe releases are separate steps: `2025-08-27.basil` → `2025-09-30.clover`,
`2026-02-25.clover` → `2026-03-25.dahlia`, and `2026-08-26.dahlia` → `2026-09-30.endive`. Each one
also takes a repository on an earlier version of the named release it starts from, since Stripe makes
[no breaking changes](https://docs.stripe.com/api/versioning) between those: from
`2025-09-30.clover`, for example, the second step moves you straight to `2026-03-25.dahlia`. `detect`
picks the step for the version you are on, and says so when none fits. With `--check` it also finds
the steps an SDK upgrade took you past while your code still sends what they removed.

Everything else needs a model:

- `assisted` changes: new required fields, type changes, new headers, error handling, or a
  manifest's free-form guidance;
- call sites the rewrite can't prove: URLs built across functions, wrapper clients, base URLs
  from settings;
- revising a PR from review comments.

Without a model, those become an issue for a human instead of a PR. `scan` needs no model
either. Which models have passed each role's evals, a setup tested on free tiers, and what
limits it today:
[docs/models.md](https://github.com/manohosnyy/apimend/blob/main/docs/models.md).

## How verification works

A fix becomes a PR only if it passes these checks, all run on your repository:

- **Contract check.** Your tests run while apimend records every outgoing request at the client
  layer (`requests` and `httpx` sessions), before transport-level mocks such as `responses` or
  `respx` intercept it, and validates it against the new OpenAPI spec. So it works when your
  tests mock the API that way. If a test patches the call itself, nothing is recorded and the
  fix is not verified. Fixes to SDK calls are checked by your tests and the Critic instead.
  Webhook handlers run on a payload generated from the new spec.
- **Your tests.** The repository's own test suite must pass.
- **Secret guard.** The diff may change how a credential is sent, never its value or where it
  comes from.
- **Lint and types**, when the repository configures them.
- **Critic.** For model-written fixes, a separate model reviews the diff (never the Fixer's
  reasoning). A failed check goes back to the Fixer for another try, a few rounds at most; a
  secret-guard failure or an error ends the loop at once.

What happens next is the most conservative of four things: the change's `fixability`, the
manifest's trust tier, the verification result and your `autonomy` setting. The result is a
PR, an issue, a digest entry or nothing. Model-written work is never more than a draft PR.

## Safety guarantees

- **apimend never merges.** A human reviews and merges every PR.
- **It never changes a secret.** Every diff passes the secret guard. The guard is a safety net
  for model mistakes, with known limits listed in SECURITY.md.
- **The write token never shares a job with your code.** In the Action, your tests run in a
  job with a read-only token; a second job with the write token runs none of your code and
  re-checks everything before it writes. This assumes GitHub-hosted or ephemeral runners.
- **Model keys stay out of your tests' environment**, though code in your repository can still
  reach them in the job that runs it: use dedicated, spend-capped keys.
- **Memory stores metadata only**: change ids, PR numbers and outcomes, never code or secrets.

What each job can reach, the accepted risks and how to report a vulnerability:
[SECURITY.md](https://github.com/manohosnyy/apimend/blob/main/SECURITY.md).

## How it compares

| | Dependabot, Renovate | Coding agents | apimend |
|---|---|---|---|
| Notices an API change | SDK version bumps | when asked | from a manifest for each API release |
| Changes your call sites | no | yes | yes |
| Checks the fix against the new API contract | no | not built in | yes, every request your tests make |
| Output | version bump PR | a diff or a PR | a verified draft PR, an issue or a report |

## Scope

- **Languages:** Python.
- **Call styles:** `requests`, `httpx`, the official SDKs, and webhook handlers.
- **Providers:** Stripe, GitHub and OpenAI (bundled manifests); any provider with an OpenAPI
  spec through a manifest you write.
- **Models:** `provider:model` strings. The Action includes the `openai`, `anthropic`,
  `google` and `groq` providers, plus any OpenAI-compatible endpoint (`openai-chat:<model>`
  with `OPENAI_BASE_URL`); with the CLI, install the extra for your provider. Deterministic
  changes need no model. Which models have passed each role's evals, with a setup tested on
  free tiers: [docs/models.md](https://github.com/manohosnyy/apimend/blob/main/docs/models.md).
- **Delivery:** the CLI and the GitHub Action. No hosted service.

## Configuration

Optional, `.apimend.yml` at the repository root:

```yaml
version: 1
autonomy: draft_pr   # report | issue | draft_pr | pr  (apimend never merges)
models:
  default: openai:<model>
```

All keys: [docs/guide.md](https://github.com/manohosnyy/apimend/blob/main/docs/guide.md#configuration-apimendyml).

## Contributing

Manifests for new API releases are the most useful contribution. See
[CONTRIBUTING.md](https://github.com/manohosnyy/apimend/blob/main/CONTRIBUTING.md) for setup, the rules the code follows, and how to write a
manifest.

Design: [docs/design-doc.md](https://github.com/manohosnyy/apimend/blob/main/docs/design-doc.md) · Manifest format:
[docs/manifest-spec.md](https://github.com/manohosnyy/apimend/blob/main/docs/manifest-spec.md) · Security: [SECURITY.md](https://github.com/manohosnyy/apimend/blob/main/SECURITY.md) ·
Changes: [CHANGELOG.md](https://github.com/manohosnyy/apimend/blob/main/CHANGELOG.md)

Licensed under the [Apache License 2.0](https://github.com/manohosnyy/apimend/blob/main/LICENSE).
