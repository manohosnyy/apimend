# Live checks

Checks that need a real workflow run, so the owner does them by hand.

## Collaborator permission with the default token

`apimend respond` asks `GET /repos/{repo}/collaborators/{login}/permission` through `GitHubClient.has_write_access`. It fails closed, so if the default `github-token` can't read it, every comment is ignored. Whether it can is not yet verified live.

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

## Results

Not run yet.
