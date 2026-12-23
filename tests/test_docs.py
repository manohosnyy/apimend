"""Doc checks: what the user-facing docs can get wrong mechanically (links, ids, lists that
must match the code). Wording and accuracy beyond these are for review."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any, cast

import yaml

from apimend import cli
from apimend.registry.loader import load_manifest, registry_ids
from apimend.tools.sandbox import ENV_ALLOWLIST

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs/guide.md"
CONTRIBUTING = ROOT / "CONTRIBUTING.md"
ISSUE_FORMS = ROOT / ".github/ISSUE_TEMPLATE"
SECURITY = ROOT / "SECURITY.md"
README = ROOT / "README.md"
MODELS = ROOT / "docs/models.md"
DOCS: tuple[Path, ...] = (GUIDE, CONTRIBUTING, SECURITY, README, MODELS)

_LINK = re.compile(r"\]\(([^)\s]+)\)")


def _prose(path: Path) -> str:
    """The file's text with every run of whitespace as one space (wrapped lines joined)."""
    return " ".join(path.read_text(encoding="utf-8").split())


def _relative_links(path: Path) -> list[str]:
    """Markdown link targets in `path` that point into the repository (no scheme, not an
    in-page anchor), with any `#anchor` removed."""
    targets: list[str] = []
    for target in _LINK.findall(path.read_text(encoding="utf-8")):
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        targets.append(target.split("#", 1)[0])
    return targets


def test_relative_links_resolve() -> None:
    for doc in DOCS:
        for target in _relative_links(doc):
            assert (doc.parent / target).exists(), f"{doc.name}: {target}"


def _anchors(path: Path) -> set[str]:
    headings = re.findall(r"^#+ (.*)$", path.read_text(encoding="utf-8"), re.M)
    return {re.sub(r"[^\w\- ]", "", h.lower()).replace(" ", "-") for h in headings}


def test_readme_links_work_on_pypi() -> None:
    """PyPI shows the README as it is, where a relative link or image is broken. Links into
    this repository name `main`, and their file and heading exist."""
    assert _relative_links(README) == []
    own = re.compile(
        r"https://(?:github\.com/manohosnyy/apimend/blob"
        r"|raw\.githubusercontent\.com/manohosnyy/apimend)/main/(.+)"
    )
    found = [m[1] for t in _LINK.findall(README.read_text(encoding="utf-8")) if (m := own.match(t))]
    assert "docs/assets/demo.gif" in found
    for target in found:
        name, _, anchor = target.partition("#")
        assert (ROOT / name).exists(), target
        assert not anchor or anchor in _anchors(ROOT / name), target


def test_readme_quickstart_output_lists_every_change_of_the_release() -> None:
    text = README.read_text(encoding="utf-8")
    [release] = re.findall(r"apimend scan \S+ --manifest (\S+)", text)
    shown = re.findall(r"^(github/\S+)  .*fixability=(\w+)$", text, re.M)

    manifest = load_manifest(registry_ids()[release])

    assert shown == [(c.id, c.fixability) for c in manifest.changes]


def test_readme_quickstart_checks_the_release_it_scans_for() -> None:
    text = README.read_text(encoding="utf-8")
    assert re.search(r"^apimend registry detect \. --check\b", text, re.M)
    [release] = re.findall(r"apimend scan \S+ --manifest (\S+)", text)

    assert re.findall(r"^  affects your code: (\S+) \(\d+ call sites?\)$", text, re.M) == [release]


def test_readme_names_the_bundled_stripe_steps() -> None:
    manifests = [load_manifest(p) for i, p in registry_ids().items() if i.startswith("stripe/")]
    steps = {(m.release.from_version, m.release.to_version) for m in manifests}

    version = r"`(\d{4}-\d{2}-\d{2}\.[a-z]+)`"
    assert set(re.findall(f"{version} → {version}", _prose(README))) == steps


def test_every_fix_command_in_the_docs_is_a_local_one() -> None:
    """`apimend fix` without `--local` stops with an error."""
    for doc in (README, GUIDE, MODELS):
        text = doc.read_text(encoding="utf-8").replace("\\\n", " ")
        commands = re.findall(r"apimend fix [^`\n]*--manifest[^`\n]*", text)
        assert [c for c in commands if "--local" not in c] == [], doc.name


def test_the_changelog_links_the_released_version() -> None:
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = pyproject["project"]["version"]
    assert f"/compare/v{version}...HEAD\n[{version}]: https://" in text


def test_guide_model_env_refusals_match_the_cli() -> None:
    text = GUIDE.read_text(encoding="utf-8")
    names = (
        *cli._OWN_CREDENTIALS,  # pyright: ignore[reportPrivateUsage]
        *cli._REDIRECT_NAMES,  # pyright: ignore[reportPrivateUsage]
    )
    for name in names:
        assert f"`{name}`" in text, name
    prefixes = (
        *cli._OWN_PREFIXES,  # pyright: ignore[reportPrivateUsage]
        *cli._REDIRECT_PREFIXES,  # pyright: ignore[reportPrivateUsage]
        *cli._LOADER_PREFIXES,  # pyright: ignore[reportPrivateUsage]
        "APIMEND_",
    )
    for prefix in prefixes:
        assert f"`{prefix}`" in text, prefix
    for name in ENV_ALLOWLIST:
        assert f"`{name}`" in text, name


