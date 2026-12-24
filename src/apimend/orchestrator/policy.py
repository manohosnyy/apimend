"""Action routing (design doc §4, manifest spec §3 and §7).

Each change gets the **most conservative** of four caps: its `fixability`, the
manifest's trust tier, the Verifier's result for that change, and the repo's
`autonomy`. Nothing here ever merges: `pr` is the most a change can get.

A change with no call sites is `skip`, unless it is a webhook change whose analysis
left notes: handler references the resolver saw but could not follow (an imported
table value, a lambda). That is not an all-clear, so it goes to a person as an
`issue` (still capped by `autonomy`). A change the model didn't finish checking
(`unchecked_changes`) stays `skip`, but its reason says so.

A release-wide version bump (`is_version_bump`) is routed after the rest: `skip` when
the code pins no version, and at most a draft PR, naming what is left, while any other
change of the release is not yet in the code (design doc, decisions log).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Literal

from apimend.models import (
    Action,
    AnyOperation,
    Autonomy,
    BumpVersionSpec,
    ChangeEvent,
    Decision,
    ImpactReport,
    Patch,
    RunState,
    VerificationReport,
    WebhookRef,
)
from apimend.registry.kinds import load_kinds

ACTION_ORDER: tuple[Action, ...] = ("skip", "report", "digest", "issue", "draft_pr", "pr")


def most_conservative(actions: Iterable[Action]) -> Action:
    return min(actions, key=ACTION_ORDER.index)


def _fixability_cap(event: ChangeEvent) -> tuple[Action, str]:
    if event.fixability == "auto":
        return "pr", "fixability `auto`"
    if event.fixability == "assisted":
        return "draft_pr", "fixability `assisted`: at most a draft PR"
    return "issue", "fixability `report_only`: no code fix exists"


AUTH_FLOW_REASON = "auth flow change: draft PR at most, human review required (manifest spec §11)"


def _kind_cap(event: ChangeEvent) -> tuple[Action, str] | None:
    """The cap of a registry kind's `max_fixability` (`kinds.yaml`), whatever the manifest
    says: manifest spec §11 holds for a manifest that never ran registry CI. oasdiff kinds,
    unknown kinds and kinds with no ceiling have none."""
    kind = load_kinds().registry_kind(event.kind)
    if kind is None or kind.max_fixability is None or kind.max_fixability == "auto":
        return None
    if kind.max_fixability == "assisted":
        reason = (
            AUTH_FLOW_REASON
            if kind.kind == "auth-flow-changed"
            else f"kind `{kind.kind}`: at most a draft PR"
        )
        return "draft_pr", reason
    return "issue", f"kind `{kind.kind}`: no code fix exists"


def _trust_cap(event: ChangeEvent) -> tuple[Action, str]:
    if event.provenance == "generated":
        return "draft_pr", "trust tier `generated`: capped at draft PR"
    return "pr", f"trust tier `{event.provenance}`"


def trust_cap(event: ChangeEvent) -> Action:
    """The cap of the event's trust tier alone: the release's, the same for every change."""
    return _trust_cap(event)[0]


def manifest_cap(event: ChangeEvent) -> Action:
    """The most a change can get from its manifest alone: its fixability, its kind's
    ceiling and the trust tier. Publish recomputes it without trusting prepare."""
    kind_cap = _kind_cap(event)
    caps = [_fixability_cap(event), *([kind_cap] if kind_cap else []), _trust_cap(event)]
    return most_conservative(cap for cap, _reason in caps)


def _llm_cap(event: ChangeEvent, patch: Patch | None, llm_found: bool) -> tuple[Action, str]:
    """A release has one PR, so any LLM edit in the patch makes every change in it a
    draft, even one whose own sites only a codemod touched."""
    outcomes = patch.outcomes if patch else []
    llm_edited = patch is not None and patch.llm_edits
    if (
        llm_found
        or llm_edited
        or any(o.by == "llm" and o.change_id == event.change_id for o in outcomes)
    ):
        return "draft_pr", "LLM-assisted change: reviewed as a draft PR"
    return "pr", "no LLM involvement"


def _needs_critic(patch: Patch) -> bool:
    """Whether the patch holds LLM work: claimed LLM edits or any LLM edit at all."""
    return patch.llm_edits or any(
        o.by == "llm" and o.status != "unresolved" for o in patch.outcomes
    )


def _verifier_cap(
    event: ChangeEvent, patch: Patch | None, verification: VerificationReport | None
) -> tuple[Action, str]:
    outcomes = [o for o in (patch.outcomes if patch else []) if o.change_id == event.change_id]
    if not any(o.status == "applied" for o in outcomes):
        return "issue", "no call site could be rewritten automatically"
    if patch is not None and _needs_critic(patch):
        critic = verification.check("critic") if verification is not None else None
        if critic is None or critic.status != "passed":
            return "issue", "LLM edit not accepted by the Critic"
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
    llm_found: bool = False,
    unfollowed: Sequence[str] = (),
    assumed: str | None = None,
    unchecked: bool = False,
) -> Decision:
    """The action for one change and the reasons that bound it. `unfollowed`: the
    change's `unfollowed_notes`. `assumed`: the release's `assumed_version`.
    `unchecked`: it is one of the run's `unchecked_changes`."""
    if call_sites == 0 and unfollowed:
        n = len(unfollowed)
        noun = "handler reference" if n == 1 else "handler references"
        caps: list[tuple[Action, str]] = [
            ("issue", f"no call sites found, but {n} {noun} could not be followed (see notes)"),
            (autonomy, f"autonomy `{autonomy}`"),
        ]
        return _decision(event, caps)
    if call_sites == 0:
        reason = UNCHECKED_SKIP_REASON if unchecked else "no affected call sites"
        return Decision(change_id=event.change_id, action="skip", reasons=[reason])
    kind_cap = _kind_cap(event)
    caps: list[tuple[Action, str]] = [
        _fixability_cap(event),
        *([kind_cap] if kind_cap else []),
        _trust_cap(event),
        _llm_cap(event, patch, llm_found),
        _verifier_cap(event, patch, verification),
        *([("draft_pr", assumed)] if assumed is not None else []),
        (autonomy, f"autonomy `{autonomy}`"),
    ]
    return _decision(event, caps)


