"""Release plumbing: the tag-triggered PyPI workflow, CI package check and package metadata."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any, cast

import yaml

ROOT = Path(__file__).resolve().parents[1]
RELEASE = ROOT / ".github/workflows/release.yml"
CI = ROOT / ".github/workflows/ci.yml"
PYPROJECT = ROOT / "pyproject.toml"
CHANGELOG = ROOT / "CHANGELOG.md"

_SHA_PIN = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")


def _workflow(path: Path) -> dict[Any, Any]:
    return cast(dict[Any, Any], yaml.safe_load(path.read_text(encoding="utf-8")))


def _triggers(workflow: dict[Any, Any]) -> Any:
    # PyYAML (YAML 1.1) parses the bare key `on` as the boolean True.
    return workflow.get("on", workflow.get(True))


def _steps(workflow: dict[Any, Any], job: str) -> list[dict[str, Any]]:
    return cast(list[dict[str, Any]], workflow["jobs"][job]["steps"])


def _version() -> str:
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    return cast(str, data["project"]["version"])


def test_release_runs_only_on_version_tags() -> None:
    assert _triggers(_workflow(RELEASE)) == {"push": {"tags": ["v*"]}}


def test_release_checks_tag_against_version_before_publishing() -> None:
    wf = _workflow(RELEASE)
    steps = _steps(wf, "build")
    names = [s.get("name") for s in steps]
    runs = [s.get("run", "") for s in steps]

    check = names.index("Check the tag matches the version")
    build = next(i for i, r in enumerate(runs) if r.strip() == "uv build")
    assert check < build
    check_run = runs[check]
    assert "uv version --short" in check_run
    assert "$GITHUB_REF_NAME" in check_run
    assert wf["jobs"]["publish"]["needs"] == "build"
    assert wf["jobs"]["github-release"]["needs"] == "publish"


def test_release_permissions_are_per_job() -> None:
    wf = _workflow(RELEASE)
    jobs = wf["jobs"]

    assert wf["permissions"] == {"contents": "read"}
    assert "permissions" not in jobs["build"]
    assert jobs["publish"]["permissions"] == {"id-token": "write"}
    assert jobs["publish"]["environment"] == "pypi"
    assert jobs["github-release"]["permissions"] == {"contents": "write"}
    with_id_token = [n for n, j in jobs.items() if "id-token" in j.get("permissions", {})]
    with_contents_write = [
        n for n, j in jobs.items() if j.get("permissions", {}).get("contents") == "write"
    ]
    assert with_id_token == ["publish"]
    assert with_contents_write == ["github-release"]


def test_release_and_ci_actions_are_pinned() -> None:
    for path in (RELEASE, CI):
        wf = _workflow(path)
        uses = [
            step["uses"]
            for job in wf["jobs"].values()
            for step in job.get("steps", [])
            if "uses" in step
        ]
        assert uses, path
        assert [u for u in uses if not _SHA_PIN.match(u)] == [], path


def test_release_scripts_do_not_interpolate_expressions() -> None:
    wf = _workflow(RELEASE)
    for job in wf["jobs"].values():
        for step in job["steps"]:
            assert "${{" not in step.get("run", "")


def test_package_metadata() -> None:
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]

    assert re.fullmatch(r"\d+\.\d+\.\d+", project["version"])
    assert "Development Status :: 3 - Alpha" in project["classifiers"]
    assert project["urls"]["Repository"] == "https://github.com/manohosnyy/apimend"


def test_changelog_has_current_version() -> None:
    text = CHANGELOG.read_text(encoding="utf-8")
    assert re.search(rf"^## \[{re.escape(_version())}\]", text, re.MULTILINE)


def test_ci_has_package_smoke_job() -> None:
    steps = _steps(_workflow(CI), "package")
    runs = "\n".join(s.get("run", "") for s in steps)

    assert "uv build" in runs
    assert "apimend registry list" in runs


def test_ci_starts_apimend_with_its_lowest_versions() -> None:
    """Of the project itself: with `--with dist/*.whl`, uv takes the lowest version of the
    wheel and the newest of everything it needs, which proves nothing."""
    runs = [s.get("run", "") for s in _steps(_workflow(CI), "package")]

    [lowest] = [run for run in runs if "--resolution lowest-direct ." in run]
    assert "registry list" in lowest


def test_release_setup_uv_never_uses_the_actions_cache() -> None:
    # setup-uv's post step fails the job when the cache dir is missing (publish never creates it).
    wf = _workflow(RELEASE)
    setups = [
        step
        for job in wf["jobs"].values()
        for step in job["steps"]
        if step.get("uses", "").startswith("astral-sh/setup-uv@")
    ]
    assert len(setups) == 2
    assert all(s.get("with", {}).get("enable-cache") is False for s in setups)


def test_publish_job_downloads_the_built_artifact_and_never_builds() -> None:
    steps = _steps(_workflow(RELEASE), "publish")

    assert any(str(s.get("uses", "")).startswith("actions/download-artifact@") for s in steps)
    assert all("uv build" not in s.get("run", "") for s in steps)


def test_wheel_smoke_steps_run_under_bash_for_pipefail() -> None:
    found = 0
    for path in (RELEASE, CI):
        for job in _workflow(path)["jobs"].values():
            for step in job["steps"]:
                if "registry list" in step.get("run", ""):
                    found += 1
                    assert step.get("shell") == "bash", (path, step)
    assert found == 3