def test_guide_keeps_the_readme_reference() -> None:
    text = _prose(GUIDE)
    facts = (
        "Re-run all jobs",
        "fetch-depth: 0",
        "apimend/state",
        "branches-ignore",
        "adoption: digest",
        "/apimend fix",
        "persistent self-hosted runner",
        "registry draft",
        "--pass-env",
        "binary",
    )
    for fact in facts:
        assert fact in text, fact


def _yaml(path: Path) -> dict[str, Any]:
    return cast(dict[str, Any], yaml.safe_load(path.read_text(encoding="utf-8")))


def test_issue_forms_parse() -> None:
    for name in ("new-provider.yml", "new-kind.yml", "bug.yml"):
        form = _yaml(ISSUE_FORMS / name)
        assert form["name"], name
        assert form["description"], name
        assert form["body"], name
        assert all("type" in item for item in form["body"]), name
    config = _yaml(ISSUE_FORMS / "config.yml")
    assert config["blank_issues_enabled"] is False
    assert any("security" in link["url"].lower() for link in config["contact_links"])


def test_contributing_covers_manifests() -> None:
    text = _prose(CONTRIBUTING)
    facts = (
        "apimend registry draft",
        "apimend registry check",
        "docs/manifest-spec.md",
        "never change",
        "Conventional Commits",
    )
    for fact in facts:
        assert fact in text, fact


def test_security_policy() -> None:
    raw = SECURITY.read_text(encoding="utf-8")
    assert "security/advisories/new" in raw
    assert "@" not in re.sub(r"`[^`]*`", "", raw)  # no email address, no mention
    text = _prose(SECURITY)
    facts = (
        "read-only",
        "write token",
        "model keys",
        "self-hosted",
        "never merges",
        "secret guard",
        "best-effort",
    )
    for fact in facts:
        assert fact in text, fact


def test_security_is_linked_from_the_other_docs() -> None:
    for doc in (GUIDE, CONTRIBUTING):
        assert "SECURITY.md)" in doc.read_text(encoding="utf-8"), doc.name


def test_action_token_input_points_to_security() -> None:
    action = _yaml(ROOT / "action.yml")
    assert "SECURITY.md" in action["inputs"]["github-token"]["description"]


def test_readme_quickstart_uses_a_bundled_manifest() -> None:
    ids = re.findall(r"apimend scan \S+ --manifest ([^\s`]+)", README.read_text(encoding="utf-8"))
    assert ids
    bundled = registry_ids()
    for manifest_id in ids:
        assert manifest_id in bundled, manifest_id


def test_readme_has_the_launch_sections() -> None:
    text = README.read_text(encoding="utf-8")
    headings = (
        "## Quickstart",
        "## Get draft PRs",
        "## How verification works",
        "## Safety",
        "## How it compares",
        "## Scope",
    )
    for heading in headings:
        assert heading in text, heading
    assert "pre-alpha" not in text
    assert "(S4)" not in text
    for needle in ("pipx install apimend", "SECURITY.md)", "docs/guide.md)", "CONTRIBUTING.md)"):
        assert needle in text, needle


def test_schema_docstring_names_the_cli() -> None:
    from apimend.registry import schema

    doc = schema.__doc__ or ""
    assert "python -m apimend.registry.schema" not in doc
    assert "apimend registry schema" in doc


def test_readme_draft_pr_steps_cover_what_a_new_user_must_edit() -> None:
    # The example workflows also set spec/to-spec and install the repo with uv; a user who
    # only changes `manifest:` must be told about both, and about the respond step's keys.
    text = _prose(README)
    for needle in ("`spec`", "`to-spec`", "uv sync --locked", "`python`", "`respond`"):
        assert needle in text, needle


def test_readme_does_not_overstate_manifest_review() -> None:
    text = _prose(README)
    assert "reviewed by people" not in text
    assert "from reviewed manifests" not in text
    assert "`generated`" in text


def test_readme_states_where_the_contract_check_records() -> None:
    text = _prose(README)
    assert "before any mock" not in text
    for needle in ("`responses`", "`respx`", "not verified"):
        assert needle in text, needle


def test_docs_have_no_pre_release_notes() -> None:
    # v0.1.0 is on PyPI and the Marketplace: no "until the release" workarounds.
    for doc in (README, GUIDE):
        text = _prose(doc)
        for stale in ("resolves once", "until then pin", "Before the 0.1.0 release"):
            assert stale not in text, (doc.name, stale)


