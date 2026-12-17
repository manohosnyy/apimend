# apimend guide

The reference behind the [README](../README.md): every command, the GitHub Action and its
inputs, configuration, and what apimend keeps between runs. For the design behind it, see the
[design doc](design-doc.md); for the manifest format, the [manifest spec](manifest-spec.md); for
the security model, [SECURITY.md](../SECURITY.md).

## Contents

- [Commands](#commands)
- [Models](#models)
- [The GitHub Action](#the-github-action)
- [Model keys in the Action (`model-env`)](#model-keys-in-the-action-model-env)
- [Revising PRs from review comments](#revising-prs-from-review-comments)
- [Feature suggestions](#feature-suggestions)
- [Repo memory](#repo-memory)
- [Configuration (`.apimend.yml`)](#configuration-apimendyml)

## Commands

| Command | What it does |
|---|---|
| `apimend demo` | Fixes a bundled demo shop for an AcmePay release, with no model or key, and shows the verified diff. Needs the `demo` extra (pytest and respx). `--dir` picks where the shop goes (default: a temp dir). |
| `apimend scan <repo>` | Lists the call sites a manifest's changes affect. Makes no edits. |
| `apimend fix <repo> --local` | Rewrites the affected call sites, verifies them and commits a local branch only if verification passes. |
| `apimend run <repo>` | The same in GitHub mode, in one process: opens a draft PR, an issue, or only a job summary. |
| `apimend prepare` / `apimend publish` | The two halves of `run` that the Action uses (see [The GitHub Action](#the-github-action)). |
| `apimend respond` | Answers a collaborator's comment on an apimend PR with one verified revision and one reply. |
| `apimend registry list [PROVIDER]` | Lists bundled manifests and counts changes by fixability. To filter by provider, use its exact, case-sensitive id (e.g. `stripe`). Use `--json` for a JSON array of summaries with each manifest's total change count and a `fixability` object counting its `auto`, `assisted` and `report_only` changes (all three keys, including zero counts). Each manifest id works as `--manifest <id>`. |
| `apimend registry show <id>` | Lists each change's id, operation and fixability, followed by the total count. |
| `apimend registry draft` | Drafts a `generated` manifest from two real spec versions. |
| `apimend registry check` | Runs registry CI (manifest spec §9) on manifests. |
| `apimend registry schema` | Prints the manifest JSON Schema. |

`--manifest` takes a manifest file or the id of a bundled manifest
(`--manifest github/github-2026-03-10`). A manifest that pins its specs needs no `--spec` or
`--to-spec`: apimend fetches them and checks their sha256.

### Scan and fix the sample repo

From a clone of this repository:

```bash
uv sync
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

`fix --local` rewrites the sites, runs the repo's tests while checking every outgoing request
against the new OpenAPI spec, and commits the branch only if that passes.

### GitHub mode in one process

```bash
GITHUB_TOKEN=… uv run apimend run <repo> --github-repo OWNER/NAME --manifest … [--spec … --to-spec …]
```

`run` opens a draft PR with the evidence, or an issue, or only a job summary, and never opens a
second one for a change it already handled. In the Action, use the two-job workflow instead.

### Drafting manifests

```bash
brew install oasdiff              # 1.41.0; CI installs the pinned release tarball
uv run apimend registry draft stripe \
  --from 2026-08-26.dahlia@v2500 --to 2026-09-30.endive@v2603 \
  --only /v1/payment_intents --model <provider:model>   # without a model: oasdiff facts only
uv run apimend registry check registry-drafts/stripe/stripe-2026-09-30.endive.yaml
```

A version is the provider's API version (Stripe `info.version`, GitHub's API date, OpenAI's spec
snapshot date), optionally `@<tag or commit>`. The draft pins both specs by commit permalink and
sha256, so `scan`, `fix` and `run` need no `--spec` for it. Review a draft, delete the changes
you did not check, then set `provenance: community` and `reviewed_by`. See
[CONTRIBUTING.md](../CONTRIBUTING.md) for the whole manifest workflow.

The Watcher (the model behind `--model`) has no eval yet. On 2026-12-17, NVIDIA's `nvidia/nemotron-3-ultra-550b-a55b` failed to draft (its structured-output engine rejects the Watcher's output schema, HTTP 400), and `minimaxai/minimax-m3.1-flash` on the same endpoint (`openai-chat:` with `OPENAI_BASE_URL`) drafted the Stripe clover and dahlia manifests. A whole Stripe release is too large for one draft: pass `--only` for the paths its changelog names.

### Webhook handlers

Webhook receivers are fixed too: a payload field rename (`payload_shape_change`) is found in
event-type dispatch (routing tables, decorators, `if`/`match` branches), rewritten by a codemod,
and verified by running the handler on a payload generated from the new spec. No LLM edits
webhook handlers yet.

## Models

The base install has no provider SDK. Install the extra for the provider you use:

```bash
pipx install 'apimend[openai]'   # or anthropic, google, groq
```

Models are `provider:model` strings (`openai:<model>`, `anthropic:<model>`,
`groq:openai/gpt-oss-120b`, …). Any OpenAI-compatible endpoint works through `openai-chat:<model>`
with `OPENAI_BASE_URL` set. Which models have passed each role's evals, and a tested free setup:
[models.md](models.md).

- **Analyst.** With a model, `scan` also finds the sites static rules miss (wrapper clients,
  URLs built across functions, base URLs from settings), each with a confidence and a reason.
  Every site the model claims is checked against the source.

  ```bash
  uv run apimend scan examples/sample-repo-wrapped \
    --manifest src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml \
    --spec tests/fixtures/acmepay/openapi-2026-05-01.json \
    --model openai:<model>        # or --config <file> with models.analyst; --max-cost 0.50
  ```

- **Planner, Fixer and Critic.** `assisted` changes need a model: the Planner and Fixer edit
  the code, the Critic reviews the diff, and a repair loop feeds failed checks back to the
  Fixer. LLM work is never more than a draft PR.

  ```bash
  cp -r evals/repos/refund-desk /tmp/refund-desk && git -C /tmp/refund-desk init -q -b main \
    && git -C /tmp/refund-desk add -A && git -C /tmp/refund-desk commit -qm init
  uv run apimend fix /tmp/refund-desk --local \
    --manifest src/apimend/registry/providers/acmepay/acmepay-2027-03-01.yaml \
    --spec tests/fixtures/acmepay/openapi-2026-11-01.json \
    --to-spec tests/fixtures/acmepay/openapi-2027-03-01.json \
    --python examples/sample-repo/.venv/bin/python \
    --model groq:openai/gpt-oss-120b   # or --config <file> with models.fixer / models.critic
  ```

- **Where models come from.** `scan` and `fix --local` take models only from `--model` or
  `--config`: the scanned repo's own `.apimend.yml` never picks a model or a budget. `run`,
  `prepare` and `respond` read the repository's `.apimend.yml`, since there it is the owner's
  config. `--static` turns every model off.
- **Evals.** `uv run python -m evals.run --suite fix --model <model>` measures a model on the
  benchmark; see [evals/README.md](../evals/README.md).

## The GitHub Action

Copy [`examples/workflows/apimend.yml`](../examples/workflows/apimend.yml) to
`.github/workflows/` in the repository to keep current. Put the manifest in the repository (or
use a bundled id), plus both specs unless the manifest pins them (`spec` / `to-spec` inputs).
Enable *Settings → Actions → General → Allow GitHub Actions to create and approve pull
requests*. The example pins `manohosnyy/apimend@v0.2.0`. Pin a release tag, or better its
commit SHA.

### Two jobs

The workflow has two jobs, and each holds one kind of secret:

- `prepare` runs your repository's code (its tests run during verification). It gets a
  **read-only** token (`contents`, `pull-requests` and `issues`: read) and the model keys. It
  fixes and verifies, then uploads a plan as a one-day artifact.
- `publish` gets the **write** token (`contents`, `pull-requests` and `issues`: write) and no
  model keys. It runs none of your code: it downloads the plan, checks it against a fresh
  checkout of the run's commit, and opens the PRs and issues. It refuses a plan that does not
  pass its checks, and a plan of the wrong kind for its event (a run plan in a comment run, or
  a respond plan in any other run).

Give `publish` the same `manifest` input as `prepare` (it refuses a plan that names another
manifest), and the same `working-directory` and `config` inputs if you set any. These inputs are
relative to the repository root: check the repository out at the workspace root (no `path:` on
`actions/checkout`), or `prepare` refuses before doing any work.

So code in your repository or its dependencies can reach the model keys, but not the write
token. Use dedicated model keys with a spend cap. This holds when each job gets a fresh machine,
as on GitHub-hosted runners or ephemeral self-hosted runners. On a persistent self-hosted
runner, files or processes your code leaves behind in `prepare` can still be there when
`publish` runs on the same machine with the write token.

### The plan artifact and re-runs

The plan artifact is named after the run attempt, and `publish` accepts only a plan from its own
attempt. To retry a failed run, use *Re-run all jobs*: re-running only the failed `publish` job
finds no plan for the new attempt and fails. `command: run` is gone from the Action
(`apimend run` still works locally, in one process).

### What publish reads

`publish` reads only a fresh checkout of the run's commit, so:

- Commit the manifest (unless you use a bundled registry id) and `.apimend.yml` at that commit:
  `publish` reads both from its checkout, not from the `prepare` job's files.
- `prepare` runs only on the default branch's latest commit. If the default branch moved after
  the run was triggered, it refuses; re-run the workflow.
- `publish` can't commit a change to a `.py` file that `.gitattributes` marks binary (`binary`
  or `-diff`): the plan's diff has no text for it, so `publish` refuses the plan.

### Inputs

| Input | Used by | Meaning |
|---|---|---|
| `command` | all | `prepare`, `respond` or `publish`. |
| `manifest` | all | Manifest file (relative to the repository root) or bundled id. Required; give `publish` the same value (after `respond`, `publish` does not read it). |
| `spec` / `to-spec` | `prepare`, `respond` | The old and new OpenAPI specs (default: the specs the manifest pins). |
| `config` | all | Config file (default: `.apimend.yml` in `working-directory`, if present). |
| `working-directory` | all | The consumer repository or a subdirectory of it, relative to the repository root (default `.`). |
| `python` | `prepare`, `respond` | Interpreter for the repo's tests (default `<working-directory>/.venv`). |
| `pass-env` | `prepare`, `respond` | Space-separated names of environment variables the repo's tests need. |
| `github-token` | all | Read-only in `prepare`/`respond`, the write token in `publish` (default `github.token`). See [SECURITY.md](../SECURITY.md). |
| `model-env` | `prepare`, `respond` | Model keys, one `NAME=value` per line (below). `publish` refuses any. |

## Model keys in the Action (`model-env`)

Model keys for LLM roles go in the `prepare` (or `respond`) step's `model-env` input, one
`NAME=value` per line, never in the step's `env:`:

```yaml
      - uses: manohosnyy/apimend@<sha>
        with:
          command: prepare
          manifest: stripe/stripe-2026-09-30.endive
          model-env: |
            OPENAI_API_KEY=${{ secrets.OPENAI_API_KEY }}
            OPENAI_BASE_URL=${{ vars.OPENAI_BASE_URL }}
```

The repo's tests run during verification, as the same user as apimend. A key in the step's
`env:` would be in the environment apimend starts with, which those tests can read from `/proc`.
Through `model-env` it goes to a private file that apimend reads, deletes and loads into its own
process after start. `--pass-env` refuses the names loaded this way.

Lines are `NAME=value`; blank lines and `#` comments are skipped. These names are refused:

- names the repo's tests get anyway: `PATH`, `HOME`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TMPDIR`,
  `TEMP`, `TMP`, `SYSTEMROOT`, `USERPROFILE`;
- apimend's own credentials and settings: `GITHUB_TOKEN`, `GH_TOKEN`, and any name starting
  with `APIMEND_`, `APIMEND_GITHUB_` or `ACTIONS_`;
- names that would redirect apimend's GitHub or network traffic: `HTTP_PROXY`, `HTTPS_PROXY`,
  `ALL_PROXY`, `NO_PROXY`, `SSL_CERT_FILE`, `SSL_CERT_DIR`, `REQUESTS_CA_BUNDLE`,
  `CURL_CA_BUNDLE`, and any name starting with `GITHUB_` or `RUNNER_`;
- names that would change which code git or the dynamic loader runs: any name starting with
  `GIT_`, `LD_` or `DYLD_`.

An empty value (a missing secret or variable) is an error. Error messages never quote a value.

## Revising PRs from review comments

Copy [`examples/workflows/apimend-respond.yml`](../examples/workflows/apimend-respond.yml) too.
When a collaborator comments `/apimend fix <instruction>` (or a plain review comment, with a
liaison model) on an open apimend PR, apimend pushes one verified revision to the PR branch and
replies.

Like `apimend.yml`, it has two jobs. `respond` runs your tests with a read-only token and the
model keys, and writes a plan. `publish` holds the write token, runs none of your code,
re-checks the plan against its own event and GitHub, then pushes and replies. Give `publish` the
same `manifest` as `respond` (and the same `working-directory`, if you set one). A whole
respond → publish run is serialized per PR, so a later comment is planned after the earlier
reply is posted.

- Needs a fixer model (`models.fixer`) and a critic model (`models.critic`): without a critic
  every revision fails the `critic` check and nothing is pushed. Natural-language review
  comments also need a liaison model (`models.liaison`); `/apimend fix <instruction>` works
  without one. `models.default` covers all three.
- Only commenters with write, maintain or admin access act (checked with GitHub's collaborator
  permission API, after the `OWNER` / `MEMBER` / `COLLABORATOR` association). Comments by anyone
  else are ignored and never answered. Bots and apimend's own replies are ignored. If the token
  can't read collaborator permissions, every comment is ignored.
- Use the same `github-token` in `apimend.yml` and `apimend-respond.yml` (the default
  `github.token` in both works): a reply counts only when it comes from the identity that opened
  the PR.
- The `respond` job's checkout needs `fetch-depth: 0`.
- Known limitation: the classifier treats review comments asking to delete, skip or disable
  tests or checks as not a change request. Make those changes by hand.
- A revision never changes the PR's title, body or draft state, and never merges.

## Feature suggestions

New API features (`category: feature` changes your code could use) are suggested, never forced.
Set `adoption` in `.apimend.yml`:

```yaml
adoption: digest   # off | digest | pr
```

- `digest` (default): one issue titled "API opportunities (apimend)", updated in place each run,
  lists the features with the call sites they would touch. Close it to turn suggestions off:
  apimend leaves a closed digest closed and opens no new one.
- Every run re-analyses the features still listed: one Analyst pass, which is a model call per
  feature when the Analyst uses an LLM.
- Migration PRs get a "Related API opportunities" note when a feature touches a call site the PR
  already changes.
- `pr`: also opens a standalone feature PR on `apimend/<release>-features` when a verified fix
  exists. A feature that can't be verified stays in the digest. While a migration PR from the
  same release is open, the feature PR waits (no model budget is spent on it) and comes on the
  first run after that PR is merged or closed.
- `off`: no suggestions. apimend stops updating an existing digest issue but leaves it open;
  closing it is up to your team.

## Repo memory

apimend remembers what it handled on the orphan branch `apimend/state` (`memory.json`),
committed through the API once per run. It stores metadata only: no code, payloads or secrets.

- The `publish` job writes it, so it needs `contents: write`. If the token can't write it (a 403
  on save), the run fails after its PRs and issues were opened; they carry their metadata, so the
  next run with a writable token rebuilds memory from them.
- With a personal access token instead of `GITHUB_TOKEN`, the state-branch commits trigger
  `on: push` workflows. Add `branches-ignore: [apimend/state]` to those workflows' `push`
  trigger.
- A branch ruleset or protection rule covering `apimend/state` rejects the ref update; the job
  summary then shows "memory: not saved after 3 conflicts". Exclude `apimend/state` from
  rulesets.
- Deleting `apimend/state` does not make apimend forget: it rebuilds memory from its PRs' and
  issues' metadata. A PR closed without merging stays handled until the manifest changes.

## Configuration (`.apimend.yml`)

Optional, at the repository root (or at `config`):

```yaml
version: 1
providers: [stripe]     # only act on these providers' manifests (default: all)
autonomy: draft_pr      # report | issue | draft_pr | pr  (apimend never merges)
adoption: digest        # off | digest | pr
schedule: daily         # hourly | daily | weekly | manual; accepted but not used yet:
                        # the workflow's `cron` decides when apimend runs
models:
  default: openai:<model>   # or per role: analyst, planner, fixer, critic, liaison, watcher
budget:
  max_llm_cost_per_run: 2.0
  max_repair_rounds: 3
conventions:            # shown to the Planner and Fixer
  http_client: httpx    # the client your code uses
  test_style: pytest    # how your tests are written
  notes:                # anything else they should follow
    - Keep request helpers in api/client.py.
  learn: true           # learn team rules from closed PRs' reasons
tests:                  # how the Verifier runs your tests (default: the whole suite)
  paths: [tests/test_payments.py]   # files, directories or node ids inside the repo
  args: ["-n", "auto"]              # extra pytest arguments (here pytest-xdist)
  timeout: 600                      # seconds, 60 to 3600
```

Unknown keys are refused. With `tests.paths` or `tests.args` set, the report's `tests` line names
them, so a reviewer can see what ran. A narrow selection can't pass an HTTP fix on its own: a
rewritten call site that no test request came from fails the contract check. Mocked SDK calls
have no such check, so pick tests that exercise the code you expect apimend to change. The routing decision is the most conservative of the change's
`fixability`, the manifest's trust tier, the verification result and `autonomy`.
