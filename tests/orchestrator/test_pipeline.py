from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path

import pytest

from apimend.agents.analyst import StaticAnalyst
from apimend.agents.liaison import StaticLiaison
from apimend.agents.watcher import StaticWatcher
from apimend.errors import ManifestError, ToolError
from apimend.models import (
    AnyOperation,
    BumpVersionSpec,
    CallSite,
    ChangeEvent,
    CheckResult,
    DefaultVersion,
    ImpactReport,
    MigrationPlan,
    OperationRef,
    Patch,
    RunState,
    SiteOutcome,
    Stage,
    VerificationReport,
)
from apimend.orchestrator.pipeline import Pipeline, check_fix_inputs, scan
from apimend.registry.loader import load_manifest
from apimend.registry.schema import Change, Manifest
from apimend.tools.openapi_spec import SpecIndex, load_spec, load_spec_document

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


class NotingAnalyst:
    async def analyze(self, event: ChangeEvent, state: RunState) -> ImpactReport:
        note = f"hooks.py:{event.change_id[-1]}: routing table maps an imported name"
        return ImpactReport(change_id=event.change_id, notes=[note])


def test_analysis_notes_become_run_notes(tmp_path: Path) -> None:
    start = RunState(repo=tmp_path, notes=["earlier"])

    final = asyncio.run(Pipeline(watcher=FakeWatcher(), analyst=NotingAnalyst()).run(start))

    assert final.notes == [
        "earlier",
        "acmepay/2026-11-01/change-1: hooks.py:1: routing table maps an imported name",
        "acmepay/2026-11-01/change-2: hooks.py:2: routing table maps an imported name",
    ]


class DefaultVersionWatcher:
    async def watch(self, state: RunState) -> list[ChangeEvent]:
        default = DefaultVersion(
            provider_name="AcmePay",
            header="Acme-Version",
            version="2026-05-01",
            hosts=("api.acmepay.example",),
        )
        return [_event(n).model_copy(update={"default_version": default}) for n in (1, 2)]


class AssumingAnalyst:
    def __init__(self, sites: int, assumed: str | None = "the reason") -> None:
        self._sites, self._assumed = sites, assumed

    async def analyze(self, event: ChangeEvent, state: RunState) -> ImpactReport:
        site = CallSite(
            file="app.py",
            line=1,
            column=1,
            client="requests",
            operation=OperationRef(method="POST", path="/v1/charges"),
        )
        return ImpactReport(
            change_id=event.change_id,
            call_sites=[site] * self._sites,
            assumed_version=self._assumed,
        )


@pytest.mark.parametrize(
    ("sites", "assumed", "noted"),
    [(1, "the reason", True), (0, "the reason", False), (1, None, False)],
)
def test_a_run_says_once_that_the_code_sends_no_version(
    tmp_path: Path, sites: int, assumed: str | None, noted: bool
) -> None:
    pipeline = Pipeline(watcher=DefaultVersionWatcher(), analyst=AssumingAnalyst(sites, assumed))

    final = asyncio.run(pipeline.run(RunState(repo=tmp_path, notes=["earlier"])))

    note = (
        "your code sends no Acme-Version, so AcmePay uses 2026-05-01: these changes apply once "
        "it sends 2026-11-01, so send that together with the fix"
    )
    assert final.notes == ["earlier", *([note] if noted else [])]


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


OP = OperationRef(method="POST", path="/v1/charges")


class SiteAnalyst:
    """One call site for change-1, none for change-2."""

    async def analyze(self, event: ChangeEvent, state: RunState) -> ImpactReport:
        if event.change_id.endswith("change-2"):
            return ImpactReport(change_id=event.change_id)
        site = CallSite(
            file="a.py", line=1, column=1, client="requests", operation=OP, url="https://x/v1"
        )
        return ImpactReport(change_id=event.change_id, call_sites=[site])


class FakePlanner:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def plan(
        self, event: ChangeEvent, impact: ImpactReport, state: RunState
    ) -> MigrationPlan:
        self.calls.append(event.change_id)
        return MigrationPlan(
            change_id=event.change_id,
            strategy="codemod",
            operation=event.operation,
            location=event.location,
            sites=impact.call_sites,
            reason="r",
        )


class FakeFixer:
    def __init__(self, diff: str = "diff --git a/a.py b/a.py\n") -> None:
        self.diff = diff
        self.plans: list[MigrationPlan] = []

    async def fix(self, plans: Sequence[MigrationPlan], state: RunState) -> Patch:
        self.plans = list(plans)
        return Patch(diff=self.diff, files=["a.py"] if self.diff else [], outcomes=[])


class FakeVerifier:
    def __init__(self) -> None:
        self.patches: list[Patch] = []

    async def verify(self, patch: Patch, state: RunState) -> VerificationReport:
        self.patches.append(patch)
        return VerificationReport(checks=[CheckResult(name="tests", status="passed", summary="ok")])


