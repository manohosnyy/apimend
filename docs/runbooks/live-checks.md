# Live checks

Checks that need a real workflow run or a real repository, done by hand. The first two use the demo repo.

## Collaborator permission with the default token

`apimend respond` asks `GET /repos/{repo}/collaborators/{login}/permission` through `GitHubClient.has_write_access`. It fails closed, so if the default `github-token` can't read it, every comment is ignored. It can: verified live on 2026-12-06 (see Results).

1. In `manohosnyy/apimend-demo`, copy `examples/workflows/apimend-respond.yml` into `.github/workflows/` with the default `github-token`.
2. As a collaborator with write access, comment `/apimend fix re-run` on an open apimend PR. Expected: a reply, and no `github.permission_unknown` warning in the run log.
3. As a read-only collaborator, if one is available, comment the same. Expected: the comment is ignored with "the commenter has no write access".
4. If step 2 logs `github.permission_unknown` with a 403, the default token can't read permissions. Record it below and in the design-doc §13 "Live permission check (S8)" row. The fix is then a follow-up for the owner to decide: give the workflow a token that can, or use a different check.

## Outcome learning with the default token

Outcome learning in a scheduled run reads only comments from writers, with the same check. When a commenter's permission can't be read, the closed PR's outcome is left pending (not recorded) with the run note "memory: could not check commenter permissions for #N; outcome left for a later run", and a later run tries again.

1. In `manohosnyy/apimend-demo`, as a collaborator with write access, comment a reason on an open apimend PR (for example "We are moving off this provider"), then close the PR.
2. Run apimend on its schedule (or trigger the scheduled workflow by hand) with an LLM configured for the `liaison` role.
3. Expected: the closed PR's meta block (or `memory.json` on `apimend/state`) records an outcome with a `reason`, and the run summary has no "could not check commenter permissions" note.
4. If the note appears, or the log has `memory.permission_unknown`, the default token can't read permissions here either: record it below with the step 4 result above.

## Releases a repo is already past

`registry detect --check` on a real repository whose stripe-python moved ahead of its code. Its scans download the pinned Stripe specs, so no unit test runs them.

1. Clone `DRYTRIX/TimeTracker` outside this repo and check out `894aa9b5`. Only read it: never install or run its code.
2. Run `uv run apimend registry detect <clone> --check --json`. Expected: `["stripe/stripe-2026-09-30.endive"]`.
3. Run it again without `--json`. Expected: three releases under `already past`, and one call site for endive. The repo also calls `GET https://api.github.com/user` with no version header, so `github` is on `GitHub's default`, and for its next release `the scan found no call it affects`.

## Results

**2026-12-06, collaborator permission with the default token: passes.** A throwaway workflow in `manohosnyy/apimend-demo` (private), with the same `permissions:` block as `examples/workflows/apimend.yml` and `apimend-respond.yml` (`contents`, `pull-requests` and `issues: write`), called the endpoint with `${{ github.token }}` and printed only the HTTP status and the `permission` field:

| Login | Status | `permission` | `has_write_access` |
|---|---|---|---|
| the repo owner | 200 | `admin` | True |
| `octocat` (not a collaborator) | 200 | `none` | False |

So the default token can read permissions: `respond` acts on writers' comments and outcome learning records outcomes, with no `github.permission_unknown` warning. A non-collaborator gets a definite `none`, not an error, so their comments are dropped rather than left pending. The probe ran on a `push` event; `issue_comment` and scheduled runs in the same repo get the same token and the same permissions. The workflow's branch was deleted afterwards.

The end-to-end steps above (a real `/apimend fix` comment and a closed PR with a reason) still make a good demo, but they no longer gate anything.

**2026-12-22, releases a repo is already past: passes.** On TimeTracker at `894aa9b5`, `detect --check --json` printed `["stripe/stripe-2026-09-30.endive"]`, and the text report `affects your code: stripe/stripe-2026-09-30.endive (1 call site)` with the clover and dahlia releases only under `already past`. The three scans took 70 seconds together, with the specs already downloaded. The Action's `entrypoint.sh`, run by hand with `INPUT_COMMAND=detect` on `tests/fixtures/repos/stripe_past`, printed that id in both `manifests` and `static`. No past release has gone through the workflow on GitHub yet; the run of 2026-12-23 below used the same `static` path for a release after GitHub's default version.

**2026-12-22, a repo that sends GitHub no version: passes.** On the same TimeTracker commit, `detect --check` printed `github: 2022-11-28, GitHub's default; the code sends no X-GitHub-Api-Version (app/integrations/github.py:83)` and `the scan found no call it affects`, and the picked ids stayed the same. A one-file repo that posts an issue with `assignee` got `["github/github-2026-03-10"]`, and `[]` once it sent only `title`, both with GitHub's pinned spec.

**2026-12-23, the auto workflow on a repo that sends GitHub no version: passes.** `manohosnyy/apimend-demo-shop` (public) got a module that posts an issue with `assignee` and no version header, and `apimend-auto.yml` pinned to the 0.6.0 release candidate, `39be7ef` (the commit `v0.6.0` tags). It has no model configured. One manual run on `main` ([51396026056](https://github.com/manohosnyy/apimend-demo-shop/actions/runs/51396026056)) passed all three jobs in 80 seconds: `detect` listed `github/github-2026-03-10` under `affects your code`, `prepare` ran it with `analysis: static`, and `publish` opened one issue ([#6](https://github.com/manohosnyy/apimend-demo-shop/issues/6)) naming `acme_shop/support.py:14`, with the note that the code sends no version. It opened no PR.

The shop's workflow differs from the example in one way: `prepare` and `publish` run the `static` ids, not all of `manifests`. The shop also pins AcmePay `2026-05-01`, so `detect` picks the bundled AcmePay sample, which pins no spec: its `prepare` leg would fail, and GitHub would skip `publish` for every release. So this run doesn't cover the `manifests` matrix.

**2026-12-24, the time limit for model work: not reached live.** `manohosnyy/apimend-demo` (private) pinned `apimend-auto.yml` to `c9c233c`, the merge of the time limit, and kept the default of 30 minutes. One manual run on `main` ended in two minutes, because NVIDIA answered all 17 requests to `nemotron-3-ultra-550b-a55b` with HTTP 404. NVIDIA still listed the model, and 0.6.0 and `c9c233c` send the same request (checked against a local server). What the run did show:

- `prepare` logged one `model.asked` line for each of the 17 changes, with the minutes left.
- `publish` opened a draft PR that names the 17 changes under Routing as not checked by the model.
- The bump works for a repo that isn't on the version a release starts from: `billing/payments.py` went from `2026-03-25.dahlia` to `2026-09-30.endive`, a release that starts from `2026-08-26.dahlia`.

The limit itself was then tested on a copy of that repo with `apimend fix --local`, against a local server that took 4 seconds for each answer, with `max_llm_minutes_per_run: 0.25`. The fourth request was cut 15 seconds after the first began and no other was sent. The command exited 0 with the bump on its branch, and the report lists the 14 changes left unchecked. Still untested: 30 minutes of waiting for a real slow model.