def test_readme_names_the_models_the_action_installs() -> None:
    text = _prose(README)
    for extra in ("openai", "anthropic", "google", "groq"):
        assert f"`{extra}`" in text, extra


def test_no_stale_pointers_to_the_old_readme() -> None:
    design = _prose(ROOT / "docs/design-doc.md")
    assert 'README, "GitHub Action"' not in design
    assert "docs/guide.md" in _prose(ROOT / "docs/runbooks/release.md")


def test_security_limits_are_categories() -> None:
    assert "letters-only" not in _prose(SECURITY)


def test_guide_config_block_names_every_key() -> None:
    from apimend.config import ApimendConfig, Budget, Conventions, RepoTests

    text = GUIDE.read_text(encoding="utf-8")
    section = text[text.index("## Configuration (`.apimend.yml`)") :]
    for model in (ApimendConfig, Budget, Conventions, RepoTests):
        for key in model.model_fields:
            assert f"{key}:" in section, key


def test_contributing_lists_every_transform_module() -> None:
    text = CONTRIBUTING.read_text(encoding="utf-8")
    for module in sorted((ROOT / "src/apimend/tools").glob("*transforms.py")):
        assert f"`{module.name}`" in text, module.name


def test_readme_wording_matches_behaviour() -> None:
    text = _prose(README)
    assert "LLM analysis off" in text  # what `scan` prints without a model
    assert "a diff or a PR" in text
    assert "secret-guard failure" in text  # ends the repair loop at once


def test_action_model_env_points_to_the_guide() -> None:
    action = _yaml(ROOT / "action.yml")
    assert "docs/guide.md" in action["inputs"]["model-env"]["description"]


def test_guide_config_example_loads(tmp_path: Path) -> None:
    from apimend.config import load_config

    text = GUIDE.read_text(encoding="utf-8")
    section = text[text.index("## Configuration (`.apimend.yml`)") :]
    found = re.search(r"```yaml\n(.*?)```", section, re.S)
    assert found is not None
    path = tmp_path / ".apimend.yml"
    path.write_text(found.group(1), encoding="utf-8")
    load_config(path)


def test_readme_draft_pr_steps_say_how_to_get_the_workflow_and_other_endpoints() -> None:
    # Found timing the README path on a fresh repo: how to fetch the example at the release
    # tag, and that an OpenAI-compatible endpoint also needs OPENAI_BASE_URL.
    text = _prose(README)
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    tag = f"v{pyproject['project']['version']}"
    assert f"raw.githubusercontent.com/manohosnyy/apimend/{tag}/examples/workflows/" in text
    assert "OPENAI_BASE_URL" in text


def test_tested_models_are_backed_by_eval_results() -> None:
    # Every model the page lists as tested appears in evals/RESULTS.md, and every role
    # setting it names is a real config role.
    from apimend.config import ApimendConfig

    text = MODELS.read_text(encoding="utf-8")
    results = (ROOT / "evals/RESULTS.md").read_text(encoding="utf-8")
    models = set(re.findall(r"`((?:groq|openai-chat):[^`\s]+)`", text))
    assert models
    for model in models:
        assert model.split(":", 1)[1] in results, model
    roles = ApimendConfig.model_fields["models"].annotation
    assert roles is not None
    for role in re.findall(r"^  (\w+): ", text, re.M):
        assert role in str(roles), role


def test_readme_and_guide_link_the_tested_models() -> None:
    for doc in (README, GUIDE):
        assert "models.md)" in doc.read_text(encoding="utf-8"), doc.name


def test_readme_says_what_works_without_a_model() -> None:
    from apimend.models import DETERMINISTIC_TRANSFORMS, WEBHOOK_CODEMODS

    text = README.read_text(encoding="utf-8")
    assert "## What needs a model" in text
    section = text[text.index("## What needs a model") :]
    section = section[: section.index("\n## ", 1)]
    for transform in sorted(DETERMINISTIC_TRANSFORMS | WEBHOOK_CODEMODS):
        assert f"`{transform}`" in section, transform
    assert "docs/models.md)" in section


def test_internal_planning_files_are_not_published() -> None:
    assert not (ROOT / "IMPLEMENTATION_PLAN.md").exists()
    assert not (ROOT / "docs/superpowers").exists()
    assert ".superpowers" in (ROOT / ".gitignore").read_text(encoding="utf-8")


def test_readme_hero_is_the_recorded_demo() -> None:
    text = README.read_text(encoding="utf-8")
    hero = text[: text.index("\n## ")]
    assert "/apimend/main/docs/assets/demo.gif)" in hero
    assert (ROOT / "docs/assets/demo.gif").stat().st_size > 0
    tape = (ROOT / "docs/assets/demo.tape").read_text(encoding="utf-8")
    assert "Output docs/assets/demo.gif" in tape
    assert 'Type "apimend demo"' in tape
    assert "apimend demo" in text  # the command the GIF shows is documented