def test_pipeline_runs_plan_fix_verify_with_fakes(tmp_path: Path) -> None:
    planner, fixer, verifier = FakePlanner(), FakeFixer(), FakeVerifier()
    pipeline = Pipeline(
        watcher=FakeWatcher(),
        analyst=SiteAnalyst(),
        planner=planner,
        fixer=fixer,
        verifier=verifier,
    )

    final = asyncio.run(pipeline.run(RunState(repo=tmp_path), stop_after=Stage.VERIFIED))

    assert final.stage is Stage.VERIFIED
    assert planner.calls == ["acmepay/2026-11-01/change-1"]
    assert [p.change_id for p in final.plans] == ["acmepay/2026-11-01/change-1"]
    assert fixer.plans == final.plans
    assert verifier.patches == [final.patch]
    assert final.verification is not None


def test_pipeline_skips_verification_for_an_empty_patch(tmp_path: Path) -> None:
    verifier = FakeVerifier()
    pipeline = Pipeline(
        watcher=FakeWatcher(),
        analyst=SiteAnalyst(),
        planner=FakePlanner(),
        fixer=FakeFixer(diff=""),
        verifier=verifier,
    )

    final = asyncio.run(pipeline.run(RunState(repo=tmp_path), stop_after=Stage.VERIFIED))

    assert final.stage is Stage.VERIFIED
    assert final.verification is None
    assert verifier.patches == []


def test_scan_pipeline_still_stops_after_analysis(tmp_path: Path) -> None:
    planner = FakePlanner()
    pipeline = Pipeline(watcher=FakeWatcher(), analyst=SiteAnalyst(), planner=planner)

    final = asyncio.run(pipeline.run(RunState(repo=tmp_path)))

    assert final.stage is Stage.ANALYZED
    assert planner.calls == []


def test_pipeline_without_later_stages_stops_where_they_are_missing(tmp_path: Path) -> None:
    pipeline = Pipeline(watcher=FakeWatcher(), analyst=SiteAnalyst(), planner=FakePlanner())

    final = asyncio.run(pipeline.run(RunState(repo=tmp_path), stop_after=Stage.VERIFIED))

    assert final.stage is Stage.PLANNED


