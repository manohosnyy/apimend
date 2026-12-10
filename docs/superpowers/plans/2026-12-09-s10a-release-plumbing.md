# S10 PR 1: Release plumbing Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** apimend can be released: a versioned JSON Schema for manifests, `--manifest` accepting a bundled registry id, the Action at the repository root (a GitHub Marketplace requirement), and a tag-triggered PyPI release through trusted publishing. Nothing is published by this PR; the owner publishes by following the release runbook.

**Architecture:**
- `registry/json_schema.py` exports `Manifest`'s JSON Schema; the checked-in `schemas/manifest-0.3.json` is pinned to it by a drift test.
- `registry/loader.py` gains registry-id lookup (`resolve_manifest`). Every CLI command that takes `--manifest` resolves it first, so the Action gets ids for free.
- `action.yml` moves to the repo root. `action/entrypoint.sh` stays and takes the project from `$GITHUB_ACTION_PATH`.
- `.github/workflows/release.yml` builds on a `v*` tag, checks the tag against the version, publishes with `uv publish` (trusted publishing) and drafts a GitHub release. The owner ticks "Publish this Action to the GitHub Marketplace" on that release.

**Tech Stack:** Python 3.11+, Pydantic v2 (`model_json_schema`), typer, uv 0.10 (`uv build`, `uv version`, `uv publish`), GitHub Actions, pytest; `jsonschema` (already installed through `openapi-core`) in tests only.

**Spec:**
- `IMPLEMENTATION_PLAN.md` S10, task "Release: PyPI package, GitHub Marketplace Action, versioned JSON Schema for manifests";
- `docs/manifest-spec.md` §9 ("JSON Schema exported for non-Python tooling and editor autocomplete");
- `docs/design-doc.md` §7 (layout), §13 (decisions log);
- GitHub's Marketplace rules (checked 2026-12-09): public repo, exactly one `action.yml` at the root, a unique `name`, 2FA and the Marketplace Developer Agreement for the publishing account. Workflow files in the repo are allowed.

## Global Constraints

- **No new runtime dependency.** `jsonschema` is used only in tests (it is already in the lock through `openapi-core`).
- **Version.** `0.1.0`; classifier `Development Status :: 3 - Alpha`.
- **Schema file.** `schemas/manifest-0.3.json`, `$schema` `https://json-schema.org/draft/2020-12/schema`, `$id` `https://raw.githubusercontent.com/manohosnyy/apimend/main/schemas/manifest-0.3.json`. `0.3` is the manifest format's minor version (`Manifest.manifest` matches `^0\.3\.\d+$`). Written as `json.dumps(schema, indent=2) + "\n"`.
- **Registry id.** `<provider>/<file stem>`, such as `github/github-2026-03-10` or `stripe/stripe-2026-09-30.endive`. It only ever maps to a file inside the installed package (a dict lookup, never a path join on user input).
- **Pins.** Every `uses:` in a new or changed workflow or action is pinned to a 40-hex commit SHA with a version comment:
  - `actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1`;
  - `astral-sh/setup-uv@d0cc045d04ccac9d8b7881df0226f9e82c39688e # v6.8.0`;
  - `actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2`;
  - `actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2`.
- **Marketplace metadata.** `name: apimend`. `description` is one line of at most 125 characters.
- **Repo rules.**
  - pyright strict, ruff check and ruff format pass.
  - Conventional Commits; each message ends with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
  - No `shell=True`; no subprocess outside `tools/sandbox.py`.

## Review Focus

