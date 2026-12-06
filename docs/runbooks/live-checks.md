# Live checks

Checks that need a real workflow run, so the owner does them by hand.

## Collaborator permission with the default token

`apimend respond` asks `GET /repos/{repo}/collaborators/{login}/permission` through `GitHubClient.has_write_access`. It fails closed, so if the default `github-token` can't read it, every comment is ignored. Whether it can is not yet verified live.

1. In `manohosnyy/apimend-demo`, copy `examples/workflows/apimend-respond.yml` into `.github/workflows/` with the default `github-token`.
2. As a collaborator with write access, comment `/apimend fix re-run` on an open apimend PR. Expected: a reply, and no `github.permission_unknown` warning in the run log.
3. As a read-only collaborator, if one is available, comment the same. Expected: the comment is ignored with "the commenter has no write access".
4. If step 2 logs `github.permission_unknown` with a 403, the default token can't read permissions. Record it below and in the design-doc §13 "Live permission check (S8)" row. The fix is then a follow-up for the owner to decide: give the workflow a token that can, or use a different check.

## Results

Not run yet.
