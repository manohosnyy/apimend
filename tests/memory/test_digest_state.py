from __future__ import annotations

from typing import Literal

from apimend.memory.digest import adopted_changes, choose_digest, merge_digest
from apimend.memory.rebuild import rebuild
from apimend.memory.sync import apply_tracked, with_digest_issue
from apimend.models import MAX_DIGEST_ENTRIES, DigestEntry, DigestIssue, DigestState
from apimend.models.memory import ItemRecord, PRMeta, RepoMemory, TrackedItem
from apimend.tools.github import DIGEST_TITLE


def entry(
    change_id: str,
    *,
    published: str = "2026-11-01",
    summary: str = "s",
    first_seen_run: str = "run-1",
    adopted_in: int | None = None,
    release: str = "acmepay-2026-11-01",
) -> DigestEntry:
    return DigestEntry(
        change_id=change_id,
        provider="acmepay",
        release=release,
        published=published,
        change_digest="d",
        summary=summary,
        benefit="b",
        suggest_when="w",
        sites=["a.py:1"],
        first_seen_run=first_seen_run,
        adopted_in=adopted_in,
    )


def issue(
    number: int,
    digest: DigestState | None,
    state: Literal["open", "closed"] = "open",
    *,
    title: str = DIGEST_TITLE,
) -> DigestIssue:
    return DigestIssue(
        number=number, state=state, url=f"u/{number}", body="", digest=digest, title=title
    )


def merge(
    state: DigestState | None,
    fresh: list[DigestEntry],
    *,
    released: set[str] | None = None,
    adopted: dict[str, int] | None = None,
) -> DigestState:
    return merge_digest(
        state,
        fresh,
        release="acmepay-2026-11-01",
        released=released or set(),
        adopted=adopted or {},
    )


def test_merge_digest_refreshes_keeps_first_seen_and_drops_unused() -> None:
    old = DigestState(
        number=7,
        state="open",
        entries=[
            entry("a", summary="old", first_seen_run="run-1"),
            entry("b", first_seen_run="run-1"),
        ],
    )
    fresh = [entry("a", summary="new", first_seen_run="run-2")]

    merged = merge(old, fresh, released={"a", "b"})

    assert [e.change_id for e in merged.entries] == ["a"]
    assert merged.entries[0].summary == "new"
    assert merged.entries[0].first_seen_run == "run-1"
    assert (merged.number, merged.state) == (7, "open")


def test_merge_digest_keeps_other_releases_entries() -> None:
    old = DigestState(entries=[entry("z", release="acmepay-2026-10-01", published="2026-10-01")])

    merged = merge(old, [entry("a")], released={"a"})

    assert [e.change_id for e in merged.entries] == ["a", "z"]


def test_merge_digest_marks_adopted() -> None:
    old = DigestState(entries=[entry("a", adopted_in=3), entry("b", adopted_in=4)])

    merged = merge(old, [], adopted={"a": 9})

    by_id = {e.change_id: e.adopted_in for e in merged.entries}
    assert by_id == {"a": 9, "b": None}


def test_merge_digest_sorts_newest_release_first_and_caps_50() -> None:
    fresh = [entry(f"c{n:03d}", published=f"2026-01-{(n % 28) + 1:02d}") for n in range(60)]
    fresh.append(entry("old", published="2025-01-01"))

    merged = merge(None, fresh, released={e.change_id for e in fresh})

    assert len(merged.entries) == MAX_DIGEST_ENTRIES
    keys = [(e.published, e.change_id) for e in merged.entries]
    assert keys == sorted(keys, key=lambda k: (-int(k[0].replace("-", "")), k[1]))
    assert "old" not in {e.change_id for e in merged.entries}
    assert (merged.number, merged.state) == (None, "open")


def test_choose_digest_prefers_memory_number_then_highest() -> None:
    memory = RepoMemory(digest=DigestState(number=5, entries=[]))
    issues = [issue(5, None), issue(9, DigestState(entries=[])), issue(2, None)]

    chosen = choose_digest(issues, memory)
    assert chosen is not None
    assert chosen.number == 5

    chosen = choose_digest(issues[1:], memory)
    assert chosen is not None
    assert chosen.number == 9

    assert choose_digest([], memory) is None


