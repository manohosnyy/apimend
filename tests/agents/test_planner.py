from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from apimend.agents.planner import StaticPlanner
from apimend.models import (
    CallSite,
    ChangeEvent,
    Fixability,
    ImpactReport,
    OperationRef,
    RenameFieldSpec,
    RunState,
)

OP = OperationRef(method="POST", path="/v1/charges")
RENAME = RenameFieldSpec(from_pointer="/source", to_pointer="/payment_method")


def _event(fixability: Fixability) -> ChangeEvent:
    return ChangeEvent(
        change_id="acmepay/2026-11-01/charges-source-renamed",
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
        fixability=fixability,
        provenance="community",
        summary="s",
        transforms=[RENAME],
    )


@pytest.mark.parametrize(
    ("fixability", "strategy", "reason"),
    [
        ("auto", "codemod", "auto: deterministic rename_field transform"),
        ("assisted", "llm_edit", "assisted: needs an LLM edit (S5)"),
        ("report_only", "report_only", "report_only: no code fix exists"),
    ],
)
def test_planner_routes_by_fixability(fixability: Fixability, strategy: str, reason: str) -> None:
    event = _event(fixability)
    site = CallSite(
        file="a.py", line=1, column=1, client="requests", operation=OP, url="https://x/v1/charges"
    )
    impact = ImpactReport(change_id=event.change_id, call_sites=[site])

    plan = asyncio.run(StaticPlanner().plan(event, impact, RunState(repo=Path("/r"))))

    assert (plan.strategy, plan.reason) == (strategy, reason)
    assert plan.change_id == event.change_id
    assert (plan.operation, plan.location) == (OP, "request.body")
    assert plan.transforms == [RENAME]
    assert plan.sites == [site]
