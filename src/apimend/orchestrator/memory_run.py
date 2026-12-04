"""Repo memory in GitHub mode (design: spec §5.4, §5.7): load or rebuild, record the
outcomes of closed PRs, save with compare-and-swap, and pick a free branch name.

GitHub's live state is the truth; memory is a cache that can always be rebuilt from the
PR metadata. Unreadable memory, a failed body update, a model error and a lost save race
become run notes; any other GitHub error still fails the run.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal

from apimend.agents.liaison import OutcomeLearner
from apimend.errors import (
    AgentError,
    BudgetExceededError,
    GitHubError,
    MemoryConflictError,
    MemoryStoreError,
    SandboxError,
)
from apimend.log import get_logger
from apimend.memory.rebuild import rebuild
from apimend.memory.store import MemoryStore, Snapshot
from apimend.memory.sync import apply_tracked, pending_outcomes, with_outcome
from apimend.models import Outcome, RepoMemory
from apimend.models.memory import ItemRecord, TrackedItem
from apimend.tools import sandbox
from apimend.tools.github import GitHubClient

_log = get_logger("apimend.orchestrator.memory_run")

SAVE_ATTEMPTS = 3
_MAX_SUFFIX = 99


async def load_memory(
    store: MemoryStore, tracked: Sequence[TrackedItem], notes: list[str]
) -> tuple[RepoMemory, Snapshot | None]:
    """Memory synced with `tracked`, and the snapshot to save on top of. Missing or
    unreadable memory is rebuilt from the PR metadata."""
    base: Snapshot | None
    try:
        base = await store.load()
    except MemoryStoreError as err:
        notes.append(f"memory: state unreadable ({err}); rebuilt from PR metadata")
        base = Snapshot(RepoMemory(), err.revision) if err.revision is not None else None
        return rebuild(tracked), base
    if base is None:
        if tracked:
            notes.append("memory: no state branch yet; built from PR metadata")
        return rebuild(tracked), None
    return apply_tracked(base.memory, tracked).memory, base


async def record_outcomes(
    gh: GitHubClient,
    memory: RepoMemory,
    learner: OutcomeLearner | None,
    notes: list[str],
    *,
    tracked: Sequence[TrackedItem],
    write: bool,
) -> RepoMemory:
    """Spec §5.4: strip the outcome of reopened PRs, then record (and learn from) closed
    PRs that have none, at most ten. The PR body is written first (the recovery layer);
    an item whose body could not be written keeps no outcome this run. With `write`
    off, nothing is written and memory is returned as it is."""
    if not write:
        return memory
    items = {t.number: t for t in tracked}
    for item in tracked:
        if item.state == "open" and item.meta.outcome is not None:
            await _patch_meta(gh, item, None, notes)
    for record in pending_outcomes(memory):
        item = items.get(record.number)
        if item is None:  # kept from an earlier run but not listed now: no body to write
            _log.info("memory_run.outcome_deferred", number=record.number)
            continue
        outcome, learner = await _outcome(gh, record, learner, notes)
        if await _patch_meta(gh, item, outcome, notes):
            memory = with_outcome(memory, record.number, outcome)
    return memory


async def _outcome(
    gh: GitHubClient, record: ItemRecord, learner: OutcomeLearner | None, notes: list[str]
) -> tuple[Outcome, OutcomeLearner | None]:
    """The PR's outcome, and the learner to use for the next PR (None once the budget is
    used up: no model, model error or no budget all record `learned: false`)."""
    status: Literal["merged", "closed"] = "merged" if record.merged else "closed"
    unlearned = Outcome(status=status, learned=False)
    if learner is None:
        return unlearned, None
    comments = await gh.list_pr_comments(record.number)
    try:
        outcome, dropped = await learner.learn(
            merged=record.merged, title=f"API migration {record.release}", comments=comments
        )
    except BudgetExceededError:
        notes.append("memory: LLM budget used up; outcomes recorded without learning")
        return unlearned, None
    except AgentError as exc:
        notes.append(f"memory: could not learn from #{record.number} ({exc})")
        return unlearned, learner
    if dropped:
        notes.append(
            f"memory: dropped {dropped} learned item(s) from #{record.number} "
            "that looked like code or secrets"
        )
    return outcome, learner


async def _patch_meta(
    gh: GitHubClient, item: TrackedItem, outcome: Outcome | None, notes: list[str]
) -> bool:
    meta = item.meta.model_copy(update={"outcome": outcome})
    try:
        await gh.update_meta(item.number, item.body, meta)
    except GitHubError as exc:
        if outcome is None:
            notes.append(f"memory: outcome of reopened #{item.number} not removed ({exc})")
        else:
            notes.append(f"memory: outcome of #{item.number} not recorded ({exc})")
        return False
    return True


def reapply(before: RepoMemory, after: RepoMemory) -> Callable[[RepoMemory], RepoMemory]:
    """What this run changed (records that differ from `before`), as a function that
    puts those records on top of fresher memory."""
    changed = {k: v for k, v in after.items.items() if before.items.get(k) != v}

    def apply(fresh: RepoMemory) -> RepoMemory:
        return fresh.model_copy(update={"items": {**fresh.items, **changed}})

    return apply


async def save_memory(
    store: MemoryStore,
    memory: RepoMemory,
    base: Snapshot | None,
    changes: Callable[[RepoMemory], RepoMemory],
    notes: list[str],
) -> None:
    """Save with compare-and-swap. On a conflict, reload, re-apply `changes` to the fresh
    memory and retry; after `SAVE_ATTEMPTS` the save is given up with a note (the run's
    PRs carry their metadata, so the next run's sync catches up)."""
    for attempt in range(1, SAVE_ATTEMPTS + 1):
        try:
            await store.save(memory, base=base)
            return
        except MemoryConflictError:
            _log.info("memory_run.save_conflict", attempt=attempt)
            if attempt == SAVE_ATTEMPTS:
                break
        try:
            base = await store.load()
        except MemoryStoreError as err:
            # Replaced by this run's full memory; only a read revision can replace it.
            base = Snapshot(RepoMemory(), err.revision) if err.revision is not None else None
            continue
        memory = changes(base.memory if base is not None else RepoMemory())
    notes.append(f"memory: not saved after {SAVE_ATTEMPTS} conflicts; the next run catches up")


async def free_branch(gh: GitHubClient, repo: Path, release: str, reproposal: bool) -> str:
    """`apimend/<release>` for a first proposal (an existing local branch fails, as
    before). A re-proposal takes `apimend/<release>-r<N>`, N from 2, the first name that
    exists neither locally nor on GitHub."""
    branch = f"apimend/{release}"
    if not reproposal:
        await sandbox.check_new_branch(repo, branch)
        return branch
    for n in range(2, _MAX_SUFFIX + 1):
        candidate = f"{branch}-r{n}"
        try:
            await sandbox.check_new_branch(repo, candidate)
        except SandboxError:
            continue
        if await gh.get_ref(candidate) is None:
            return candidate
    raise SandboxError(f"no free branch name for {branch} up to -r{_MAX_SUFFIX}")
