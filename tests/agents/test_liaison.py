from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path

from apimend.agents.liaison import StaticLiaison
from apimend.models import (
    Action,
    CallSite,
    ChangeEvent,
    CheckResult,
    Decision,
    Delivery,
    ImpactReport,
    OperationRef,
    Patch,
    RunState,
    SiteOutcome,
    Stage,
    VerificationReport,
)
from apimend.tools.github import parse_meta

OP = OperationRef(method="POST", path="/v1/charges")
A = "acmepay/2026-11-01/charges-source-renamed"
B = "acmepay/2026-11-01/refunds-reason-required"
EVIDENCE = "https://docs.acmepay.example/changelog#2026-11-01"


def _event(change_id: str) -> ChangeEvent:
    return ChangeEvent(
        change_id=change_id,
        provider="acmepay",
        release="acmepay-2026-11-01",
        from_version="2026-05-01",
        to_version="2026-11-01",
        kind="request-property-removed",
        category="breaking",
        severity="error",
        operation=OP,
        location="request.body",
        pointer="/source",
        fixability="auto",
        provenance="community",
        summary="`source` replaced by `payment_method` on charge creation.",
        sunset_at=date(2027, 5, 1),
        evidence=[EVIDENCE],
        guidance="Exchange tok_* tokens first.",
    )


def _site(line: int) -> CallSite:
    return CallSite(
        file="acme_shop/billing.py",
        line=line,
        column=12,
        client="requests",
        operation=OP,
        url="https://api.acmepay.example/v1/charges",
    )


def _state(decisions: dict[str, Action], *, detail: str = "") -> RunState:
    ids = list(decisions)
    return RunState(
        run_id="run-1",
        repo=Path("/repo"),
        stage=Stage.VERIFIED,
        events=[_event(i) for i in ids],
        impacts=[ImpactReport(change_id=i, call_sites=[_site(10), _site(20)]) for i in ids],
        patch=Patch(
            diff="diff --git a/x b/x\n",
            files=["acme_shop/billing.py"],
            outcomes=[
                SiteOutcome(
                    change_id=i,
                    file="acme_shop/billing.py",
                    line=line,
                    column=12,
                    status="applied",
                    detail=detail,
                )
                for i in ids
                for line in (10, 20)
            ],
        ),
        verification=VerificationReport(
            checks=[
                CheckResult(name="secret_guard", status="passed", summary="no secrets touched"),
                CheckResult(name="tests", status="passed", summary="4 passed"),
                CheckResult(name="contract", status="passed", summary="3 requests valid"),
            ],
            requests_checked=3,
        ),
        decisions=[
            Decision(change_id=i, action=a, reasons=[f"autonomy `{a}`"])
            for i, a in decisions.items()
        ],
    )


def _compose(state: RunState) -> list[Delivery]:
    return asyncio.run(StaticLiaison().compose(state))


def test_verified_change_becomes_one_draft_pr_with_evidence() -> None:
    (pr,) = _compose(_state({A: "draft_pr"}))

    assert pr.kind == "pull_request"
    assert pr.draft is True
    assert pr.title == "fix(acmepay): migrate to API 2026-11-01"
    assert pr.change_ids == [A]
    assert "2027-05-01" in pr.body
    assert EVIDENCE in pr.body
    assert "acme_shop/billing.py:10:12" in pr.body
    assert "| contract | passed |" in pr.body
    assert "never merges" in pr.body
    meta = parse_meta(pr.body)
    assert meta is not None
    assert (meta.change_ids, meta.action, meta.run_id, meta.release) == (
        [A],
        "draft_pr",
        "run-1",
        "acmepay-2026-11-01",
    )
    assert pr.body.rstrip().endswith("-->")


def test_all_pr_decisions_make_a_ready_pr() -> None:
    (pr,) = _compose(_state({A: "pr", B: "pr"}))

    assert pr.draft is False
    assert pr.change_ids == [A, B]
    meta = parse_meta(pr.body)
    assert meta is not None
    assert meta.action == "pr"


def test_one_draft_decision_makes_the_whole_pr_draft() -> None:
    (pr,) = _compose(_state({A: "pr", B: "draft_pr"}))

    assert pr.draft is True


def test_issue_decision_makes_an_issue_not_a_pr() -> None:
    (issue,) = _compose(_state({A: "issue"}))

    assert issue.kind == "issue"
    assert issue.title == "acmepay API 2026-11-01: action needed"
    assert "acme_shop/billing.py:20:12" in issue.body
    meta = parse_meta(issue.body)
    assert meta is not None
    assert meta.action == "issue"


def test_skip_and_report_make_nothing() -> None:
    assert _compose(_state({A: "skip", B: "report"})) == []


def test_mixed_decisions_make_one_pr_and_one_issue() -> None:
    deliveries = _compose(_state({A: "draft_pr", B: "issue"}))

    assert [(d.kind, d.change_ids) for d in deliveries] == [
        ("pull_request", [A]),
        ("issue", [B]),
    ]
    assert B not in deliveries[0].body.split("<!--")[0]


def test_pipe_in_detail_is_escaped() -> None:
    (pr,) = _compose(_state({A: "draft_pr"}, detail="a | b\nc"))

    assert "a \\| b c" in pr.body
