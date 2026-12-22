from __future__ import annotations

import asyncio
import shutil
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from watcher_fakes import ACMEPAY, CHANGELOG, FIXTURES, github_routes, oasdiff_entries

from apimend.agents.base import RunBudget
from apimend.agents.watcher import LLMWatcher
from apimend.errors import ManifestError
from apimend.orchestrator import drafting
from apimend.orchestrator.drafting import DraftResult, draft_release, write_manifest
from apimend.registry.ci import check_registry, registry_manifests
from apimend.registry.kinds import load_kinds
from apimend.registry.loader import load_manifest
from apimend.registry.schema import RenameFieldTransform
from apimend.tools.sources import Fetcher, sha256_hex

RENAMED = "acmepay/2026-11-01/request-property-removed-v1-charges-source"


@pytest.fixture(autouse=True)
def cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "cache"
    monkeypatch.setenv("APIMEND_CACHE_DIR", str(root))
    return root


@pytest.fixture
def fake_oasdiff(monkeypatch: pytest.MonkeyPatch) -> None:
    async def diff(base: Path, revision: Path) -> Any:
        return oasdiff_entries()

    async def version() -> str:
        return "1.41.0"

    monkeypatch.setattr(drafting, "diff_specs", diff)
    monkeypatch.setattr(drafting, "oasdiff_version", version)


def _fetcher(handler: Any) -> Fetcher:
    return Fetcher(extra_hosts=ACMEPAY.changelog_hosts, transport=httpx.MockTransport(handler))


def _draft(handler: Any, watcher: LLMWatcher | None = None, **kwargs: Any) -> DraftResult:
    return asyncio.run(
        draft_release(
            ACMEPAY,
            "2026-05-01",
            "2026-11-01",
            fetcher=_fetcher(handler),
            kinds=load_kinds(),
            watcher=watcher,
            published=date(2026, 10, 15),
            **kwargs,
        )
    )


@pytest.mark.usefixtures("fake_oasdiff")
def test_draft_without_model() -> None:
    handler, _ = github_routes()

    result = _draft(handler)

    manifest = result.manifest
    assert manifest.release.provenance == "generated"
    assert manifest.release.sources == [CHANGELOG]
    assert manifest.release.to_spec is not None
    assert manifest.release.to_spec.sha256 == sha256_hex(
        (FIXTURES / "acmepay" / "openapi-2026-11-01.json").read_bytes()
    )
    assert "no watcher model: skeleton only" in result.notes


def _rename_script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    enrichment = {
        "change_id": RENAMED,
        "summary": "`source` is replaced by `payment_method`.",
        "transforms": [{"rename_field": {"from": "/source", "to": "/payment_method"}}],
        "fixability": "auto",
        "evidence": [CHANGELOG],
    }
    return ModelResponse(
        parts=[ToolCallPart(info.output_tools[0].name, {"enrichments": [enrichment]})]
    )


@pytest.mark.usefixtures("fake_oasdiff")
def test_draft_with_scripted_watcher() -> None:
    handler, _ = github_routes()
    watcher = LLMWatcher(
        model=FunctionModel(_rename_script), budget=RunBudget(1), kinds=load_kinds()
    )

    result = _draft(handler, watcher)

    change = next(c for c in result.manifest.changes if c.id == RENAMED)
    assert isinstance(change.migration.transforms[0], RenameFieldTransform)
    assert "no watcher model: skeleton only" not in result.notes


@pytest.mark.usefixtures("fake_oasdiff")
def test_changelog_failure_is_a_note() -> None:
    base, _ = github_routes()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "docs.acmepay.example":
            return httpx.Response(500)
        return base(request)

    result = _draft(handler, extra_changelogs=["https://evil.example/changelog"])

    assert result.manifest.release.sources == []
    assert any(CHANGELOG in n for n in result.notes)
    assert any("evil.example" in n for n in result.notes)


def test_oasdiff_version_mismatch_is_a_note(monkeypatch: pytest.MonkeyPatch) -> None:
    async def diff(base: Path, revision: Path) -> Any:
        return oasdiff_entries()

    async def version() -> str:
        return "1.99.0"

    monkeypatch.setattr(drafting, "diff_specs", diff)
    monkeypatch.setattr(drafting, "oasdiff_version", version)
    handler, _ = github_routes()

    result = _draft(handler)

    assert any("1.99.0" in n and "1.41.0" in n for n in result.notes)


@pytest.mark.usefixtures("fake_oasdiff")
def test_write_manifest_round_trips_and_refuses_overwrite(tmp_path: Path) -> None:
    handler, _ = github_routes()
    manifest = _draft(handler).manifest

    path = write_manifest(manifest, tmp_path / "out")

    assert path == tmp_path / "out" / "acmepay" / "acmepay-2026-11-01.yaml"
    assert load_manifest(path) == manifest
    assert "from_:" not in path.read_text()  # aliases, not field names
    with pytest.raises(ManifestError, match="exists"):
        write_manifest(manifest, tmp_path / "out")


