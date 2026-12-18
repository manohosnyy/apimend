from __future__ import annotations

from typing import Literal

import pytest

from apimend.memory.rebuild import rebuild
from apimend.memory.sync import (
    apply_tracked,
    handled_changes,
    has_pull_request,
    open_pull_requests,
    pending_outcomes,
    reproposed,
    with_item,
    with_outcome,
)
from apimend.models.memory import ItemRecord, Outcome, PRMeta, RepoMemory, TrackedItem

URL = "https://github.test/acme/shop/pull/{}"
CID = "x/y/z"


def tracked(
    number: int,
    *,
    state: Literal["open", "closed"] = "open",
    merged: bool = False,
    kind: Literal["pull_request", "issue"] = "pull_request",
    outcome: Outcome | None = None,
    digest: str | None = None,
    change_ids: list[str] | None = None,
    closed_at: str | None = None,
) -> TrackedItem:
    meta = PRMeta(
        release="r1",
        run_id="run",
        action="pr",
        change_ids=change_ids or [CID],
        change_digests={} if digest is None else {CID: digest},
        outcome=outcome,
    )
    return TrackedItem(
        number=number,
        kind=kind,
        state=state,
        merged=merged,
        url=URL.format(number),
        meta=meta,
        closed_at=closed_at,
    )


def closed_outcome(reason: str | None = None) -> Outcome:
    return Outcome(status="closed", reason=reason, learned=False)


def test_rebuild_equals_memory_built_run_by_run() -> None:
    pr1_closed = tracked(1, state="closed", outcome=closed_outcome("nope"))
    step = apply_tracked(RepoMemory(), [tracked(1)]).memory
    step = apply_tracked(step, [pr1_closed, tracked(2, kind="issue")]).memory
    assert rebuild([pr1_closed, tracked(2, kind="issue")]) == step


def test_github_state_wins_and_reopened_pr_loses_its_outcome() -> None:
    mem = apply_tracked(
        RepoMemory(), [tracked(1, state="closed", outcome=closed_outcome("x"))]
    ).memory
    assert mem.items["1"].outcome is not None
    res = apply_tracked(mem, [tracked(1, state="open", outcome=closed_outcome("x"))])
    assert res.memory.items["1"].state == "open"
    assert res.memory.items["1"].outcome is None
    assert [i.number for i in res.reopened] == [1]


def test_items_missing_from_tracked_are_kept() -> None:
    mem = apply_tracked(RepoMemory(), [tracked(1), tracked(2)]).memory
    res = apply_tracked(mem, [tracked(2, state="closed")])
    assert set(res.memory.items) == {"1", "2"}
    assert res.memory.items["1"] == mem.items["1"]
    assert res.memory.items["2"].state == "closed"
    assert res.reopened == []


@pytest.mark.parametrize(
    ("state", "merged", "item_digest", "current", "skipped"),
    [
        ("open", False, "aaa", "bbb", True),
        ("closed", True, "aaa", "bbb", True),
        ("closed", False, "aaa", "aaa", True),
        ("closed", False, None, "bbb", True),
        ("closed", False, "aaa", "bbb", False),
    ],
)
def test_handled_changes(
    state: Literal["open", "closed"],
    merged: bool,
    item_digest: str | None,
    current: str,
    skipped: bool,
) -> None:
    mem = apply_tracked(
        RepoMemory(), [tracked(1, state=state, merged=merged, digest=item_digest)]
    ).memory
    assert (CID in handled_changes(mem, {CID: current})) is skipped


def test_open_and_merged_reasons_name_the_item() -> None:
    mem = apply_tracked(RepoMemory(), [tracked(1)]).memory
    assert handled_changes(mem, {})[CID].reason == f"already handled in {URL.format(1)}"


def test_only_a_merged_pull_request_settles_a_change() -> None:
    """A version bump waits for every handled change that isn't in the code yet."""
    items = {
        "merged PR": tracked(1, state="closed", merged=True),
        "open PR": tracked(1),
        "open issue": tracked(1, kind="issue"),
        "closed issue": tracked(1, state="closed", kind="issue", digest="a"),
        "declined PR": tracked(1, state="closed", digest="a"),
    }
    settled = {
        name: handled_changes(apply_tracked(RepoMemory(), [item]).memory, {CID: "a"})[CID].settled
        for name, item in items.items()
    }

    assert settled == {
        "merged PR": True,
        "open PR": False,
        "open issue": False,
        "closed issue": False,
        "declined PR": False,
    }


def test_skip_reason_names_the_recorded_rejection() -> None:
    item = tracked(
        1, state="closed", outcome=closed_outcome("Team is dropping AcmePay"), digest="a"
    )
    handled = handled_changes(apply_tracked(RepoMemory(), [item]).memory, {CID: "a"})
    assert handled[CID].reason == (
        "closed without merging in https://github.test/acme/shop/pull/1: Team is dropping AcmePay"
    )
    assert handled[CID].url == URL.format(1)


