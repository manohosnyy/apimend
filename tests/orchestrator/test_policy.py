from __future__ import annotations

import pytest

from apimend.models import (
    Autonomy,
    ChangeEvent,
    CheckResult,
    Decision,
    Fixability,
    OperationRef,
    Patch,
    Provenance,
    SiteOutcome,
    SiteStatus,
    VerificationReport,
)
from apimend.orchestrator.policy import most_conservative, route

CHANGE = "acmepay/2026-11-01/charges-source-renamed"


def _event(fixability: Fixability = "auto", provenance: Provenance = "community") -> ChangeEvent:
    return ChangeEvent(
        change_id=CHANGE,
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
        fixability=fixability,
        provenance=provenance,
        summary="s",
    )


def _patch(*statuses: SiteStatus, change_id: str = CHANGE) -> Patch:
    return Patch(
        diff="d",
        files=["a.py"],
        outcomes=[
            SiteOutcome(change_id=change_id, file="a.py", line=i + 1, column=1, status=s)
            for i, s in enumerate(statuses)
        ],
    )


def _verification(passed: bool) -> VerificationReport:
    status = "passed" if passed else "failed"
    return VerificationReport(
        checks=[
            CheckResult(name="secret_guard", status="passed", summary=""),
            CheckResult(name="tests", status="passed", summary=""),
            CheckResult(name="contract", status=status, summary=""),
        ]
    )


def _verified(event: ChangeEvent, autonomy: Autonomy) -> Decision:
    return route(
        event,
        call_sites=1,
        patch=_patch("applied"),
        verification=_verification(True),
        autonomy=autonomy,
    )


@pytest.mark.parametrize("autonomy", ["report", "issue", "draft_pr", "pr"])
def test_verified_auto_change_follows_autonomy(autonomy: Autonomy) -> None:
    assert _verified(_event(), autonomy).action == autonomy


def test_no_call_sites_is_skip() -> None:
    decision = route(_event(), call_sites=0, patch=None, verification=None, autonomy="pr")

    assert decision.action == "skip"
    assert decision.reasons == ["no affected call sites"]


def test_report_only_never_exceeds_issue() -> None:
    decision = route(
        _event("report_only"), call_sites=2, patch=None, verification=None, autonomy="pr"
    )

    assert decision.action == "issue"


def test_assisted_routes_to_issue() -> None:
    decision = route(_event("assisted"), call_sites=1, patch=None, verification=None, autonomy="pr")

    assert decision.action == "issue"


def test_generated_tier_is_capped_at_draft_pr() -> None:
    assert _verified(_event(provenance="generated"), "pr").action == "draft_pr"


def test_unverified_fix_routes_to_issue() -> None:
    decision = route(
        _event(),
        call_sites=1,
        patch=_patch("applied"),
        verification=_verification(False),
        autonomy="pr",
    )

    assert decision.action == "issue"
    assert any("not verified" in r for r in decision.reasons)


def test_change_with_no_applied_site_routes_to_issue() -> None:
    decision = route(
        _event(),
        call_sites=1,
        patch=_patch("unresolved"),
        verification=None,
        autonomy="pr",
    )

    assert decision.action == "issue"


def test_applied_sites_of_another_change_do_not_count() -> None:
    decision = route(
        _event(),
        call_sites=1,
        patch=_patch("applied", change_id="acmepay/2026-11-01/other"),
        verification=_verification(True),
        autonomy="pr",
    )

    assert decision.action == "issue"


def test_unresolved_sites_cap_at_draft_pr() -> None:
    decision = route(
        _event(),
        call_sites=2,
        patch=_patch("applied", "unresolved"),
        verification=_verification(True),
        autonomy="pr",
    )

    assert decision.action == "draft_pr"
    assert any("manual fix" in r for r in decision.reasons)


def test_reasons_name_the_binding_signal() -> None:
    decision = _verified(_event(provenance="generated"), "pr")

    assert decision.reasons == ["trust tier `generated`: capped at draft PR"]
    assert _verified(_event(), "draft_pr").reasons == ["autonomy `draft_pr`"]


def test_most_conservative_picks_the_lowest_action() -> None:
    assert most_conservative(["pr", "draft_pr", "issue"]) == "issue"
    assert most_conservative(["pr"]) == "pr"
