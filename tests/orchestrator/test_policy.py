from __future__ import annotations

from pathlib import Path
from typing import Literal

import pytest

from apimend.models import (
    Action,
    AnyOperation,
    Autonomy,
    BumpVersionSpec,
    CallSite,
    ChangeEvent,
    CheckResult,
    Decision,
    Fixability,
    ImpactReport,
    OperationRef,
    Patch,
    Provenance,
    RunState,
    SiteOutcome,
    SiteStatus,
    VerificationReport,
    WebhookRef,
)
from apimend.orchestrator.policy import (
    NO_PIN_REASON,
    UNCHECKED_REASON,
    UNCHECKED_SKIP_REASON,
    is_version_bump,
    most_conservative,
    route,
    route_all,
    route_feature,
    unchecked_changes,
)

CHANGE = "acmepay/2026-11-01/charges-source-renamed"


def _event(
    fixability: Fixability = "auto",
    provenance: Provenance = "community",
    kind: str = "request-property-removed",
) -> ChangeEvent:
    return ChangeEvent(
        change_id=CHANGE,
        provider="acmepay",
        release="acmepay-2026-11-01",
        from_version="2026-05-01",
        to_version="2026-11-01",
        kind=kind,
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


def test_auth_flow_change_is_capped_at_draft_pr_even_when_verified_and_auto() -> None:
    decision = _verified(_event(kind="auth-flow-changed"), "pr")

    assert decision.action == "draft_pr"
    assert (
        "auth flow change: draft PR at most, human review required (manifest spec §11)"
        in decision.reasons
    )


def test_scope_required_routes_to_an_issue_even_if_marked_auto() -> None:
    decision = _verified(_event(kind="auth-scope-required"), "pr")

    assert decision.action == "issue"
    assert "kind `auth-scope-required`: no code fix exists" in decision.reasons


def test_oasdiff_kind_has_no_kind_cap() -> None:
    decision = _verified(_event(), "pr")

    assert decision.action == "pr"
    assert not any(r.startswith("kind `") for r in decision.reasons)


def test_no_call_sites_is_skip() -> None:
    decision = route(_event(), call_sites=0, patch=None, verification=None, autonomy="pr")

    assert decision.action == "skip"
    assert decision.reasons == ["no affected call sites"]


def test_a_change_the_model_did_not_finish_checking_is_not_called_unaffected() -> None:
    state = RunState(
        repo=Path("."),
        events=[_event()],
        impacts=[ImpactReport(change_id=CHANGE, llm_failed=True)],
    )

    [decision] = route_all(state, "pr")

    assert decision.action == "skip"
    assert decision.reasons == [UNCHECKED_SKIP_REASON]
    assert "did not finish checking" in UNCHECKED_SKIP_REASON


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


def _llm_patch(status: SiteStatus = "applied") -> Patch:
    outcome = SiteOutcome(change_id=CHANGE, file="a.py", line=1, column=1, status=status, by="llm")
    return Patch(diff="d", files=["a.py"], outcomes=[outcome])


def _with_critic(status: str) -> VerificationReport:
    critic = CheckResult.model_validate({"name": "critic", "status": status, "summary": ""})
    base = _verification(True)
    return base.model_copy(update={"checks": [*base.checks, critic]})


def test_assisted_verified_with_critic_is_draft_pr() -> None:
    decision = route(
        _event("assisted"),
        call_sites=1,
        patch=_llm_patch(),
        verification=_with_critic("passed"),
        autonomy="pr",
    )

    assert decision.action == "draft_pr"
    assert "fixability `assisted`: at most a draft PR" in decision.reasons
    assert "LLM-assisted change: reviewed as a draft PR" in decision.reasons


def test_llm_found_site_caps_auto_change_at_draft_pr() -> None:
    decision = route(
        _event(),
        call_sites=1,
        patch=_patch("applied"),
        verification=_verification(True),
        autonomy="pr",
        llm_found=True,
    )

    assert decision.action == "draft_pr"
    assert "LLM-assisted change: reviewed as a draft PR" in decision.reasons


@pytest.mark.parametrize("critic", [None, "skipped", "failed", "error"])
def test_llm_outcome_without_passed_critic_is_issue(critic: str | None) -> None:
    verification = _verification(True) if critic is None else _with_critic(critic)

    decision = route(
        _event("assisted"),
        call_sites=1,
        patch=_llm_patch(),
        verification=verification,
        autonomy="pr",
    )

    assert decision.action == "issue"
    assert "LLM edit not accepted by the Critic" in decision.reasons


def test_llm_not_present_claim_without_critic_is_issue() -> None:
    patch = Patch(
        diff="d",
        files=["a.py"],
        outcomes=[
            SiteOutcome(change_id=CHANGE, file="a.py", line=1, column=1, status="applied"),
            SiteOutcome(
                change_id=CHANGE, file="b.py", line=1, column=1, status="not_present", by="llm"
            ),
        ],
    )

    decision = route(
        _event(), call_sites=2, patch=patch, verification=_verification(True), autonomy="pr"
    )

    assert decision.action == "issue"


def test_auto_codemod_only_still_gets_pr() -> None:
    assert _verified(_event(), "pr").action == "pr"


def test_unclaimed_llm_edits_without_critic_are_an_issue() -> None:
    patch = _patch("applied").model_copy(update={"llm_edits": True})

    decision = route(
        _event(), call_sites=1, patch=patch, verification=_verification(True), autonomy="pr"
    )

    assert decision.action == "issue"


def test_unclaimed_llm_edits_cap_every_change_of_the_patch_at_draft_pr() -> None:
    """Review I1: the patch is shared by the release's PR, so an LLM edit another
    change's site claims nothing for still makes this codemod change a draft."""
    patch = _patch("applied").model_copy(update={"llm_edits": True})

    decision = route(
        _event(),
        call_sites=1,
        patch=patch,
        verification=_with_critic("passed"),
        autonomy="pr",
    )

    assert decision.action == "draft_pr"
    assert "LLM-assisted change: reviewed as a draft PR" in decision.reasons


# --- a webhook change whose handlers could not be followed --------------------------

NOTE = "hooks.py:3: routing table maps charge.succeeded to imported name on_charge; not followed"


def _webhook_event() -> ChangeEvent:
    return _event().model_copy(
        update={
            "change_id": "acmepay/2026-11-01/webhook-charge-source-renamed",
            "kind": "webhook-payload-changed",
            "operation": WebhookRef(event="charge.succeeded"),
            "location": "payload",
            "pointer": "/data/object/source",
        }
    )


@pytest.mark.parametrize(
    ("autonomy", "action"),
    [("report", "report"), ("issue", "issue"), ("draft_pr", "issue"), ("pr", "issue")],
)
def test_no_sites_but_unfollowed_handlers_needs_a_person(autonomy: Autonomy, action: str) -> None:
    decision = route(
        _webhook_event(),
        call_sites=0,
        patch=None,
        verification=None,
        autonomy=autonomy,
        unfollowed=[NOTE],
    )

    assert decision.action == action
    expected = (
        "autonomy `report`"
        if action == "report"
        else "no call sites found, but 1 handler reference could not be followed (see notes)"
    )
    assert expected in decision.reasons


def test_route_all_routes_unfollowed_webhook_handlers_to_an_issue() -> None:
    webhook, http = _webhook_event(), _event()
    state = RunState(
        repo=Path("."),
        events=[webhook, http],
        impacts=[
            ImpactReport(change_id=webhook.change_id, notes=[NOTE]),
            # An LLM pass that stopped is not a handler the analysis failed to follow.
            ImpactReport(change_id=http.change_id, notes=["LLM analysis stopped: budget"]),
        ],
    )

    decisions = route_all(state, "pr")

    assert [(d.change_id, d.action) for d in decisions] == [
        (webhook.change_id, "issue"),
        (http.change_id, "skip"),
    ]


def test_route_feature_without_sites_is_skip_not_used_here() -> None:
    decision = route_feature(_event(), call_sites=0, adoption="pr", autonomy="pr")

    assert decision.action == "skip"
    assert decision.reasons == ["feature not used here"]


@pytest.mark.parametrize(
    ("adoption", "action", "reason"),
    [
        ("off", "skip", "adoption `off`"),
        ("digest", "digest", "adoption `digest`"),
        ("pr", "pr", "adoption `pr`: feature pass"),
    ],
)
def test_route_feature_adoption_off_digest_pr(
    adoption: Literal["off", "digest", "pr"], action: Action, reason: str
) -> None:
    decision = route_feature(_event(), call_sites=2, adoption=adoption, autonomy="pr")

    assert decision.action == action
    assert reason in decision.reasons


def test_route_feature_is_capped_by_report_autonomy() -> None:
    decision = route_feature(_event(), call_sites=2, adoption="digest", autonomy="report")

    assert decision.action == "report"
    assert decision.reasons == ["autonomy `report`"]


BUMP = "acmepay/2026-11-01/api-version-bump"


def _bump_event() -> ChangeEvent:
    return _event(kind="api-version-released").model_copy(
        update={
            "change_id": BUMP,
            "operation": AnyOperation(),
            "location": "request.header",
            "pointer": "Acme-Version",
            "severity": "warn",
            "transforms": [
                BumpVersionSpec(
                    header="Acme-Version", from_version="2026-05-01", to_version="2026-11-01"
                )
            ],
        }
    )


def _site(line: int) -> CallSite:
    return CallSite(
        file="a.py",
        line=line,
        column=1,
        client="requests",
        operation=OperationRef(method="POST", path="/v1/charges"),
    )


def _bump_state(bump: SiteStatus, *other: SiteStatus, passed: bool = True) -> RunState:
    """A release with a version bump (two sites) and, if `other` is given, one other
    change with a site per status."""
    events = [_bump_event()]
    impacts = [ImpactReport(change_id=BUMP, call_sites=[_site(1), _site(2)])]
    outcomes = [
        SiteOutcome(change_id=BUMP, file="a.py", line=i, column=1, status=bump) for i in (1, 2)
    ]
    if other:
        events.append(_event())
        impacts.append(
            ImpactReport(change_id=CHANGE, call_sites=[_site(i + 1) for i in range(len(other))])
        )
        outcomes += _patch(*other).outcomes
    return RunState(
        repo=Path("."),
        events=events,
        impacts=impacts,
        patch=Patch(diff="d", files=["a.py"], outcomes=outcomes),
        verification=_verification(passed),
    )


def _actions(decisions: list[Decision]) -> dict[str, Action]:
    return {d.change_id: d.action for d in decisions}


def test_is_version_bump_needs_star_and_only_bumps() -> None:
    assert is_version_bump(_bump_event())
    assert not is_version_bump(
        _bump_event().model_copy(
            update={"operation": OperationRef(method="POST", path="/v1/charges")}
        )
    )
    assert not is_version_bump(_bump_event().model_copy(update={"transforms": []}))


def test_version_bump_with_the_rest_migrated_gets_a_pr() -> None:
    decisions = route_all(_bump_state("applied", "applied"), "pr")

    assert _actions(decisions) == {BUMP: "pr", CHANGE: "pr"}


def test_version_bump_alone_gets_a_pr() -> None:
    """The rest of the release was merged earlier (or never touched this repo)."""
    assert _actions(route_all(_bump_state("applied"), "pr")) == {BUMP: "pr"}


def test_version_bump_with_no_pin_is_skipped_not_an_issue() -> None:
    [decision, other] = route_all(_bump_state("not_present", "applied"), "pr")

    assert (decision.action, decision.reasons) == ("skip", [NO_PIN_REASON])
    # The code may well pin a version: one this release doesn't start from.
    assert NO_PIN_REASON == (
        "the code doesn't pin the version this release starts from: nothing to bump"
    )
    assert other.action == "pr"


def test_version_bump_waits_for_unresolved_sites_of_another_change() -> None:
    [bump, other] = route_all(_bump_state("applied", "applied", "unresolved"), "pr")

    assert (bump.action, other.action) == ("draft_pr", "draft_pr")
    assert bump.reasons[-1] == (f"version bump: merge only once the code is migrated: {CHANGE}")


def test_version_bump_waits_for_a_change_routed_to_an_issue() -> None:
    [bump, other] = route_all(_bump_state("applied", "unresolved"), "pr")

    assert (bump.action, other.action) == ("draft_pr", "issue")
    assert CHANGE in bump.reasons[-1]


def test_version_bump_waits_for_changes_handled_outside_a_merged_pr() -> None:
    url = "https://github.com/acme/shop/pull/7"
    decisions = route_all(_bump_state("applied"), "pr", pending={CHANGE: url})

    [bump] = decisions
    assert bump.action == "draft_pr"
    assert bump.reasons[-1].endswith(f"{CHANGE} ({url})")


def test_version_bump_is_a_draft_when_the_model_check_of_a_change_failed() -> None:
    """No site was found for the change, but only static analysis looked."""
    state = _bump_state("applied", "applied")
    unchecked = ImpactReport(change_id=CHANGE, llm_failed=True)
    state = state.model_copy(update={"impacts": [state.impacts[0], unchecked]})

    [bump, other] = route_all(state, "pr")

    assert (bump.action, other.action) == ("draft_pr", "skip")
    assert bump.reasons[-1] == f"{UNCHECKED_REASON}{CHANGE}"
    assert _actions(route_all(state, "report")) == {BUMP: "report", CHANGE: "skip"}


def test_version_bump_names_both_unfixed_and_unchecked_changes() -> None:
    state = _bump_state("applied", "unresolved")
    failed = state.impacts[1].model_copy(update={"llm_failed": True})
    state = state.model_copy(update={"impacts": [state.impacts[0], failed]})

    [bump, _] = route_all(state, "pr")

    assert bump.action == "draft_pr"
    assert [r.endswith(CHANGE) for r in bump.reasons[-2:]] == [True, True]


def test_a_failed_model_check_of_the_bump_itself_does_not_hold_it() -> None:
    """Its edit is a search for the old version, and the Verifier checks the requests."""
    state = _bump_state("applied")
    own = state.impacts[0].model_copy(update={"llm_failed": True})

    [bump] = route_all(state.model_copy(update={"impacts": [own]}), "pr")

    assert bump.action == "pr"


def test_unchecked_changes_leaves_out_the_version_bump() -> None:
    state = _bump_state("applied", "applied")
    failed = [i.model_copy(update={"llm_failed": True}) for i in state.impacts]

    assert unchecked_changes(state) == []
    assert unchecked_changes(state.model_copy(update={"impacts": failed})) == [CHANGE]


def test_a_version_bump_with_no_site_found_is_unchecked_like_any_change() -> None:
    """No edit and no request to verify then: only the model could have found the version."""
    state = _bump_state("applied", "applied")
    own = state.impacts[0].model_copy(update={"llm_failed": True, "call_sites": []})
    state = state.model_copy(update={"impacts": [own, state.impacts[1]]})

    [bump, _] = route_all(state, "pr")

    assert unchecked_changes(state) == [BUMP]
    assert (bump.action, bump.reasons) == ("skip", [UNCHECKED_SKIP_REASON])


def test_version_bump_never_rises_above_its_own_route() -> None:
    """A failed verification sends everything to an issue; autonomy still caps it."""
    failed = route_all(_bump_state("applied", "applied", passed=False), "pr")
    assert _actions(failed) == {BUMP: "issue", CHANGE: "issue"}
    capped = route_all(_bump_state("applied", "unresolved"), "issue")
    assert _actions(capped) == {BUMP: "issue", CHANGE: "issue"}


def test_changes_without_a_version_bump_route_as_before() -> None:
    state = _bump_state("applied", "applied", "unresolved")
    state = state.model_copy(update={"events": state.events[1:]})

    assert _actions(route_all(state, "pr", pending={"x": "u"})) == {CHANGE: "draft_pr"}


def test_nothing_ships_when_no_edit_can_move_the_version() -> None:
    """The other fixes are for a version the repo would still not send."""
    state = _bump_state("applied", "applied")
    stuck = ImpactReport(change_id=BUMP, unmovable_version="set it by hand")
    state = state.model_copy(update={"impacts": [stuck, *state.impacts[1:]]})

    decisions = route_all(state, "pr")

    assert _actions(decisions) == {BUMP: "issue", CHANGE: "issue"}
    assert [d.reasons for d in decisions] == [["set it by hand"]] * 2
    assert _actions(route_all(state, "report")) == {BUMP: "report", CHANGE: "report"}


def test_an_unaffected_change_stays_skipped_when_the_version_cannot_move() -> None:
    state = _bump_state("applied", "applied")
    impacts = [
        ImpactReport(change_id=BUMP, unmovable_version="set it by hand"),
        ImpactReport(change_id=CHANGE),
    ]

    decisions = route_all(state.model_copy(update={"impacts": impacts}), "pr")

    assert _actions(decisions) == {BUMP: "issue", CHANGE: "skip"}


# --- a version the code doesn't send ----------------------------------------------------

SEND_IT = "your code sends no Acme-Version: send 2026-11-01 when you merge this"


def _assumed_state(state: RunState) -> RunState:
    impacts = [i.model_copy(update={"assumed_version": SEND_IT}) for i in state.impacts]
    return state.model_copy(update={"impacts": impacts})


def test_a_fix_for_a_version_the_code_does_not_send_is_at_most_a_draft() -> None:
    state = _bump_state("not_present", "applied")
    assert _actions(route_all(state, "pr")) == {BUMP: "skip", CHANGE: "pr"}

    [bump, change] = route_all(_assumed_state(state), "pr")

    assert (bump.action, bump.reasons) == ("skip", [NO_PIN_REASON])
    assert (change.action, change.reasons) == ("draft_pr", [SEND_IT])


def test_a_feature_for_a_version_the_code_does_not_send_is_at_most_a_draft() -> None:
    state = _bump_state("not_present", "applied")
    feature = state.events[1].model_copy(update={"category": "feature"})
    state = state.model_copy(update={"events": [state.events[0], feature]})
    assert _actions(route_all(state, "pr"))[CHANGE] == "pr"

    [_, change] = route_all(_assumed_state(state), "pr")

    assert (change.action, change.reasons) == ("draft_pr", [SEND_IT])


def test_it_stays_a_draft_when_the_bump_is_already_handled() -> None:
    state = _assumed_state(_bump_state("applied", "applied"))
    state = state.model_copy(update={"events": state.events[1:], "impacts": state.impacts[1:]})

    [change] = route_all(state, "pr", pending={BUMP: "https://github.com/o/r/issues/1"})

    assert (change.action, change.reasons) == ("draft_pr", [SEND_IT])


def test_one_report_is_enough_for_every_change_of_the_release() -> None:
    state = _bump_state("not_present", "applied")
    [bump, change] = state.impacts
    state = state.model_copy(
        update={"impacts": [bump.model_copy(update={"assumed_version": SEND_IT}), change]}
    )

    assert _actions(route_all(state, "pr")) == {BUMP: "skip", CHANGE: "draft_pr"}


@pytest.mark.parametrize(
    ("autonomy", "passed", "action"),
    [("draft_pr", True, "draft_pr"), ("issue", True, "issue"), ("pr", False, "issue")],
)
def test_an_assumed_version_never_raises_the_action(
    autonomy: Autonomy, passed: bool, action: Action
) -> None:
    state = _assumed_state(_bump_state("not_present", "applied", passed=passed))

    assert _actions(route_all(state, autonomy))[CHANGE] == action


def test_an_unaffected_change_stays_skipped_when_the_version_is_assumed() -> None:
    state = _bump_state("not_present", "applied")
    impacts = [ImpactReport(change_id=i.change_id, assumed_version=SEND_IT) for i in state.impacts]

    decisions = route_all(state.model_copy(update={"impacts": impacts}), "pr")

    assert {d.action for d in decisions} == {"skip"}
