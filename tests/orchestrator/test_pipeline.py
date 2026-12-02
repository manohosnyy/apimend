from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from apimend.errors import ManifestError, ToolError
from apimend.models import ChangeEvent, ImpactReport, OperationRef, RunState, Stage
from apimend.orchestrator.pipeline import Pipeline, scan
from apimend.registry.loader import load_manifest
from apimend.tools.openapi_spec import SpecIndex

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"


def _event(n: int) -> ChangeEvent:
    return ChangeEvent(
        change_id=f"acmepay/2026-11-01/change-{n}",
        provider="acmepay",
        release="acmepay-2026-11-01",
        from_version="2026-05-01",
        to_version="2026-11-01",
        kind="request-property-removed",
        category="breaking",
        severity="error",
        operation=OperationRef(method="POST", path="/v1/charges"),
        location="request.body",
        pointer="/source",
        fixability="auto",
        provenance="community",
        summary="s",
    )


class FakeWatcher:
    async def watch(self, state: RunState) -> list[ChangeEvent]:
        return [_event(1), _event(2)]


class FakeAnalyst:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def analyze(self, event: ChangeEvent, state: RunState) -> ImpactReport:
        self.calls.append(event.change_id)
        return ImpactReport(change_id=event.change_id)


def test_pipeline_walks_start_watched_analyzed(tmp_path: Path) -> None:
    start = RunState(repo=tmp_path)
    analyst = FakeAnalyst()

    final = asyncio.run(Pipeline(watcher=FakeWatcher(), analyst=analyst).run(start))

    assert final.stage is Stage.ANALYZED
    assert [r.change_id for r in final.impacts] == [e.change_id for e in final.events]
    assert len(final.impacts) == 2
    assert analyst.calls == ["acmepay/2026-11-01/change-1", "acmepay/2026-11-01/change-2"]
    assert final.run_id == start.run_id
    assert start.stage is Stage.START
    assert start.events == []


def test_stop_after_watched_skips_analysis(tmp_path: Path) -> None:
    analyst = FakeAnalyst()
    pipeline = Pipeline(watcher=FakeWatcher(), analyst=analyst)

    state = asyncio.run(pipeline.run(RunState(repo=tmp_path), stop_after=Stage.WATCHED))

    assert state.stage is Stage.WATCHED
    assert len(state.events) == 2
    assert analyst.calls == []


def test_run_on_a_finished_state_is_a_no_op(tmp_path: Path) -> None:
    analyst = FakeAnalyst()
    done = RunState(repo=tmp_path, stage=Stage.ANALYZED)

    assert asyncio.run(Pipeline(watcher=FakeWatcher(), analyst=analyst).run(done)) == done
    assert analyst.calls == []


def test_scan_rejects_a_spec_missing_the_target(tmp_path: Path) -> None:
    spec = SpecIndex(
        servers=("https://api.acmepay.example",),
        operations=frozenset({OperationRef(method="GET", path="/v1/charges")}),
    )

    with pytest.raises(ManifestError) as info:
        asyncio.run(scan(tmp_path, load_manifest(MANIFEST), spec))

    assert "acmepay/2026-11-01/charges-source-renamed" in str(info.value)
    assert "POST /v1/charges" in str(info.value)


def test_scan_rejects_a_spec_without_absolute_servers(tmp_path: Path) -> None:
    spec = SpecIndex(
        servers=(), operations=frozenset({OperationRef(method="POST", path="/v1/charges")})
    )

    with pytest.raises(ToolError, match="absolute server URL"):
        asyncio.run(scan(tmp_path, load_manifest(MANIFEST), spec))
