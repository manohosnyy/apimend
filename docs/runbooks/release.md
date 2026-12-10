# Release runbook

Releases are tag-driven: pushing `vX.Y.Z` runs `.github/workflows/release.yml`, which checks the tag
against the package version, builds and smoke-tests the wheel, publishes to PyPI through Trusted
Publishing (after approval of the `pypi` environment) and drafts a GitHub release.

## One-time setup

1. On PyPI, add a pending trusted publisher: project `apimend`, owner `manohosnyy`, repository
   `apimend`, workflow `release.yml`, environment `pypi`.
2. In the GitHub repository settings, create an environment named `pypi` and add the owner as a
   required reviewer. Restrict the environment's deployment branches and tags to `v*`.
3. Turn on 2FA for the PyPI and GitHub accounts, and accept the GitHub Marketplace Developer
   Agreement.

## Each release

1. Run `uv version X.Y.Z`, which updates `pyproject.toml` and re-locks `uv.lock` (CI runs
   `uv sync --locked`, so a stale lock fails). Date the `CHANGELOG.md` entry (replace
   `unreleased`), and commit `pyproject.toml`, `uv.lock` and `CHANGELOG.md` together.
2. Bump the `manohosnyy/apimend@vX.Y.Z` pins in `examples/workflows/*.yml` (and the README) to the
   new tag, in the same commit.
3. Tag and push:

   ```bash
   git tag vX.Y.Z && git push origin vX.Y.Z
   ```

4. When the `Release` workflow reaches `publish`, approve the `pypi` environment.
5. Open the draft release the workflow created, tick "Publish this Action to the GitHub
   Marketplace", pick the categories (primary "Dependency management", secondary "Code quality"),
   and publish.

## Check

- `uvx apimend@X.Y.Z --version` prints the new version.
- The Marketplace page shows the new version.