1. **A typo'd manifest path.** `--manifest apimend/acme.yml` (the file is `.yaml`) must say that there is no such file and no registry manifest with that id, and list the known ids. It must not just say "unknown id" or fail with a typer `exists` error. Pinned in Task 2 (`test_resolve_manifest_unknown_names_both_readings`).
2. **A file that shadows an id.** If `github/github-2026-03-10` exists as a file in the current directory, the file wins: the user's own manifest always beats the bundled one. Pinned in Task 2 (`test_resolve_manifest_prefers_existing_file`).
3. **A release tag that doesn't match the version.** Pushing `v0.1.1` while `pyproject.toml` says `0.1.0` must fail before anything is uploaded. Pinned in Task 4 (`test_release_checks_tag_against_version_before_publishing`).
4. **A wheel without its data files.** `pip install apimend` must still have the registry manifests, `kinds.yaml` and the prompts, and must not ship `.DS_Store`. The CI `package` job installs the built wheel in isolation and runs `apimend registry list`, which must show `github/github-2026-03-10`. Pinned in Task 4.
5. **Schema drift.** A later change to `registry/schema.py` that isn't re-exported must fail CI, with the command that fixes it in the failure message. Pinned in Task 1 (`test_checked_in_schema_is_current`).

---

### Task 1: Versioned manifest JSON Schema

**Files:**
- Create: `src/apimend/registry/json_schema.py`
- Create: `schemas/manifest-0.3.json` (generated, never hand-edited)
- Modify: `src/apimend/cli.py` (new `registry schema` command)
- Test: `tests/registry/test_json_schema.py`, `tests/test_registry_cli.py`

**Interfaces:**
- Produces:
  - `SCHEMA_VERSION: Final = "0.3"`;
  - `SCHEMA_ID: Final = "https://raw.githubusercontent.com/manohosnyy/apimend/main/schemas/manifest-0.3.json"`;
  - `manifest_json_schema() -> dict[str, Any]`;
  - `schema_text() -> str` (the exact file content).
- CLI: `apimend registry schema [--out PATH]` prints `schema_text()` to stdout, or writes it to `PATH` and echoes the path.