def test_choose_digest_readable_block_then_digest_title() -> None:
    """F1: without memory's number, a readable block wins, then the digest title. An issue
    that only quotes the prefix under another title is never chosen unless memory names it."""
    empty = RepoMemory()
    readable = issue(3, DigestState(entries=[]), title="Renamed by a person")
    titled = issue(7, None)
    quoting = issue(9, None, title="Docs")

    chosen = choose_digest([readable, titled, quoting], empty)
    assert chosen is not None
    assert chosen.number == 3

    chosen = choose_digest([titled, quoting], empty)
    assert chosen is not None
    assert chosen.number == 7

    assert choose_digest([quoting], empty) is None

    named = RepoMemory(digest=DigestState(number=9, entries=[]))
    chosen = choose_digest([readable, titled, quoting], named)
    assert chosen is not None
    assert chosen.number == 9


def _pr(number: int, ids: list[str], state: Literal["open", "closed"], merged: bool) -> ItemRecord:
    return ItemRecord(
        number=number,
        kind="pull_request",
        state=state,
        merged=merged,
        url=f"u/{number}",
        release="r",
        action="pr",
        change_ids=ids,
    )


def test_adopted_changes_open_or_merged_highest_number() -> None:
    records = [
        _pr(1, ["a"], "open", False),
        _pr(4, ["a", "b"], "closed", True),
        _pr(6, ["c"], "closed", False),
    ]
    issue_rec = _pr(8, ["d"], "open", False).model_copy(update={"kind": "issue"})
    memory = RepoMemory(items={str(r.number): r for r in [*records, issue_rec]})

    assert adopted_changes(memory) == {"a": 4, "b": 4}


def _tracked(number: int) -> TrackedItem:
    return TrackedItem(
        number=number,
        kind="pull_request",
        state="open",
        merged=False,
        url=f"u/{number}",
        body="",
        meta=PRMeta(release="r", run_id="x", action="pr", change_ids=["a"]),
    )


def test_rebuild_restores_digest_exactly() -> None:
    written = DigestState(number=12, state="open", entries=[entry("a", adopted_in=3), entry("b")])

    rebuilt = rebuild([], issue(12, written))

    assert rebuilt.digest == written


def test_rebuild_takes_number_and_state_from_github() -> None:
    written = DigestState(number=1, state="open", entries=[entry("a")])

    rebuilt = rebuild([], issue(12, written, "closed"))

    assert rebuilt.digest == DigestState(number=12, state="closed", entries=written.entries)


def test_rebuild_unreadable_block_gives_empty_entries() -> None:
    assert rebuild([], issue(12, None, "closed")).digest == DigestState(
        number=12, state="closed", entries=[]
    )


def test_rebuild_without_digest_issue_has_no_digest() -> None:
    assert rebuild([_tracked(1)]).digest is None


def test_apply_tracked_digest_cases() -> None:
    mem = RepoMemory(digest=DigestState(number=12, state="open", entries=[entry("a")]))

    # Unreadable block, same number: keep entries, state from GitHub.
    kept = apply_tracked(mem, [], issue(12, None, "closed")).memory.digest
    assert kept == DigestState(number=12, state="closed", entries=[entry("a")])

    # Unreadable block, other number: empty entries.
    other = apply_tracked(mem, [], issue(13, None)).memory.digest
    assert other == DigestState(number=13, state="open", entries=[])

    # Unreadable block, memory digest has no number: nothing matches, entries start empty.
    unnumbered = RepoMemory(digest=DigestState(number=None, entries=[entry("a")]))
    assert apply_tracked(unnumbered, [], issue(12, None)).memory.digest == DigestState(
        number=12, state="open", entries=[]
    )

    # Readable block: the block's entries, GitHub's number and state.
    block = DigestState(number=1, entries=[entry("b")])
    fresh = apply_tracked(mem, [], issue(13, block, "closed")).memory.digest
    assert fresh == DigestState(number=13, state="closed", entries=[entry("b")])

    # No digest issue: unchanged.
    assert apply_tracked(mem, [], None).memory.digest == mem.digest


def test_with_digest_issue_applies_the_chosen_issue_to_loaded_memory() -> None:
    mem = RepoMemory(
        items={"1": _pr(1, ["x"], "open", False)},
        digest=DigestState(number=12, state="open", entries=[entry("a")]),
    )

    closed = with_digest_issue(mem, issue(12, None, "closed"))

    assert closed.items == mem.items
    assert closed.digest == DigestState(number=12, state="closed", entries=[entry("a")])
    assert with_digest_issue(mem, None) == mem
    assert with_digest_issue(mem, issue(12, None)) == apply_tracked(mem, [], issue(12, None)).memory
