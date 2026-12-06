"""Digest state: which digest issue counts, and how this run's entries merge into it.

Pure functions; the digest issue is the API-opportunities issue (spec §7.1).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence

from apimend.models.memory import (
    MAX_DIGEST_ENTRIES,
    DigestEntry,
    DigestIssue,
    DigestState,
    RepoMemory,
)
from apimend.tools.github import DIGEST_TITLE


def choose_digest(issues: Sequence[DigestIssue], memory: RepoMemory) -> DigestIssue | None:
    """The issue numbered in `memory.digest` if listed (even with an unreadable block:
    the number identifies it), else the highest-numbered issue with a readable block,
    else the highest-numbered issue titled `DIGEST_TITLE` (its block removed or broken),
    else None. An issue that only quotes the digest marker under another title is never
    chosen unless memory names it."""
    if memory.digest is not None and memory.digest.number is not None:
        for issue in issues:
            if issue.number == memory.digest.number:
                return issue
    readable = [issue for issue in issues if issue.digest is not None]
    titled = [issue for issue in issues if issue.title == DIGEST_TITLE]
    return max(readable or titled, key=lambda issue: issue.number, default=None)


def merge_digest(
    state: DigestState | None,
    fresh: Sequence[DigestEntry],
    *,
    release: str,
    released: Collection[str],
    adopted: Mapping[str, int],
) -> DigestState:
    """`state` with this run's `fresh` entries folded in. A fresh entry replaces the old
    one with the same change id but keeps its `first_seen_run`. Old entries whose change
    id is in `released` (this run's feature changes) but not in `fresh` are dropped: the
    feature is no longer used here. All other old entries stay. `adopted_in` is reset from
    `adopted` for every entry. Sorted newest `published` first, then by change id, and
    capped at `MAX_DIGEST_ENTRIES`. `number` and `state` come from `state`.

    `release` names this run's release. Entries carry their own release, so the merge
    does not need it; it is kept in the signature for callers and logging symmetry."""
    del release
    old = {e.change_id: e for e in (state.entries if state else [])}
    merged: dict[str, DigestEntry] = {}
    fresh_ids = {e.change_id for e in fresh}
    for change_id, entry in old.items():
        if change_id not in fresh_ids and change_id not in released:
            merged[change_id] = entry
    for entry in fresh:
        previous = old.get(entry.change_id)
        if previous is not None:
            entry = entry.model_copy(update={"first_seen_run": previous.first_seen_run})
        merged[entry.change_id] = entry
    entries = [
        e.model_copy(update={"adopted_in": adopted.get(e.change_id)}) for e in merged.values()
    ]
    entries.sort(key=lambda e: e.change_id)
    entries.sort(key=lambda e: e.published, reverse=True)
    return DigestState(
        number=None if state is None else state.number,
        state="open" if state is None else state.state,
        entries=entries[:MAX_DIGEST_ENTRIES],
    )


def adopted_changes(memory: RepoMemory) -> dict[str, int]:
    """Change id to the number of an open or merged PR that lists it (highest number wins)."""
    adopted: dict[str, int] = {}
    for record in memory.items.values():
        if record.kind != "pull_request" or not (record.state == "open" or record.merged):
            continue
        for change_id in record.change_ids:
            adopted[change_id] = max(adopted.get(change_id, 0), record.number)
    return adopted
