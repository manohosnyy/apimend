from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from typer.testing import CliRunner
from watcher_fakes import ACMEPAY, FIXTURES, github_routes, oasdiff_entries

from apimend import cli
from apimend.cli import app
from apimend.errors import ConfigError
from apimend.orchestrator import drafting
from apimend.registry.ci import registry_manifests
from apimend.registry.loader import registry_ids
from apimend.tools import sources

runner = CliRunner()


@pytest.fixture(autouse=True)
def fakes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("APIMEND_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(sources, "PROVIDERS", {**sources.PROVIDERS, "acmepay": ACMEPAY})
    handler, _ = github_routes()
    monkeypatch.setattr(cli, "_sources_transport", lambda: httpx.MockTransport(handler))

    async def diff(base: Path, revision: Path) -> Any:
        return oasdiff_entries()

    async def version() -> str:
        return "1.41.0"

    monkeypatch.setattr(drafting, "diff_specs", diff)
    monkeypatch.setattr(drafting, "oasdiff_version", version)


DRAFT = ["registry", "draft", "acmepay", "--from", "2026-05-01", "--to", "2026-11-01"]


def test_registry_draft_writes_file(tmp_path: Path) -> None:
    out = tmp_path / "drafts"

    result = runner.invoke(app, [*DRAFT, "--out", str(out), "--published", "2026-10-15"])

    assert result.exit_code == 0, result.output
    path = out / "acmepay" / "acmepay-2026-11-01.yaml"
    assert str(path) in result.stdout
    assert "no watcher model: skeleton only" in result.stderr
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["release"]["provenance"] == "generated"
    assert str(data["release"]["published"]) == "2026-10-15"


def test_registry_draft_takes_its_limits_from_the_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits: list[tuple[float, float | None]] = []

    def spy(max_cost_usd: float, max_minutes: float | None = None) -> None:
        limits.append((max_cost_usd, max_minutes))
        raise ConfigError("spy: stop before the draft")

    monkeypatch.setattr(cli, "RunBudget", spy)
    config = tmp_path / "mine.yml"
    config.write_text(
        "models:\n  watcher: openai:x\nbudget:\n  max_llm_minutes_per_run: 5\n", encoding="utf-8"
    )

    result = runner.invoke(
        app, [*DRAFT, "--out", str(tmp_path / "drafts"), "--config", str(config)]
    )

    assert "spy: stop" in result.stderr
    assert limits == [(2.0, 5.0)]


def test_registry_draft_refuses_existing_output_before_drafting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "drafts"
    existing = out / "acmepay" / "acmepay-2026-11-01.yaml"
    existing.parent.mkdir(parents=True)
    existing.write_text("kept: true\n")
    calls: list[str] = []

    async def diff(base: Path, revision: Path) -> Any:
        calls.append("diff")
        return oasdiff_entries()

    monkeypatch.setattr(drafting, "diff_specs", diff)

    result = runner.invoke(app, [*DRAFT, "--out", str(out)])

    assert result.exit_code == 1
    assert "exists" in result.stderr
    assert calls == []
    assert existing.read_text(encoding="utf-8") == "kept: true\n"


def test_registry_draft_too_large_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apimend.agents import watcher

    monkeypatch.setattr(watcher, "MAX_DRAFT_CHANGES", 1)
    out = tmp_path / "drafts"

    result = runner.invoke(app, [*DRAFT, "--out", str(out)])

    assert result.exit_code == 1
    assert "--only" in result.stderr
    assert not out.exists()


def test_registry_draft_only(tmp_path: Path) -> None:
    out = tmp_path / "drafts"

    result = runner.invoke(app, [*DRAFT, "--out", str(out), "--only", "/v1/charges/"])

    assert result.exit_code == 0, result.output
    data = yaml.safe_load((out / "acmepay" / "acmepay-2026-11-01.yaml").read_text(encoding="utf-8"))
    assert {c["target"]["operation"] for c in data["changes"]} == {"GET /v1/charges/{charge_id}"}


def test_registry_draft_unknown_provider() -> None:
    result = runner.invoke(app, ["registry", "draft", "acme", "--from", "a", "--to", "b"])

    assert result.exit_code == 1
    assert "known providers" in result.stderr


def test_registry_draft_rejects_http_changelog(tmp_path: Path) -> None:
    result = runner.invoke(
        app, [*DRAFT, "--out", str(tmp_path), "--changelog", "http://docs.acmepay.example/x"]
    )

    assert result.exit_code == 1
    assert "https" in result.stderr


def test_registry_draft_rejects_traversal_version(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        [
            "registry",
            "draft",
            "acmepay",
            "--from",
            "../x",
            "--to",
            "2026-11-01",
            "--out",
            str(tmp_path),
        ],
    )

    assert result.exit_code == 1
    assert "invalid version" in result.stderr


def _offline_manifests() -> list[Path]:
    """Packaged manifests without spec pins: checkable against the fixture specs."""
    # `fixture_from_spec:` (a verification flag) is not a spec pin
    return [
        p for p in registry_manifests() if "\n  from_spec:" not in p.read_text(encoding="utf-8")
    ]


def test_registry_check_offline_manifests() -> None:
    paths = _offline_manifests()

    result = runner.invoke(
        app, ["registry", "check", *map(str, paths), "--spec-dir", str(FIXTURES)]
    )

    assert paths
    assert result.exit_code == 0, result.output
    assert f"{len(paths)} manifests OK" in result.stdout


@pytest.mark.integration
def test_registry_check_package_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every packaged manifest, pinned specs fetched over the network (CI registry job)."""
    monkeypatch.setattr(cli, "_sources_transport", lambda: None)
    monkeypatch.delenv("APIMEND_CACHE_DIR")

    result = runner.invoke(app, ["registry", "check", "--spec-dir", str(FIXTURES)])

    assert result.exit_code == 0, result.output
    assert f"{len(registry_manifests())} manifests OK" in result.stdout


def test_registry_check_reports_problems(tmp_path: Path) -> None:
    source = registry_manifests()[0].parent / "acmepay-2026-11-01.yaml"
    data = yaml.safe_load(source.read_text(encoding="utf-8"))
    data["changes"][0]["kind"] = "made-up-kind"
    path = tmp_path / "acmepay" / "acmepay-2026-11-01.yaml"
    path.parent.mkdir()
    path.write_text(yaml.safe_dump(data))

    result = runner.invoke(app, ["registry", "check", str(path), "--spec-dir", str(FIXTURES)])

    assert result.exit_code == 1
    assert "unknown kind 'made-up-kind'" in result.stdout


def test_registry_schema_prints_schema() -> None:
    from apimend.registry.json_schema import schema_text

    result = runner.invoke(app, ["registry", "schema"])
    assert result.exit_code == 0, result.output
    assert result.stdout == schema_text()


def test_registry_schema_out_writes_file(tmp_path: Path) -> None:
    from apimend.registry.json_schema import schema_text

    out = tmp_path / "manifest.json"
    result = runner.invoke(app, ["registry", "schema", "--out", str(out)])
    assert result.exit_code == 0, result.output
    assert out.read_text(encoding="utf-8") == schema_text()
    assert str(out) in result.stdout


def test_registry_list_json() -> None:
    result = runner.invoke(app, ["registry", "list", "--json"])

    assert result.exit_code == 0, result.output
    summaries = json.loads(result.stdout)
    assert [item["id"] for item in summaries] == sorted(registry_ids())
    assert {
        "id": "github/github-2026-03-10",
        "provider": "github",
        "from_version": "2022-11-28",
        "to_version": "2026-03-10",
        "provenance": "community",
        "changes": 3,
        "fixability": {"auto": 1, "assisted": 2, "report_only": 0},
    } in summaries
    (dahlia,) = [item for item in summaries if item["id"] == "stripe/stripe-2026-03-25.dahlia"]
    assert dahlia["changes"] == 7
    assert dahlia["fixability"] == {"auto": 1, "assisted": 1, "report_only": 5}
    for item in summaries:
        assert set(item["fixability"]) == {"auto", "assisted", "report_only"}
        assert sum(item["fixability"].values()) == item["changes"]


def test_registry_list() -> None:
    result = runner.invoke(app, ["registry", "list"])

    assert result.exit_code == 0
    lines = result.stdout.splitlines()
    assert [line.split()[0] for line in lines] == sorted(registry_ids())
    (github,) = [line for line in lines if line.startswith("github/github-2026-03-10")]
    assert "2022-11-28 -> 2026-03-10" in github
    assert "community" in github
    (dahlia,) = [line for line in lines if line.startswith("stripe/stripe-2026-03-25.dahlia ")]
    assert dahlia.endswith("7 changes (1 auto, 1 assisted, 5 report_only)")


def test_registry_list_provider_json() -> None:
    result = runner.invoke(app, ["registry", "list", "stripe", "--json"])

    assert result.exit_code == 0, result.output
    summaries = json.loads(result.stdout)
    expected = sorted(key for key in registry_ids() if key.startswith("stripe/"))
    assert expected
    assert [item["id"] for item in summaries] == expected
    assert {item["provider"] for item in summaries} == {"stripe"}


def test_registry_list_provider() -> None:
    result = runner.invoke(app, ["registry", "list", "stripe"])

    assert result.exit_code == 0, result.output
    ids = [line.split()[0] for line in result.stdout.splitlines()]
    assert ids
    assert ids == sorted(key for key in registry_ids() if key.startswith("stripe/"))


@pytest.mark.parametrize("provider", ["str", "STRIPE"])
def test_registry_list_unknown_provider(provider: str) -> None:
    result = runner.invoke(app, ["registry", "list", provider])

    assert result.exit_code == 1
    assert not result.stdout
    assert f"unknown provider {provider!r}" in result.stderr
    for known in {key.partition("/")[0] for key in registry_ids()}:
        assert known in result.stderr


def test_registry_show() -> None:
    result = runner.invoke(app, ["registry", "show", "github/github-2026-03-10"])

    assert result.exit_code == 0, result.output
    prefix = "github/2026-03-10/request-property-removed-repos-owner-repo-issues-"
    assert result.stdout.splitlines() == [
        prefix + "assignee  POST /repos/{owner}/{repo}/issues  assisted",
        prefix + "issue  PATCH /repos/{owner}/{repo}/issues/{issue_number}  assisted",
        "github/2026-03-10/api-version-bump  *  auto",
        "3 changes",
    ]


def test_registry_show_unknown_id() -> None:
    result = runner.invoke(app, ["registry", "show", "github/missing"])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == "error: unknown manifest 'github/missing' (see apimend registry list)\n"


def test_registry_schema_out_unwritable(tmp_path: Path) -> None:
    out = tmp_path / "missing" / "s.json"
    result = runner.invoke(app, ["registry", "schema", "--out", str(out)])

    assert result.exit_code == 1
    assert "error: cannot write" in result.output
    assert "Traceback" not in result.output