def test_check_fix_inputs_rejects_replace_operation_target_missing_from_to_spec() -> None:
    manifest = load_manifest(
        ROOT / "src/apimend/registry/providers/acmepay/acmepay-2027-03-01.yaml"
    )
    from_spec = load_spec(ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json")
    # The 2026-11-01 spec has the manifest's targets but not GET /v2/charges/{charge_id}.
    to_spec = load_spec_document(ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json")

    with pytest.raises(ManifestError, match=r"GET /v2/charges/\{charge_id\}"):
        check_fix_inputs(manifest, from_spec, to_spec)


def test_check_fix_inputs_reports_a_removed_target() -> None:
    """An operation gone from to_version is a change only a human can handle: it runs
    as report_only instead of refusing the whole manifest."""
    manifest = load_manifest(MANIFEST)
    from_spec = load_spec(ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json")
    to_spec = load_spec_document(ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json")
    del to_spec["paths"]["/v1/charges"]["post"]

    checked = check_fix_inputs(manifest, from_spec, to_spec)

    change, webhook = checked.changes
    assert webhook == manifest.changes[1]  # the webhook change is untouched
    assert change.fixability == "report_only"
    assert [type(t).__name__ for t in change.migration.transforms] == ["ManualTransform"]
    assert "POST /v1/charges" in change.migration.transforms[0].manual.guidance  # type: ignore[union-attr]


def test_check_fix_inputs_keeps_present_targets() -> None:
    manifest = load_manifest(MANIFEST)
    from_spec = load_spec(ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json")
    to_spec = load_spec_document(ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json")

    assert check_fix_inputs(manifest, from_spec, to_spec) == manifest


def _webhook_manifest() -> Manifest:
    manifest = load_manifest(MANIFEST)
    data = manifest.changes[0].model_dump(mode="json", by_alias=True, exclude_none=True)
    data.update(
        id="acmepay/2026-11-01/webhook-charge-source-renamed",
        kind="webhook-payload-changed",
        target={
            "type": "webhook",
            "event": "charge.succeeded",
            "location": "payload",
            "pointer": "/data/object/source",
        },
        fixability="auto",
        migration={
            "transforms": [
                {
                    "payload_shape_change": {
                        "pointer": "/data/object",
                        "from": "/source",
                        "to": "/payment_method",
                    }
                }
            ]
        },
    )
    return manifest.model_copy(update={"changes": [Change.model_validate(data)]})


def test_check_fix_inputs_caps_webhook_without_contract() -> None:
    manifest = _webhook_manifest()
    from_spec = load_spec(ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json")
    to_spec = load_spec_document(ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json")

    assert check_fix_inputs(manifest, from_spec, to_spec) == manifest
    del to_spec["webhooks"]

    (change,) = check_fix_inputs(manifest, from_spec, to_spec).changes
    assert change.fixability == "assisted"
    assert change.target == manifest.changes[0].target


def test_check_fix_inputs_caps_webhook_without_an_operation() -> None:
    """A `webhooks` entry with no operation has no payload to verify a handler against."""
    manifest = _webhook_manifest()
    from_spec = load_spec(ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json")
    to_spec = load_spec_document(ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json")
    to_spec["webhooks"]["charge.succeeded"] = {"summary": "A charge succeeded"}

    (change,) = check_fix_inputs(manifest, from_spec, to_spec).changes

    assert change.fixability == "assisted"


def test_preflight_refuses_unknown_webhook(tmp_path: Path) -> None:
    manifest = _webhook_manifest()
    data = manifest.changes[0].model_dump(mode="json", by_alias=True, exclude_none=True)
    data["target"]["event"] = "charge.exploded"
    manifest = manifest.model_copy(update={"changes": [Change.model_validate(data)]})
    spec = load_spec(ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json")

    with pytest.raises(ManifestError, match=r"webhook charge\.exploded not in spec"):
        asyncio.run(scan(tmp_path, manifest, spec))


def test_run_routes_an_unfollowed_webhook_handler_to_an_issue(tmp_path: Path) -> None:
    (tmp_path / "hooks.py").write_text(
        'from acme_handlers import on_charge\n\nHANDLERS = {"charge.succeeded": on_charge}\n',
        encoding="utf-8",
    )
    spec = load_spec(ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json")
    pipeline = Pipeline(
        watcher=StaticWatcher(load_manifest(MANIFEST)),
        analyst=StaticAnalyst(spec),
        planner=FakePlanner(),
        fixer=FakeFixer(diff=""),
        verifier=FakeVerifier(),
        liaison=StaticLiaison(),
        autonomy="pr",
    )

    final = asyncio.run(pipeline.run(RunState(repo=tmp_path), stop_after=Stage.ROUTED))

    webhook = "acmepay/2026-11-01/webhook-charge-source-renamed"
    actions = {d.change_id: d.action for d in final.decisions}
    assert actions.pop(webhook) == "issue"
    assert set(actions.values()) == {"skip"}  # the HTTP changes have no sites here
    [issue] = final.deliveries
    assert (issue.kind, issue.change_ids) == ("issue", [webhook])
    assert "imported name on_charge; not followed" in issue.body


class BumpWatcher:
    """change-1 plus the release's version bump."""

    async def watch(self, state: RunState) -> list[ChangeEvent]:
        bump = _event(9).model_copy(
            update={
                "change_id": "acmepay/2026-11-01/api-version-bump",
                "kind": "api-version-released",
                "operation": AnyOperation(),
                "location": "request.header",
                "pointer": "Acme-Version",
                "transforms": [
                    BumpVersionSpec(
                        header="Acme-Version", from_version="2026-05-01", to_version="2026-11-01"
                    )
                ],
            }
        )
        return [_event(1), bump]


class PassingVerifier:
    async def verify(self, patch: Patch, state: RunState) -> VerificationReport:
        names = ("secret_guard", "tests", "contract")
        return VerificationReport(
            checks=[CheckResult(name=n, status="passed", summary="ok") for n in names]
        )


class BumpFixer(FakeFixer):
    async def fix(self, plans: Sequence[MigrationPlan], state: RunState) -> Patch:
        outcomes = [
            SiteOutcome(
                change_id=p.change_id, file=s.file, line=s.line, column=s.column, status="applied"
            )
            for p in plans
            for s in p.sites
        ]
        return Patch(diff=self.diff, files=["a.py"], outcomes=outcomes)


@pytest.mark.parametrize("settled", [False, True])
def test_a_pending_change_holds_back_the_version_bump(tmp_path: Path, settled: bool) -> None:
    """change-1 was handled earlier: by a PR not merged yet, or by a merged one."""
    url = "https://github.com/acme/shop/pull/3"
    change = "acmepay/2026-11-01/change-1"
    pipeline = Pipeline(
        watcher=BumpWatcher(),
        analyst=SiteAnalyst(),
        planner=FakePlanner(),
        fixer=BumpFixer(),
        verifier=PassingVerifier(),
        liaison=StaticLiaison(),
        autonomy="pr",
        handled={change: f"already handled in {url}"},
        pending={} if settled else {change: url},
    )

    final = asyncio.run(pipeline.run(RunState(repo=tmp_path), stop_after=Stage.ROUTED))

    [bump] = [d for d in final.decisions if d.change_id.endswith("api-version-bump")]
    [pr] = final.deliveries
    if settled:
        assert (bump.action, pr.kind, pr.draft) == ("pr", "pull_request", False)
    else:
        assert (bump.action, pr.kind, pr.draft) == ("draft_pr", "pull_request", True)
        assert bump.reasons[-1].endswith(f"{change} ({url})")
        assert f"{change} ({url})" in pr.body
