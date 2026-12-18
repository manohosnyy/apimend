"""Fold GitHub's tracked PRs and issues into repo memory, and decide what is already handled.

Pure functions: GitHub's live state always wins; nothing here does I/O.
"""

from __future__ import annotations

from collections.abc import Container, Mapping, Sequence
from dataclasses import dataclass

from apimend.models.memory import (
    DigestIssue,
    DigestState,
    ItemRecord,
    Outcome,
    RepoMemory,
    TrackedItem,
)
from apimend.tools.memory_text import REASON_LIMIT, RULE_LIMIT, clean_text


@dataclass(frozen=True)
class SyncResult:
    memory: RepoMemory
    reopened: list[TrackedItem]


@dataclass(frozen=True)
class Handled:
    url: str
    reason: str
    # Handled by a merged PR: the change is in the code. An open PR, an issue or a closed
    # item is not, so a release's version bump waits for it (orchestrator/policy.py).
    settled: bool = False


def apply_tracked(
    memory: RepoMemory, tracked: Sequence[TrackedItem], digest: DigestIssue | None = None
) -> SyncResult:
    """Every tracked item replaces its record. Records absent from `tracked` are kept, so a
    truncated page of results never erases memory. An open item whose meta still carries an
    outcome was reopened: memory drops the outcome and the item is returned for body cleanup.
    Outcomes read back from meta blocks are scrubbed again: anyone who can edit a body can
    write one. A digest issue sets `memory.digest` (see `with_digest_issue`)."""
    items = dict(memory.items)
    reopened: list[TrackedItem] = []
    for item in tracked:
        record = ItemRecord.from_tracked(item)
        if item.state == "open" and record.outcome is not None:
            reopened.append(item)
            record = record.model_copy(update={"outcome": None})
        elif record.outcome is not None:
            record = record.model_copy(update={"outcome": _rescrub(record.outcome)})
        items[str(item.number)] = record
    synced = with_digest_issue(memory.model_copy(update={"items": items}), digest)
    return SyncResult(memory=synced, reopened=reopened)


def with_digest_issue(memory: RepoMemory, issue: DigestIssue | None) -> RepoMemory:
    """`memory.digest` set from the digest issue: its block's entries, with number and
    state from GitHub. An unreadable block keeps memory's entries when the number
    matches, else starts empty. Without an issue, memory is returned as it is."""
    if issue is None:
        return memory
    return memory.model_copy(update={"digest": _digest_state(memory.digest, issue)})


def _digest_state(current: DigestState | None, issue: DigestIssue) -> DigestState:
    if issue.digest is not None:
        entries = issue.digest.entries
    elif current is not None and current.number == issue.number:
        entries = current.entries
    else:
        entries = []
    return DigestState(number=issue.number, state=issue.state, entries=entries)


def _rescrub(outcome: Outcome) -> Outcome:
    """The outcome with any reason or rule the memory scrubber refuses dropped."""
    reason = None if outcome.reason is None else clean_text(outcome.reason, limit=REASON_LIMIT)
    rules = [clean_text(rule, limit=RULE_LIMIT) for rule in outcome.rules]
    return outcome.model_copy(
        update={"reason": reason, "rules": [rule for rule in rules if rule is not None]}
    )


def pending_outcomes(
    memory: RepoMemory, *, limit: int = 10, among: Container[int] | None = None
) -> list[ItemRecord]:
    """Closed PRs with no recorded outcome, oldest closed first (by `closed_at`, then
    number; a record without `closed_at` sorts first), at most `limit`. With `among`, only
    those numbers count, before the limit (records GitHub no longer lists must not take the
    places of ones it does)."""
    pending = [
        r
        for r in memory.items.values()
        if r.kind == "pull_request"
        and r.state == "closed"
        and r.outcome is None
        and (among is None or r.number in among)
    ]
    pending.sort(key=lambda r: (r.closed_at or "", r.number))
    return pending[:limit]


def with_outcome(memory: RepoMemory, number: int, outcome: Outcome) -> RepoMemory:
    record = memory.items[str(number)]
    return with_item(memory, record.model_copy(update={"outcome": outcome}))


def with_item(memory: RepoMemory, record: ItemRecord) -> RepoMemory:
    return memory.model_copy(update={"items": {**memory.items, str(record.number): record}})


def _by_number(memory: RepoMemory) -> list[ItemRecord]:
    return sorted(memory.items.values(), key=lambda r: r.number)


def _digest_changed(record: ItemRecord, change_id: str, digests: Mapping[str, str]) -> bool:
    old = record.change_digests.get(change_id)
    current = digests.get(change_id)
    return old is not None and current is not None and old != current


def _handled_by(record: ItemRecord, change_id: str, digests: Mapping[str, str]) -> Handled | None:
    if record.state == "open" or record.merged:
        return Handled(
            url=record.url,
            reason=f"already handled in {record.url}",
            settled=record.kind == "pull_request" and record.merged,
        )
    if _digest_changed(record, change_id, digests):
        return None
    reason = record.outcome.reason if record.outcome and record.outcome.reason else None
    return Handled(
        url=record.url,
        reason=f"closed without merging in {record.url}: {reason or 'no reason recorded'}",
    )


def handled_changes(memory: RepoMemory, digests: Mapping[str, str]) -> dict[str, Handled]:
    """Spec §5.5: change ids to skip. Open or merged items handle a change; a closed item
    does too unless its recorded digest differs from the current manifest's (or is absent:
    a v1 item reads as unchanged). The first handling item by ascending number wins."""
    handled: dict[str, Handled] = {}
    for record in _by_number(memory):
        for change_id in record.change_ids:
            if change_id in handled:
                continue
            result = _handled_by(record, change_id, digests)
            if result is not None:
                handled[change_id] = result
    return handled


def open_pull_requests(memory: RepoMemory, change_ids: Container[str]) -> list[ItemRecord]:
    """Open apimend PRs that carry any of `change_ids`, by ascending number."""
    return [
        record
        for record in _by_number(memory)
        if record.kind == "pull_request" and record.state == "open"
        if any(cid in change_ids for cid in record.change_ids)
    ]


def has_pull_request(memory: RepoMemory, change_ids: Container[str]) -> bool:
    """Whether any apimend PR, open, merged or closed, carries one of `change_ids`."""
    return any(
        record.kind == "pull_request" and any(cid in change_ids for cid in record.change_ids)
        for record in memory.items.values()
    )


def reproposed(memory: RepoMemory, digests: Mapping[str, str]) -> dict[str, ItemRecord]:
    """Unhandled change ids that have a closed item with a different digest: the most recent
    such item, for the "re-proposed: the manifest changed since #N was closed" note."""
    handled = handled_changes(memory, digests)
    result: dict[str, ItemRecord] = {}
    for record in _by_number(memory):
        if record.state != "closed":
            continue
        for change_id in record.change_ids:
            if change_id not in handled and _digest_changed(record, change_id, digests):
                result[change_id] = record
    return result