def route_feature(
    event: ChangeEvent,
    *,
    call_sites: int,
    adoption: Literal["off", "digest", "pr"],
    autonomy: Autonomy,
) -> Decision:
    """The action for a `category: feature` change (spec §7.1), capped by `autonomy`.
    `pr` is a candidate for the feature pass, not a verdict: a failed fix lands in the
    digest."""
    if call_sites == 0:
        return Decision(change_id=event.change_id, action="skip", reasons=["feature not used here"])
    routed: dict[str, tuple[Action, str]] = {
        "off": ("skip", "adoption `off`"),
        "digest": ("digest", "adoption `digest`"),
        "pr": ("pr", "adoption `pr`: feature pass"),
    }
    return _decision(event, [routed[adoption], (autonomy, f"autonomy `{autonomy}`")])


def _decision(event: ChangeEvent, caps: Sequence[tuple[Action, str]]) -> Decision:
    action = most_conservative(cap for cap, _reason in caps)
    reasons = [reason for cap, reason in caps if cap == action]
    return Decision(change_id=event.change_id, action=action, reasons=reasons)


def unfollowed_notes(event: ChangeEvent, impact: ImpactReport | None) -> list[str]:
    """The notes of a webhook change's analysis: handler references the resolver saw
    but could not follow. Other changes' notes (an LLM pass that stopped) don't count."""
    # `"*"` is no webhook, so its notes (LLM pass stopped) don't count here either.
    if impact is None or not isinstance(event.operation, WebhookRef):
        return []
    return list(impact.notes)


def unfollowed_in(state: RunState) -> list[str]:
    """Every change's `unfollowed_notes`, as `<change id>: <note>` (the run-note form)."""
    impacts = {r.change_id: r for r in state.impacts}
    return [
        f"{event.change_id}: {note}"
        for event in state.events
        for note in unfollowed_notes(event, impacts.get(event.change_id))
    ]


def is_version_bump(event: ChangeEvent) -> bool:
    """A release-wide version bump: an `operation: "*"` change of `bump_version`s only."""
    return (
        isinstance(event.operation, AnyOperation)
        and bool(event.transforms)
        and all(isinstance(t, BumpVersionSpec) for t in event.transforms)
    )


def unchecked_changes(state: RunState) -> list[str]:
    """The changes whose model check stopped before it finished, in run order: a call they
    break may be missing. A version bump with a site doesn't count: its edit is a search for
    the old version, and the Verifier checks the requests. With no site neither runs."""
    bumps = {e.change_id for e in state.events if is_version_bump(e)}
    return [
        i.change_id
        for i in state.impacts
        if i.llm_failed and not (i.change_id in bumps and i.call_sites)
    ]