def _pinned_manifest(tmp_path: Path, to_sha: str | None = None) -> Path:
    data = yaml.safe_load((registry_manifests()[0].parent / "acmepay-2026-11-01.yaml").read_text())
    base = "https://raw.githubusercontent.com/acmepay/openapi/" + "d" * 40
    data["release"]["from_spec"] = {
        "url": f"{base}/openapi-2026-05-01.json",
        "sha256": sha256_hex((FIXTURES / "acmepay" / "openapi-2026-05-01.json").read_bytes()),
    }
    data["release"]["to_spec"] = {
        "url": f"{base}/openapi-2026-11-01.json",
        "sha256": to_sha
        or sha256_hex((FIXTURES / "acmepay" / "openapi-2026-11-01.json").read_bytes()),
    }
    path = tmp_path / "reg" / "acmepay" / "acmepay-2026-11-01.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


def _check(paths: list[Path], spec_dir: Path | None = None) -> list[str]:
    handler, _ = github_routes()
    return asyncio.run(
        check_registry(
            paths, fetcher=Fetcher(transport=httpx.MockTransport(handler)), spec_dir=spec_dir
        )
    )


def test_check_registry_pinned_ok(tmp_path: Path) -> None:
    assert _check([_pinned_manifest(tmp_path)]) == []


def test_check_registry_tampered_pin(tmp_path: Path) -> None:
    problems = _check([_pinned_manifest(tmp_path, to_sha="0" * 64)])

    assert len(problems) == 1
    assert "sha256" in problems[0]


def test_check_registry_no_spec(tmp_path: Path) -> None:
    path = tmp_path / "acmepay" / "acmepay-2026-11-01.yaml"
    path.parent.mkdir()
    shutil.copy(registry_manifests()[0].parent / "acmepay-2026-11-01.yaml", path)

    assert _check([path]) == ["acmepay-2026-11-01: no spec to check targets against"]
    assert _check([path], spec_dir=FIXTURES) == []


def test_check_registry_compares_also_from_with_the_bundled_releases(tmp_path: Path) -> None:
    """Also when only the one new manifest is checked."""
    source = registry_manifests()[0].parent / "acmepay-2027-03-01.yaml"
    data = yaml.safe_load(source.read_text(encoding="utf-8"))
    data["release"]["also_from"] = ["2026-05-01"]
    path = tmp_path / "acmepay" / "acmepay-2027-03-01.yaml"
    path.parent.mkdir()
    path.write_text(yaml.safe_dump(data, sort_keys=False))

    assert _check([path], spec_dir=FIXTURES) == [
        "acmepay-2027-03-01: also_from 2026-05-01 would skip acmepay-2026-11-01"
    ]


def test_check_registry_reports_every_problem_when_bundled_manifests_are_broken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled = {name: tmp_path / f"{name}.yaml" for name in ("one", "two", "unrelated")}
    for path in bundled.values():
        path.write_text("manifest: 0.3.2\n")
    monkeypatch.setattr("apimend.registry.ci.registry_ids", lambda: bundled)
    fine = registry_manifests()[0].parent / "acmepay-2027-03-01.yaml"

    problems = _check([bundled["one"], bundled["two"], fine], spec_dir=FIXTURES)

    assert [p.split(":")[0] for p in problems] == [
        f"invalid manifest {bundled['one']}",
        f"invalid manifest {bundled['two']}",
    ]


def test_check_registry_reports_load_errors(tmp_path: Path) -> None:
    bad = tmp_path / "acmepay" / "bad.yaml"
    bad.parent.mkdir()
    bad.write_text("- not a manifest\n")

    problems = _check([bad])

    assert len(problems) == 1
    assert "bad.yaml" in problems[0]


def test_registry_manifests_lists_the_package() -> None:
    names = {p.name for p in registry_manifests()}

    assert {"acmepay-2026-11-01.yaml", "acmepay-2027-03-01.yaml"} <= names


@pytest.mark.integration
@pytest.mark.skipif(shutil.which("oasdiff") is None, reason="oasdiff not installed")
def test_draft_acmepay_with_real_oasdiff() -> None:
    handler, _ = github_routes()

    result = _draft(handler)

    kinds = {(c.kind, c.target.pointer) for c in result.manifest.changes}
    assert ("new-required-request-property", "/payment_method") in kinds


def test_oasdiff_text_over_the_cap_or_with_a_mention_does_not_fail_the_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def diff(base: Path, revision: Path) -> Any:
        return [
            e.model_copy(update={"text": f"{e.text} on @type " + "x" * 600})
            for e in oasdiff_entries()
        ]

    async def version() -> str:
        return "1.41.0"

    monkeypatch.setattr(drafting, "diff_specs", diff)
    monkeypatch.setattr(drafting, "oasdiff_version", version)
    handler, _ = github_routes()

    result = _draft(handler)

    assert result.manifest.changes
    assert any("oasdiff text replaced" in n for n in result.notes)
