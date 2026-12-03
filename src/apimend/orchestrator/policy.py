"""Action routing (design doc §4, manifest spec §3 and §7).

Each change gets the **most conservative** of four caps: its `fixability`, the
manifest's trust tier, the Verifier's result for that change, and the repo's
`autonomy`. Nothing here ever merges: `pr` is the most a change can get.
"""

from __future__ import annotations

from collections.abc import Iterable

from apimend.models import (
    Action,
    Autonomy,
    ChangeEvent,
    Decision,
    Patch,
    RunState,
    VerificationReport,
)

ACTION_ORDER: tuple[Action, ...] = ("skip", "report", "issue", "draft_pr", "pr")


def most_conservative(actions: Iterable[Action]) -> Action:
    return min(actions, key=ACTION_ORDER.index)


def _fixability_cap(event: ChangeEvent) -> tuple[Action, str]:
    if event.fixability == "auto":
        return "pr", "fixability `auto`"
    if event.fixability == "assisted":
        return "issue", "fixability `assisted`: LLM fixes arrive in S5"
    return "issue", "fixability `report_only`: no code fix exists"


def _trust_cap(event: ChangeEvent) -> tuple[Action, str]:
    if event.provenance == "generated":
        return "draft_pr", "trust tier `generated`: capped at draft PR"
    return "pr", f"trust tier `{event.provenance}`"


def _verifier_cap(
    event: ChangeEvent, patch: Patch | None, verification: VerificationReport | None
) -> tuple[Action, str]:
    outcomes = [o for o in (patch.outcomes if patch else []) if o.change_id == event.change_id]
    if not any(o.status == "applied" for o in outcomes):
        return "issue", "no call site could be rewritten automatically"
    if verification is None or not verification.passed:
        return "issue", "fix not verified against the new spec"
    unresolved = sum(o.status == "unresolved" for o in outcomes)
    if unresolved:
        return "draft_pr", f"{unresolved} call site(s) still need a manual fix"
    return "pr", "verified"


def route(
    event: ChangeEvent,
    *,
    call_sites: int,
    patch: Patch | None,
    verification: VerificationReport | None,
    autonomy: Autonomy,
) -> Decision:
    """The action for one change and the reasons that bound it."""
    if call_sites == 0:
        return Decision(
            change_id=event.change_id, action="skip", reasons=["no affected call sites"]
        )
    caps: list[tuple[Action, str]] = [
        _fixability_cap(event),
        _trust_cap(event),
        _verifier_cap(event, patch, verification),
        (autonomy, f"autonomy `{autonomy}`"),
    ]
    action = most_conservative(cap for cap, _reason in caps)
    reasons = [reason for cap, reason in caps if cap == action]
    return Decision(change_id=event.change_id, action=action, reasons=reasons)


def route_all(state: RunState, autonomy: Autonomy) -> list[Decision]:
    """`route` for every change of a run."""
    sites = {r.change_id: len(r.call_sites) for r in state.impacts}
    return [
        route(
            event,
            call_sites=sites.get(event.change_id, 0),
            patch=state.patch,
            verification=state.verification,
            autonomy=autonomy,
        )
        for event in state.events
    ]