UNCHECKED_SKIP_REASON = "no call sites found, but the model did not finish checking this change"
NO_PIN_REASON = "the code doesn't pin the version this release starts from: nothing to bump"
UNSENT_BUMP_REASON = (
    "version bump: no test request sent the new version, so only the source was checked"
)
UNSCANNED_REASON = (
    "version bump: the scan can't follow the client or object these calls are made on: "
)
UNCHECKED_REASON = (
    "version bump: the model did not finish checking these changes, so a call they break "
    "may be missing; check your code for them before you merge: "
)


def _version_bump_decisions(
    state: RunState, decisions: list[Decision], pending: Mapping[str, str], autonomy: Autonomy
) -> list[Decision]:
    """Route a release's version bump after its other changes. Every site `not_present`:
    `skip`. Otherwise, while another change is not in the code (routed outside the PR,
    left with `unresolved` sites, or handled by an item in `pending` that is no merged
    PR), the bump is at most a draft PR whose reason names them: the PR's fixes are only
    right on the new version, and the rest breaks on it. So it is when no test request sent
    the new version, when calls the release may break look made on an SDK client
    or object the scan can't follow, or when the model didn't finish checking another change
    (`llm_failed`). When no edit can move the version
    (`unmovable_version`), the bump and every change that had a PR get an issue instead:
    their fixes are for a version the repo doesn't send."""
    bumps = {e.change_id for e in state.events if is_version_bump(e)}
    if not bumps:
        return decisions
    outcomes = state.patch.outcomes if state.patch else []
    unresolved = {o.change_id for o in outcomes if o.status == "unresolved"}
    blockers = [
        d.change_id
        for d in decisions
        if d.change_id not in bumps
        and d.action != "skip"
        and (d.action not in ("pr", "draft_pr") or d.change_id in unresolved)
    ]
    blockers += [f"{cid} ({url})" for cid, url in pending.items() if cid not in bumps]
    stuck = next((i.unmovable_version for i in state.impacts if i.unmovable_version), None)
    if stuck is not None:
        held = most_conservative(("issue", autonomy))
        return [
            Decision(change_id=d.change_id, action=held, reasons=[stuck])
            if d.change_id in bumps or d.action in ("pr", "draft_pr")
            else d
            for d in decisions
        ]
    unscanned = {i.change_id: i.unscanned_calls for i in state.impacts}
    unchecked = unchecked_changes(state)
    from_source = state.verification.bumps_from_source if state.verification else []
    routed: list[Decision] = []
    for decision in decisions:
        if decision.change_id in bumps:
            own = [o for o in outcomes if o.change_id == decision.change_id]
            if own and all(o.status == "not_present" for o in own):
                decision = Decision(
                    change_id=decision.change_id, action="skip", reasons=[NO_PIN_REASON]
                )
            elif decision.action in ("pr", "draft_pr"):
                reasons: list[str] = []
                if decision.change_id in from_source:
                    reasons.append(UNSENT_BUMP_REASON)
                if calls := unscanned.get(decision.change_id):
                    reasons.append(UNSCANNED_REASON + ", ".join(calls))
                if unchecked:
                    reasons.append(UNCHECKED_REASON + ", ".join(unchecked))
                if blockers:
                    listed = ", ".join(blockers)
                    reasons.append(f"version bump: merge only once the code is migrated: {listed}")
                if reasons:
                    decision = Decision(
                        change_id=decision.change_id,
                        action="draft_pr",
                        reasons=[*decision.reasons, *reasons],
                    )
        routed.append(decision)
    return routed


def route_all(
    state: RunState, autonomy: Autonomy, *, pending: Mapping[str, str] | None = None
) -> list[Decision]:
    """`route` for every change of a run. `pending`: change ids of the release already
    handled by an item that is not a merged PR (id -> its URL), for the version bump."""
    impacts = {r.change_id: r for r in state.impacts}
    sites = {r.change_id: len(r.call_sites) for r in state.impacts}
    llm_found = {
        r.change_id for r in state.impacts if any(s.found_by == "llm" for s in r.call_sites)
    }
    # The fixes of a release are for its new version, so what holds for one holds for all.
    assumed = next((i.assumed_version for i in state.impacts if i.assumed_version), None)
    unchecked = unchecked_changes(state)
    decisions = [
        route(
            event,
            call_sites=sites.get(event.change_id, 0),
            patch=state.patch,
            verification=state.verification,
            autonomy=autonomy,
            llm_found=event.change_id in llm_found,
            unfollowed=unfollowed_notes(event, impacts.get(event.change_id)),
            assumed=assumed,
            unchecked=event.change_id in unchecked,
        )
        for event in state.events
    ]
    return _version_bump_decisions(state, decisions, pending or {}, autonomy)