def test_skip_reason_without_recorded_reason() -> None:
    mem = apply_tracked(RepoMemory(), [tracked(1, state="closed")]).memory
    assert handled_changes(mem, {CID: "a"})[CID].reason.endswith(": no reason recorded")


def test_issue_follows_the_same_rules_and_lowest_number_wins() -> None:
    mem = apply_tracked(
        RepoMemory(),
        [tracked(5, kind="issue"), tracked(3, state="closed", digest="a")],
    ).memory
    assert handled_changes(mem, {CID: "a"})[CID].url == URL.format(3)


def test_reproposed_returns_latest_closed_item_with_changed_digest() -> None:
    mem = apply_tracked(
        RepoMemory(),
        [tracked(1, state="closed", digest="a"), tracked(2, state="closed", digest="b")],
    ).memory
    assert reproposed(mem, {CID: "c"})[CID].number == 2
    assert reproposed(mem, {CID: "b"}) == {}  # handled by #2


def test_reproposed_skips_handled_changes() -> None:
    mem = apply_tracked(RepoMemory(), [tracked(1, state="closed", digest="a"), tracked(2)]).memory
    assert reproposed(mem, {CID: "c"}) == {}


def test_pending_outcomes_oldest_first_capped() -> None:
    items = [tracked(n, state="closed") for n in range(12, 0, -1)]
    items.append(tracked(20, state="closed", outcome=closed_outcome()))
    items.append(tracked(21, state="closed", kind="issue"))
    items.append(tracked(22))
    mem = apply_tracked(RepoMemory(), items).memory
    assert [r.number for r in pending_outcomes(mem)] == list(range(1, 11))
    assert [r.number for r in pending_outcomes(mem, limit=2)] == [1, 2]


def test_pending_outcomes_oldest_closed_first() -> None:
    items = [
        tracked(1, state="closed", closed_at="2026-12-03T09:00:00Z"),
        tracked(2, state="closed", closed_at="2026-11-01T09:00:00Z"),
        tracked(3, state="closed", closed_at="2026-12-01T09:00:00Z"),
        tracked(4, state="closed"),
    ]
    mem = apply_tracked(RepoMemory(), items).memory
    assert [r.number for r in pending_outcomes(mem)] == [4, 2, 3, 1]
    assert [r.number for r in pending_outcomes(mem, limit=2)] == [4, 2]


def test_outcomes_from_meta_blocks_are_scrubbed_again() -> None:
    # A hand-edited meta block passes the Outcome checks but not the scrubber's
    # credential and code checks.
    outcome = Outcome(
        status="closed",
        reason="The token is rotated monthly",
        rules=["Prefer httpx", "password is hunter2", "  Use Decimal  "],
        learned=True,
    )
    mem = apply_tracked(RepoMemory(), [tracked(1, state="closed", outcome=outcome)]).memory
    stored = mem.items["1"].outcome
    assert stored is not None
    assert stored.reason is None
    assert stored.rules == ["Prefer httpx", "Use Decimal"]
    assert stored.learned is True


def test_rescrub_drops_empty_rules() -> None:
    outcome = Outcome(status="closed", rules=["   ", "Prefer httpx"], learned=True)
    mem = apply_tracked(RepoMemory(), [tracked(1, state="closed", outcome=outcome)]).memory
    stored = mem.items["1"].outcome
    assert stored is not None
    assert stored.rules == ["Prefer httpx"]


def test_with_outcome_and_with_item_are_immutable_updates() -> None:
    mem = apply_tracked(RepoMemory(), [tracked(1, state="closed")]).memory
    out = with_outcome(mem, 1, closed_outcome("r"))
    assert mem.items["1"].outcome is None
    assert out.items["1"].outcome == closed_outcome("r")
    record: ItemRecord = ItemRecord.from_tracked(tracked(9))
    assert with_item(out, record).items["9"] == record


def test_open_pull_requests_lists_open_prs_of_the_changes_by_number() -> None:
    mem = rebuild(
        [
            tracked(5),
            tracked(2, change_ids=["other/change", CID]),
            tracked(3, state="closed"),
            tracked(4, state="closed", merged=True),
            tracked(6, kind="issue"),
            tracked(7, change_ids=["other/change"]),
        ]
    )
    assert [r.number for r in open_pull_requests(mem, {CID})] == [2, 5]
    assert open_pull_requests(mem, set[str]()) == []


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        (tracked(1), True),
        (tracked(1, state="closed", merged=True), True),
        (tracked(1, state="closed"), True),
        (tracked(1, kind="issue"), False),
        (tracked(1, change_ids=["other/change"]), False),
    ],
    ids=["open", "merged", "closed", "issue", "other change"],
)
def test_has_pull_request_counts_prs_of_the_changes_in_any_state(
    item: TrackedItem, expected: bool
) -> None:
    assert has_pull_request(rebuild([item]), {CID}) is expected