- [ ] **Step 1: Write the failing tests** in `tests/registry/test_json_schema.py`:
  - `test_checked_in_schema_is_current`: `(ROOT / "schemas/manifest-0.3.json").read_text() == schema_text()`. The assert message is `"schemas/manifest-0.3.json is stale: run uv run apimend registry schema --out schemas/manifest-0.3.json"`.
  - `test_schema_header`: `$schema` is draft 2020-12, `$id == SCHEMA_ID`, `title == "apimend migration manifest"`.
  - `test_schema_version_matches_manifest_format`: `manifest_json_schema()["properties"]["manifest"]["pattern"].startswith(r"^0\.3\.")` and `SCHEMA_VERSION == "0.3"`.
  - `test_every_registry_manifest_validates` (parametrized over `registry_manifests()`): `jsonschema.Draft202012Validator(manifest_json_schema()).iter_errors(yaml.safe_load(path.read_text()))` yields nothing.
  - `test_schema_rejects_what_the_model_rejects`: take the GitHub registry manifest's dict and check that each mutation gives at least one validator error:
    - an extra top-level key `surprise: 1`;
    - `manifest: "0.4.0"`;
    - deleting `release`.

  The Pydantic model must reject each of the same three (sanity check, `pytest.raises(ValidationError)`).

  In `tests/test_registry_cli.py`:
  - `test_registry_schema_prints_schema`: exit 0 and stdout equal to `schema_text()`.
  - `test_registry_schema_out_writes_file(tmp_path)`.

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/registry/test_json_schema.py tests/test_registry_cli.py -k schema -v`
Expected: FAIL with `ModuleNotFoundError: apimend.registry.json_schema`.

- [ ] **Step 3: Implement `json_schema.py`**
  - Build from `Manifest.model_json_schema(by_alias=True, mode="validation")`.
  - Put `$schema`, `$id` and `title` first, then the generated keys.
  - `schema_text()` is `json.dumps(schema, indent=2, ensure_ascii=False) + "\n"`.
  - If `Draft202012Validator` disagrees with the model on the registry manifests (for example a field whose alias isn't applied), fix it in the export (`by_alias`, a `json_schema_extra`), not by loosening the test.
  - Add the `registry schema` command next to `registry check` in `cli.py`.
  - Generate the file: `uv run apimend registry schema --out schemas/manifest-0.3.json`.

- [ ] **Step 4: Run the tests to see them pass**

Run: `uv run pytest tests/registry/test_json_schema.py tests/test_registry_cli.py -v`
Expected: PASS.

- [ ] **Step 5: Docs.**
  - Manifest spec §9: replace "JSON Schema exported for non-Python tooling and editor autocomplete" with the file path and `$id`, plus one line for editors: `# yaml-language-server: $schema=https://raw.githubusercontent.com/manohosnyy/apimend/main/schemas/manifest-0.3.json`.
  - Design doc §13: add a row "Manifest JSON Schema (S10)": one file per format minor version, generated from the Pydantic model, a drift test, and the model plus `registry check` remain the authority (the schema can't express the model validators or §9).

- [ ] **Step 6: Commit**

```bash
git add src/apimend/registry/json_schema.py schemas/ src/apimend/cli.py tests/registry/test_json_schema.py tests/test_registry_cli.py docs/
git commit -m "feat(registry): export a versioned JSON Schema for manifests"
```

---

### Task 2: `--manifest` takes a registry id; `apimend registry list`

**Files:**
- Modify: `src/apimend/registry/loader.py`
- Modify: `src/apimend/registry/ci.py` (`registry_manifests` moves to `loader.py`; `ci.py` imports it from there)
- Modify: `src/apimend/cli.py` (`ManifestOpt`, the four `load_manifest(manifest)` calls, new `registry list`)
- Test: `tests/registry/test_loader.py` (new), `tests/test_registry_cli.py`, `tests/test_cli.py`

**Interfaces:**
- Produces (in `apimend.registry.loader`):
  - `registry_manifests() -> list[Path]` (moved unchanged);
  - `registry_ids() -> dict[str, Path]`: id → packaged file, id = `f"{path.parent.name}/{path.stem}"`;
  - `resolve_manifest(value: str, *, cwd: Path | None = None) -> Path`.
- `ManifestOpt` becomes `str`, with no typer `exists=` check. Its help is `"Migration manifest: a YAML file, or a registry id such as github/github-2026-03-10 (see apimend registry list)."`
- CLI: `apimend registry list` prints one line per bundled manifest, sorted by id:
  `<id>  <from_version> -> <to_version>  <provenance>  <N> changes`

- [ ] **Step 1: Write the failing tests**
  - `test_registry_ids_cover_bundled_providers`: the ids include `github/github-2026-03-10`, `stripe/stripe-2026-09-30.endive`, `openai/openai-2026-12-01` and `acmepay/acmepay-2026-11-01`. Every value is a file under the package's `registry/providers`.
  - `test_resolve_manifest_returns_existing_file(tmp_path)`: a file given by relative path (with `cwd=tmp_path`) resolves to its absolute path.
  - `test_resolve_manifest_prefers_existing_file(tmp_path)`: create `tmp_path/"github"/"github-2026-03-10"` as a file. `resolve_manifest("github/github-2026-03-10", cwd=tmp_path)` returns that file, not the packaged one.
  - `test_resolve_manifest_registry_id`: `resolve_manifest("github/github-2026-03-10")` equals `registry_ids()["github/github-2026-03-10"]`.
  - `test_resolve_manifest_unknown_names_both_readings`:
    - `pytest.raises(ManifestError)` on `"apimend/acme.yml"`;
    - the message contains `no manifest file apimend/acme.yml`, `no registry manifest with that id` and `github/github-2026-03-10`.
  - `test_resolve_manifest_directory_is_not_a_file(tmp_path)`: a directory given by path raises `ManifestError` (the old typer check refused directories too).
  - `test_resolve_manifest_traversal_id_is_unknown`: `"../../etc/passwd"` and `"github/../github/github-2026-03-10"` raise `ManifestError` (ids are dict keys; nothing is joined).
  - CLI, in `tests/test_cli.py`: `test_scan_accepts_registry_id`:
    - runs `scan examples/sample-repo --manifest acmepay/acmepay-2026-11-01 --spec tests/fixtures/acmepay/openapi-2026-05-01.json`;
    - expects the same exit code and site count as the existing path-based scan test.
  - CLI, in `tests/test_cli.py`: `test_scan_unknown_manifest_is_a_user_error`: exit code 1 (`_user_errors()` turns every `ApimendError` into exit 1) and the message above on stderr.
  - CLI, in `tests/test_registry_cli.py`: `test_registry_list`. Exit 0; one line per `registry_ids()` key, in sorted order. The GitHub line contains `github/github-2026-03-10`, `2022-11-28 -> 2026-03-10` and `community`.

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/registry/test_loader.py tests/test_cli.py tests/test_registry_cli.py -k "resolve or registry_ids or registry_id or unknown_manifest or registry_list" -v`
Expected: FAIL (`ImportError` for `resolve_manifest`).

- [ ] **Step 3: Implement.**
  - `resolve_manifest`:
    - the candidate is `(cwd or Path.cwd()) / value`; a file wins (resolved);
    - else an existing non-file is a `ManifestError` (`"manifest {value} is not a file"`);
    - else an id in `registry_ids()` wins;
    - else raise `ManifestError(f"no manifest file {value} and no registry manifest with that id; known ids: {', '.join(sorted(ids))}")`.
  - In `cli.py`, each command does `load_manifest(resolve_manifest(manifest))` inside its existing `_user_errors()` block, so the error is printed the same way as other manifest errors.

- [ ] **Step 4: Run the full CLI and registry tests**

Run: `uv run pytest tests/registry tests/test_cli.py tests/test_registry_cli.py tests/test_run_cli.py tests/test_respond_cli.py -q`
Expected: PASS.

- [ ] **Step 5: Docs.**
  - Design doc §13: a row "Registry ids for `--manifest` (S10)", covering the file-wins rule, ids being dict keys only and `registry list`.
  - README: in the scan/fix examples, keep the file paths, and add one line saying any `--manifest` also takes a registry id (`apimend registry list`).

- [ ] **Step 6: Commit**

```bash
git add src/apimend/registry/loader.py src/apimend/registry/ci.py src/apimend/cli.py tests/ README.md docs/design-doc.md
git commit -m "feat(cli): --manifest accepts a bundled registry id; add registry list"
```

---

### Task 3: The Action moves to the repository root

**Files:**
- Move: `action/action.yml` → `action.yml` (`git mv`)
- Modify: `action.yml` (the entrypoint path and a one-line description)
- Modify: `action/entrypoint.sh` (`--project "$GITHUB_ACTION_PATH"`)
- Modify: `examples/workflows/apimend.yml`, `examples/workflows/apimend-respond.yml`, `README.md`
- Test: `tests/test_action.py`

**Interfaces:**
- Users write `uses: manohosnyy/apimend@<tag or sha>`. The inputs are unchanged.
- Old SHA pins to `manohosnyy/apimend/action@<sha>` keep working, since the file exists at those commits. `action/action.yml@main` stops existing, which is fine pre-release. Record that in `CHANGELOG.md` (Task 4).

- [ ] **Step 1: Update the tests first.**
  - In `tests/test_action.py`, add `ACTION = ROOT / "action.yml"`. Every `ACTION_DIR / "action.yml"` read becomes `ACTION`. `_run_entrypoint` sets `GITHUB_ACTION_PATH` to `str(ROOT)`.
  - `test_entrypoint_builds_the_expected_argv` expects `"--project", str(ROOT)`.
  - Add:
    - `test_action_metadata_meets_marketplace_rules`:
      - `ACTION.exists()` and `not (ROOT / "action" / "action.yml").exists()`;
      - no `action.yaml` at the root;
      - `name == "apimend"`;
      - `description` is a single line of at most 125 characters;
      - `branding` has `icon` and `color`.
    - `test_action_runs_the_entrypoint_from_its_own_path`: the `apimend run` step's `run` is exactly `'"$GITHUB_ACTION_PATH/action/entrypoint.sh"'`.
  - The example-workflow assertion becomes: some step's `uses` matches `^manohosnyy/apimend@v\d+\.\d+\.\d+$`.
  - In `test_third_party_actions_are_pinned_to_commit_shas`, the exclusion becomes `not u.startswith("manohosnyy/apimend@")`. A release tag is allowed for apimend itself, and the README says to prefer a SHA.

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/test_action.py -v`
Expected: FAIL (no root `action.yml`).

- [ ] **Step 3: Implement.**
  - `git mv action/action.yml action.yml`.
  - Set `description: "Dependabot for APIs: fix code broken by an API change, verify it against the new OpenAPI spec, open a PR."`. If that is over 125 characters, shorten it.
  - Point the run step at `$GITHUB_ACTION_PATH/action/entrypoint.sh`.
  - In the entrypoint, `exec uv run --locked --project "$GITHUB_ACTION_PATH" apimend "${args[@]}"`.
  - Example workflows: `uses: manohosnyy/apimend@v0.1.0`, and replace the comment about `@main` with "pin a release tag, or better its commit SHA".
  - Change the `manifest` input's description to mention registry ids.
  - README: every `manohosnyy/apimend/action@...` becomes `manohosnyy/apimend@...`.

- [ ] **Step 4: Run the tests to see them pass**

Run: `uv run pytest tests/test_action.py tests/test_model_env.py -v`
Expected: PASS.

- [ ] **Step 5: Docs.**
  - Design doc §7: the layout shows `action.yml` at the root and `action/entrypoint.sh`.
  - Design doc §13: a row "Action at the repo root (S10)", noting that Marketplace requires it, that old SHA pins keep working, and that the entrypoint uses `$GITHUB_ACTION_PATH`.

- [ ] **Step 6: Commit**

```bash
git add -A action.yml action/ examples/workflows/ tests/test_action.py README.md docs/design-doc.md
git commit -m "feat(action): move the Action to the repository root for Marketplace"
```

---

### Task 4: Package metadata, CI package check and the release workflow

**Files:**
- Modify: `pyproject.toml`
- Create: `.github/workflows/release.yml`
- Modify: `.github/workflows/ci.yml` (new `package` job)
- Create: `CHANGELOG.md`
- Create: `docs/runbooks/release.md`
- Test: `tests/test_release.py` (new)

**Interfaces:**
- `pyproject.toml`:
  - `version = "0.1.0"`;
  - classifier `Development Status :: 3 - Alpha`, plus `Environment :: Console`, `Intended Audience :: Developers`, `Topic :: Software Development :: Quality Assurance`;
  - `keywords = ["api", "openapi", "migration", "dependabot", "codemod", "llm", "agents"]`;
  - `[project.urls]` with `Homepage`, `Repository` (`https://github.com/manohosnyy/apimend`), `Issues` and `Changelog`;
  - `[tool.uv.build-backend]` with `source-exclude = ["**/.DS_Store"]` and `wheel-exclude = ["**/.DS_Store"]`. Check the option names against `uv_build` 0.10's documentation. If they differ, use the documented ones.
- `release.yml`, triggered `on: push: tags: ["v*"]`, top-level `permissions: contents: read`, three jobs:
  1. `build`:
     - checkout, setup-uv;
     - a step named `Check the tag matches the version` that runs `test "v$(uv version --short)" = "$GITHUB_REF_NAME"`;
     - `uv build`;
     - a step named `Smoke-test the wheel` that runs `uv run --isolated --no-project --with dist/*.whl apimend registry list | grep -F github/github-2026-03-10`;
     - upload `dist/` as an artifact.
  2. `publish`: `needs: build`, `environment: pypi`, `permissions: id-token: write`; download the artifact, setup-uv, `uv publish --trusted-publishing always dist/*`.
  3. `github-release`: `needs: publish`, `permissions: contents: write`; `gh release create "$GITHUB_REF_NAME" --draft --verify-tag --generate-notes`, with `GH_TOKEN: ${{ github.token }}` in `env:`.
- `ci.yml`: a `package` job that runs `uv build` and the same smoke step.

- [ ] **Step 1: Write the failing tests** in `tests/test_release.py` (YAML-level, like `tests/test_action.py`):
  - `test_release_runs_only_on_version_tags`: the triggers are exactly `{"push": {"tags": ["v*"]}}`.
  - `test_release_checks_tag_against_version_before_publishing`:
    - the `build` job has the step `Check the tag matches the version`, ahead of `uv build`;
    - `publish.needs == "build"`;
    - `github-release.needs == "publish"`.
  - `test_release_permissions_are_per_job`:
    - top-level `permissions == {"contents": "read"}`;
    - only `publish` has `id-token: write`, and its `environment` is `pypi`;
    - only `github-release` has `contents: write`;
    - `build` adds no permissions.
  - `test_release_and_ci_actions_are_pinned`: every `uses:` in `release.yml` matches `_SHA_PIN` (reuse the regex; import it or redefine it).
  - `test_package_metadata`:
    - `tomllib` reads `pyproject.toml`;
    - `version` matches `^\d+\.\d+\.\d+$`;
    - the classifiers include `Development Status :: 3 - Alpha`;
    - `project.urls.Repository` is the repo URL.
  - `test_changelog_has_current_version`: `CHANGELOG.md` has a `## [<version>]` heading for the `pyproject` version.
  - `test_ci_has_package_smoke_job`: `ci.yml`'s jobs include `package`, whose steps run `uv build` and `apimend registry list`.

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/test_release.py -v`
Expected: FAIL (no `release.yml`).

- [ ] **Step 3: Implement** the files listed above.
  - `CHANGELOG.md` uses Keep a Changelog headings and has one `## [0.1.0] - unreleased` entry. It summarizes S0–S9 in about 10 bullets, plus "Breaking: the Action moved from `action/` to the repo root (`uses: manohosnyy/apimend@...`)".
  - `docs/runbooks/release.md` has three parts:
    - one-time setup:
      - add a PyPI pending trusted publisher (project `apimend`, owner `manohosnyy`, repo `apimend`, workflow `release.yml`, environment `pypi`);
      - create a GitHub environment `pypi` with the owner as required reviewer;
      - turn on 2FA and accept the Marketplace Developer Agreement;
    - each release:
      - bump `version`, date the CHANGELOG entry, commit, `git tag vX.Y.Z && git push origin vX.Y.Z`;
      - approve the `pypi` environment;
      - open the draft release, tick "Publish this Action to the GitHub Marketplace", pick the categories (primary "Dependency management", secondary "Code quality"), and publish;
    - check: `uvx apimend@X.Y.Z --version`, and the Marketplace page shows the version.

- [ ] **Step 4: Build locally and check the wheel**

Run: `uv build -o /private/tmp/claude-501/s/744549914855/scratchpad/dist-s10 && unzip -l /private/tmp/claude-501/s/744549914855/scratchpad/dist-s10/apimend-0.1.0-py3-none-any.whl | grep -c DS_Store`
Expected: `0`. Then:

Run: `uv run --isolated --no-project --with /private/tmp/claude-501/s/744549914855/scratchpad/dist-s10/apimend-0.1.0-py3-none-any.whl apimend registry list`
Expected: 5 lines, including `github/github-2026-03-10`.

- [ ] **Step 5: Run the tests to see them pass**

Run: `uv run pytest tests/test_release.py -v`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add pyproject.toml uv.lock .github/workflows/ CHANGELOG.md docs/runbooks/release.md tests/test_release.py
git commit -m "build: 0.1.0 metadata, a CI package check and a tag-triggered PyPI release"
```

---

### Task 5: Design doc version and the gate

**Files:**
- Modify: `docs/design-doc.md` (title `v0.19`, changelog line)
- Modify: `IMPLEMENTATION_PLAN.md` (S10: no box is ticked yet; under the Release task, add the sub-note "plumbing done in PR 1; publishing is the owner's per `docs/runbooks/release.md`")

- [ ] **Step 1: Docs.**
  - Bump the design doc to v0.19.
  - Add a changelog line: "S10 PR 1 (release plumbing): manifest JSON Schema, registry ids for `--manifest` and `registry list`, the Action at the repo root, the tag-triggered PyPI release with trusted publishing and a draft GitHub release (§7, §13)."

- [ ] **Step 2: The gate**

Run: `uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q`
Expected: all pass; pytest has no failures (baseline before this PR: 2125 passed).

- [ ] **Step 3: Commit**

```bash
git add docs/design-doc.md IMPLEMENTATION_PLAN.md
git commit -m "docs: design doc v0.19 for S10 release plumbing"
```
