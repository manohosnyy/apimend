# apimend guide

The reference behind the [README](../README.md): every command, the GitHub Action and its
inputs, configuration, and what apimend keeps between runs. For the design behind it, see the
[design doc](design-doc.md); for the manifest format, the [manifest spec](manifest-spec.md); for
the security model, [SECURITY.md](../SECURITY.md).

## Contents

- [Commands](#commands)
- [Models](#models)
- [The GitHub Action](#the-github-action)
- [Let apimend pick the manifest](#let-apimend-pick-the-manifest)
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
| `apimend registry detect [REPO]` | Finds the API versions a repository pins and, per provider, the bundled release that comes next (see [Let apimend pick the manifest](#let-apimend-pick-the-manifest)). `--check` also scans your code for the releases its version is already past, and for the next one when the version is only GitHub's default. `--json` prints only a JSON array of the manifest ids to run. |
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
# First install oasdiff 1.41.0: https://github.com/oasdiff/oasdiff/releases/tag/v1.41.0
uv run apimend registry draft stripe \
  --from 2026-08-26.dahlia@v2500 --to 2026-09-30.endive@v2603 \
  --only /v1/payment_intents --model <provider:model>   # without a model: oasdiff facts only
uv run apimend registry check registry-drafts/stripe/stripe-2026-09-30.endive.yaml
```

Use that oasdiff version: `brew install oasdiff` now installs a newer one, which can give a change
another `severity` (the draft then prints a note).

A version is the provider's API version (Stripe `info.version`, GitHub's API date, OpenAI's spec
snapshot date), optionally `@<tag or commit>`. The draft pins both specs by commit permalink and
sha256, so `scan`, `fix` and `run` need no `--spec` for it. Review a draft, delete the changes
you did not check, then set `provenance: community` and `reviewed_by`. See
[CONTRIBUTING.md](../CONTRIBUTING.md) for the whole manifest workflow.

The Watcher (the model behind `--model`) has no eval yet. NVIDIA's `minimaxai/minimax-m3.1-flash` (`openai-chat:` with `OPENAI_BASE_URL`) drafted the Stripe clover and dahlia manifests, and `nvidia/nemotron-3-ultra-550b-a55b` drafts on the same endpoint since 0.3.0 (before, NVIDIA refused the Watcher's output schema with HTTP 400). A whole Stripe release is too large for one draft: pass `--only` for the paths its changelog names.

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
with `OPENAI_BASE_URL` set. Which models have passed each role's evals, and a setup tested on free
tiers with its limits:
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
    --model <provider:model>      # or --config <file> with models.fixer / models.critic
  ```

  Choose a model that has passed the fix suite ([models.md](models.md)). This example has three
  changes, each with several model calls: a free tier's daily limit can end it early, and the
  result is then "Not verified" with no branch.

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
requests*. The example pins `manohosnyy/apimend@v0.6.2`. Pin a release tag, or better its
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
  the run was triggered, it refuses; start a new run, since *Re-run all jobs* reuses the old
  commit. When you start a run by hand (*Actions → Run workflow*), choose the default branch:
  `prepare` refuses a run on any other commit.
- `publish` can't commit a change to a `.py` file that `.gitattributes` marks binary (`binary`
  or `-diff`): the plan's diff has no text for it, so `publish` refuses the plan.

### Inputs

| Input | Used by | Meaning |
|---|---|---|
| `command` | all | `detect`, `prepare`, `respond` or `publish`. |
| `manifest` | `prepare`, `respond`, `publish` | Manifest file (relative to the repository root) or bundled id. Required by these three; give `publish` the same value (after `respond`, `publish` does not read it). `detect` takes none. |
| `plan-name` | `prepare`, `respond`, `publish` | Name of the plan artifact (default `apimend-plan-<run id>-<run attempt>`). Set it only when one run has several `prepare` jobs, and give `publish` the same value. Every `/` becomes `-`; the rest may hold only letters, digits, `.`, `_` and `-`. |
| `spec` / `to-spec` | `prepare`, `respond` | The old and new OpenAPI specs (default: the specs the manifest pins). |
| `config` | all | Config file (default: `.apimend.yml` in `working-directory`, if present). |
| `working-directory` | all | The consumer repository or a subdirectory of it, relative to the repository root (default `.`). |
| `python` | `prepare`, `respond` | Interpreter for the repo's tests (default `<working-directory>/.venv`). |
| `pass-env` | `prepare`, `respond` | Space-separated names of environment variables the repo's tests need. |
| `github-token` | all | Read-only in `prepare`/`respond`, the write token in `publish` (default `github.token`). See [SECURITY.md](../SECURITY.md). |
| `model-env` | `prepare`, `respond` | Model keys, one `NAME=value` per line (below). `publish` and `detect` refuse any. |
| `analysis` | `prepare` | `full` (default): your Analyst model, if you set one, also looks for affected calls. `static`: only the deterministic analysis does; the Planner, Fixer and Critic still use their models. |

`command: detect` sets two outputs, each a JSON array of bundled manifest ids (`[]` if none):

- `manifests`: every id to run;
- `static`: those of them to run with `analysis: static` (see
  [Releases your version is already past](#releases-your-version-is-already-past) and
  [When your code names no GitHub version](#when-your-code-names-no-github-version)).

## Let apimend pick the manifest

`apimend registry detect` finds the API version your code pins for each provider and names the
bundled release that comes next, so you don't have to pick a manifest id:

```text
$ apimend registry detect examples/sample-repo
acmepay: pinned to 2026-05-01 at acme_shop/acmepay.py:7
  next release: acmepay/acmepay-2026-11-01
```

With `--check` it also scans your code for
[releases your version is already past](#releases-your-version-is-already-past), and for the one
after GitHub's default version [when your code names none](#when-your-code-names-no-github-version).
The Action always uses `--check` ([below](#pick-the-manifest-in-the-action)).

It reads your Python files with Python's own parser and never runs them, so a version in a
comment or a docstring is not a pin. It reads the files `scan` reads (it skips virtualenvs,
hidden directories, `build`, `dist`, `node_modules` and `site-packages`). A pin is:

- a string sent under the provider's version header (`Stripe-Version`, `X-GitHub-Api-Version`,
  and the AcmePay sample's `Acme-Version`), in a dict (`headers={"Stripe-Version": ...}`) or a
  store (`session.headers["Stripe-Version"] = ...`);
- for Stripe, also `stripe.api_version = ...`, a `stripe_version=...` argument and a
  `"stripe_version"` key (`options={"stripe_version": ...}`);
- written as a string in place, or as a module constant of the same file
  (`STRIPE_VERSION = "2026-02-25.clover"`). A constant imported from another module, an
  f-string or a function argument is not read.

If the code sets no Stripe version, stripe-python sends the one its release pins. `detect` then
reads that release and looks up the API version in a table apimend bundles. It reads:

- `uv.lock`, `poetry.lock` and `Pipfile.lock`;
- `stripe==X` in `pyproject.toml`, under `[project]` (`dependencies` and
  `optional-dependencies`) or `[dependency-groups]`;
- a `stripe==X` line in `requirements*.txt`, or in any `.txt` file directly inside a
  `requirements` directory.

```text
stripe: 2026-02-25.clover, pinned by SDK stripe 14.4.1 (uv.lock:361); the code sets none
  next release: stripe/stripe-2026-03-25.dahlia
```

It chooses nothing, and says why, when the code sets a version it can't read (such as
`stripe.api_version = settings.STRIPE_VERSION`), when these files lead to different API versions,
and for a pre-release, a release before 6.0.0 (those use your account's default version) or one
newer than the table. A range such as `stripe>=12` is not read. Neither is a stripe-python that
the project installs from git, a path or a URL, or one that no Python file imports.

If these files disagree and you name the manifest yourself in the Action or `apimend run`, the
release becomes an issue that names both places and says to set `stripe.api_version` by hand:
apimend can't tell which version your code sends. A local `fix` doesn't warn about it, so run
`detect` first.

From the pin it chooses at most one next release per provider:

- the bundled release whose `from_version` is the pin, or that lists the pin in its `also_from`.
  For Stripe, those are the earlier versions of the same named release, between which Stripe
  makes no breaking changes: every version from `2025-09-30.clover` to `2026-02-25.clover` gets
  `stripe/stripe-2026-03-25.dahlia`;
- several versions pinned: each is listed with its `file:line`, and the oldest counts;
- no such release: nothing, with the reason. apimend never skips ahead across a gap: a
  repository on `2025-02-24.acacia` gets nothing, because no bundled release covers what
  Stripe broke in `2025-03-31.basil`. Once you have moved to a `basil` version yourself, `detect`
  goes on from there;
- on the newest bundled version, or a later one: nothing, since no later release is bundled;
- nothing pinned for a provider: nothing for it, unless the provider documents the version it
  then uses, as GitHub does (next section). OpenAI's API has no version to pin, so it is never
  detected.

One next release per run, like Dependabot's one bump at a time: once the pin in your code moves
to that release's `to_version`, the next run picks the release after it. `--json` prints only the
ids, such as `["acmepay/acmepay-2026-11-01"]`, or `[]`.

### When your code names no GitHub version

GitHub treats a request with no `X-GitHub-Api-Version` header as
[`2022-11-28`](https://docs.github.com/en/rest/about-the-rest-api/api-versions). When your code
calls `api.github.com` with `requests` or `httpx` and never names that header, `detect` takes that
version:

```text
$ apimend registry detect . --check
github: 2022-11-28, GitHub's default; the code sends no X-GitHub-Api-Version (bot.py:4)
  next release: github/github-2026-03-10
  affects your code: github/github-2026-03-10 (1 call site)
```

That is weaker evidence than a version in your code, so `detect` picks the release only with
`--check`, and only when the scan finds an affected call. It assumes nothing when:

- a string in any of your Python files is the header's name, even if apimend can't read the
  version sent with it;
- every call goes to `/graphql` or to another host (GitHub Enterprise Server, say), or is one the
  scan can't follow: a client with a `base_url`, a session kept on `self`, or PyGithub.

For the same reason, "the scan found no call it affects" is no proof that none is. Run
`apimend scan . --manifest github/github-2026-03-10 --model <provider:model>` once to look for
the calls only a model can find.

The PR is at most a draft, whatever your `autonomy`: the fix is checked against the new version,
which your code doesn't ask for yet. The PR says what to do: "your code sends no
X-GitHub-Api-Version, so GitHub uses 2022-11-28: send 2026-03-10 when you merge this". An issue,
and the report of a local `fix`, say the same in their notes. apimend doesn't add the header for
you, and it can't see one that is set outside the Python files it reads: in a config file, a proxy
or a package outside this folder. Nothing is assumed for Stripe, whose default depends on your
account.

### Releases your version is already past

Your version can move without your code. Upgrading stripe-python (a Dependabot PR, say) changes
the API version it sends, but not the parameters you pass. `detect` lists the bundled releases that
end at your version or before it, and `--check` tells you which of them may still affect your code:

```text
$ apimend registry detect . --check
stripe: 2026-11-18.endive, pinned by SDK stripe 17.1.0 (requirements.txt:100); the code sets none
  no next release: no later stripe release is bundled: the newest goes to 2026-09-30.endive
  already past: stripe/stripe-2025-09-30.clover, stripe/stripe-2026-03-25.dahlia, stripe/stripe-2026-09-30.endive
  affects your code: stripe/stripe-2026-09-30.endive (1 call site)
```

`--check` runs the same deterministic scan as `apimend scan --static` for each of those releases,
and drops one where only the version bump has something to do. It downloads their OpenAPI specs
(cached afterwards) and uses no model. Each Stripe release took 20 to 45 seconds on a repository
with 1,300 Python files. Without `--check`, `detect` never uses the network. With `--json`, the ids
of the releases that affect your code come before the provider's next one. If a release can't be checked (its spec
can't be downloaded, say), `detect` warns, says `not checked` for it and still prints the rest.

`fix` and the Action then work as for any release, except that no version moves: the PR is titled
`fix(stripe): update code for API 2026-09-30.endive` and says which version your code already
sends. Four limits:

- A call that is already right can still be listed. The scan sees that you send `ui_mode`, or read a
  promotion code, not whether you use the new value or field. If no fix is needed you get an issue
  that says your code may be right already: check the calls it lists, and close it if they are. A
  closed issue isn't opened again.
- Two past releases can change the same call. Each is fixed and checked on its own, so when one
  removed a value the call still sends, the check of the other fails and it becomes an issue. That
  issue isn't retried once the first PR is merged: run
  `apimend fix . --local --manifest <id>` yourself then.
- A call only a model can find is not found here. Run
  `apimend scan . --manifest <id> --model <provider:model>` once for a release you are past, to
  look for those.
- The fix is checked against the spec of that release, not of the later version you send. If your
  code needs a field that only the later version has, the check fails and you get an issue, not a PR.

### What the PR does to your version

When your code sends a version the release can start from, the migration PR also changes it to the
release's `to_version` (for `github/github-2026-03-10`, `X-GitHub-Api-Version: 2026-03-10`), so
once it merges `detect` picks the next release. No version moves for a release you are already past,
or when your code names no GitHub version.

The PR moves every version the release can start from, so two files on two different `clover`
versions both end on `2026-03-25.dahlia`, test files included. A PR may hold only that bump, when
the rest of the release needs nothing in your code. While other changes of the release are not
fixed (sent to an issue, or an earlier apimend PR not merged), the PR is a draft that names them:
merge it after them.

This works for stripe-python too, wherever the code sets the version itself. The PR is a draft in
two more cases: no test request sends the new version (the tests mock the SDK), or a call the
release may break looks made on a `StripeClient` the scan can't follow, such as one passed in as a
parameter or imported from another module. The same goes for a call on a Stripe object the scan
can't follow, such as `intent.confirm(payment_method_types=[...])`, when it names the field that
changes, or on an `intent.save()` after the code sets that field on `intent`. The PR lists those
calls: check them before you merge. Calls on a client created in the same module or class, or on an
object a Stripe call returned in the same function or module, are scanned like any other.

For any provider, the PR is also a draft when you use a model and its check of another change of
the release didn't finish, because the service was down or the run's money or time for models ran
out. The PR names those changes: check your code for them before you merge, since once the pin moves
past the release, `detect` finds only the calls the deterministic scan can.

**When the code sets no Stripe version**, the PR adds one: `stripe.api_version = "..."` after each
`stripe.api_key = ...`, and `stripe_version="..."` on each `StripeClient(...)`. From then on,
upgrading stripe-python no longer changes the API version your code uses: apimend or you move it.
If the code has neither (the key is passed on each call, say), there is nowhere safe to add it, so
the release gets an issue that names the line to write, not a PR.

### Pick the manifest in the Action

Copy
[`examples/workflows/apimend-auto.yml`](../examples/workflows/apimend-auto.yml) instead of
`apimend.yml`. A `detect` job (`contents: read`, no model keys) runs `registry detect --check` and
sets the `manifests` and `static` outputs, and `prepare` and `publish` run once per id through a
matrix, with the same permissions as in [Two jobs](#two-jobs). When `detect` finds nothing, both are
skipped.

- `prepare` runs the ids in `static` with `analysis: static`. You never stop being past a release,
  so with `full` your Analyst model would be asked about its other changes every day. With `static`,
  a run calls no model once every finding has a PR or an issue, except once after you close a PR
  with a comment, to learn from it.
- Legs run one at a time (`max-parallel: 1`). Each `publish` leg saves to the same
  `apimend/state` memory branch and may create or update the same digest issue, so two at
  once could conflict or open two digest issues. `prepare` legs share the model keys.
- Each leg names its plan after its manifest through `plan-name`; `prepare` and `publish`
  give the same value.
- `fail-fast: false` lets the other `prepare` legs finish when one fails, but GitHub skips the
  whole `publish` job when any job it needs failed. Fix the cause, then *Re-run all jobs*.

Not yet: moving a version through several releases in one run, and repositories in languages other
than Python.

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
  max_llm_cost_per_run: 2.0      # USD
  max_llm_minutes_per_run: 30    # minutes of waiting for model answers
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

**A slow model.** `max_llm_minutes_per_run` is how long one run waits for model answers in all, for
every role together. It also stops a model that the cost limit can't, because its price isn't known.
Setup and your tests don't count, so a job can take longer than this. When the time is up, apimend
asks no model again and finishes with what it has: fixes that need no model still ship, and changes
that need one become an issue. A PR that moves a version is then a draft that names the changes the
model didn't finish checking; any other PR lists them under Notes. If this happens often, raise the
limit or choose a faster model. That helps later changes only: apimend doesn't try a change again
once it has an issue or a PR, even a closed one, so fix those by hand. apimend before 0.6.1 refuses
a config that has this key.

A local `fix` says how many changes the model didn't finish checking, whatever stopped it: the time,
the cost limit or an error. If it found nothing to fix either, it says "Not fixed" and exits with 1,
because a call may be missing.

To see where a run is, look for `model.asked` in the Action's log: there is one line each time a
role starts on a change, with the minutes left. Locally, `apimend --log-level info fix …` prints the
same lines.

Unknown keys are refused. With `tests.paths` or `tests.args` set, the report's `tests` line names
them, so a reviewer can see what ran. A narrow selection can't pass an HTTP fix on its own: a
rewritten call site that no test request came from fails the contract check. Mocked SDK calls
have no such check, so pick tests that exercise the code you expect apimend to change. The routing decision is the most conservative of the change's
`fixability`, the manifest's trust tier, the verification result and `autonomy`.
