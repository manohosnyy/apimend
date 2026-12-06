"""Repo memory in GitHub mode (design: spec §5.4, §5.7): load or rebuild, record the
outcomes of closed PRs, save with compare-and-swap, and pick a free branch name.

GitHub's live state is the truth; memory is a cache that can always be rebuilt from the
PR metadata. Unreadable memory, a failed body update, a model error and a lost save race
become run notes; any other GitHub error still fails the run.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from pathlib import Path
from typing import Literal, NamedTuple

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
from apimend.models import Outcome, RepoMemory, ReviewComment
from apimend.models.memory import DigestState, ItemRecord, TrackedItem
from apimend.tools import sandbox
from apimend.tools.github import GitHubClient

_log = get_logger("apimend.orchestrator.memory_run")

SAVE_ATTEMPTS = 3
_MAX_SUFFIX = 99


class Loaded(NamedTuple):
    memory: RepoMemory  # synced with GitHub
    base: Snapshot | None  # what to save on top of
    unreadable: bool  # the stored memory was unreadable: save even if nothing changed


async def load_memory(
    store: MemoryStore,
    tracked: Sequence[TrackedItem],
    notes: list[str],
) -> Loaded:
    """Memory synced with `tracked`, and the snapshot to save on top of. Missing or
    unreadable memory is rebuilt from the PR metadata. The digest issue is applied
    afterwards (`with_digest_issue`): choosing it needs the loaded memory."""
    base: Snapshot | None
    try:
        base = await store.load()
    except MemoryStoreError as err:
        notes.append(f"memory: state unreadable ({err}); rebuilt from PR metadata")
        base = Snapshot(RepoMemory(), err.revision) if err.revision is not None else None
        return Loaded(rebuild(tracked), base, unreadable=True)
    if base is None:
        if tracked:
            notes.append("memory: no state branch yet; built from PR metadata")
        return Loaded(rebuild(tracked), None, unreadable=False)
    return Loaded(apply_tracked(base.memory, tracked).memory, base, unreadable=False)


async def record_outcomes(
    gh: GitHubClient,
    memory: RepoMemory,
    learner: OutcomeLearner | None,
    notes: list[str],
    *,
    tracked: Sequence[TrackedItem],
    write: bool,
) -> tuple[RepoMemory, set[int]]:
    """Spec §5.4: strip the outcome of reopened PRs, then record (and learn from) closed
    PRs that have none, at most ten. The PR body is written first (the recovery layer);
    an item whose body could not be written keeps no outcome this run. Returns the
    memory and the numbers whose outcome this run recorded or removed. With `write` off,
    nothing is written and memory is returned as it is."""
    changed: set[int] = set()
    if not write:
        return memory, changed
    items = {t.number: t for t in tracked}
    reopened = [t for t in tracked if t.state == "open" and t.meta.outcome is not None]
    for item in reopened:
        if await _patch_meta(gh, item, None, notes):
            changed.add(item.number)
    # Only listed items have a body to write; the rest wait until GitHub lists them.
    for record in pending_outcomes(memory, among=items):
        outcome, learner = await _outcome(gh, record, learner, notes)
        if outcome is None:
            continue  # left pending: a later run records it
        if await _patch_meta(gh, items[record.number], outcome, notes):
            memory = with_outcome(memory, record.number, outcome)
            changed.add(record.number)
    return memory, changed


async def _outcome(
    gh: GitHubClient, record: ItemRecord, learner: OutcomeLearner | None, notes: list[str]
) -> tuple[Outcome | None, OutcomeLearner | None]:
    """The PR's outcome, and the learner to use for the next PR. Without a learner, or
    when the model fails, the outcome is `learned: false`; only `BudgetExceededError`
    stops learning for the later PRs of the run (the returned learner is None). When a
    commenter's write access can't be checked, the outcome is None: outcomes are learned
    once, so the PR stays pending for a later run instead of being learned from nothing."""
    status: Literal["merged", "closed"] = "merged" if record.merged else "closed"
    unlearned = Outcome(status=status, learned=False)
    if learner is None:
        return unlearned, None
    comments: list[ReviewComment] = []
    unknown: set[str] = set()
    for comment in await gh.list_pr_comments(record.number):
        access = await gh.write_access(comment.author)
        if access is None:
            unknown.add(comment.author)
        elif access:
            comments.append(comment)
        else:
            _log.info(
                "memory.comment_ignored",
                pr=record.number,
                comment=comment.id,
                reason="no write access",
            )
    if unknown:
        _log.warning("memory.permission_unknown", pr=record.number, logins=len(unknown))
        notes.append(
            f"memory: could not check commenter permissions for #{record.number}; "
            "outcome left for a later run"
        )
        return None, learner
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
    update: dict[str, object] = {"outcome": outcome}
    if outcome is not None:
        update["version"] = 2  # a v1 block cannot carry an outcome
    meta = item.meta.model_copy(update=update)
    try:
        await gh.update_meta(item.number, item.body, meta)
    except GitHubError as exc:
        if outcome is None:
            notes.append(f"memory: outcome of reopened #{item.number} not removed ({exc})")
        else:
            notes.append(f"memory: outcome of #{item.number} not recorded ({exc})")
        return False
    return True


def reapply(
    memory: RepoMemory, numbers: Collection[int], *, digest: DigestState | None = None
) -> Callable[[RepoMemory], RepoMemory]:
    """Spec §5.2: what this run changed (the records `numbers` of `memory`: items it
    opened, outcomes it recorded or stripped), as a function that puts those records on
    top of fresher memory. Sync-only updates are not re-applied: the fresh memory is a
    valid cache and the next run syncs it. With `digest`, the digest state this run wrote
    is put on the fresh memory too."""
    changed = {str(n): memory.items[str(n)] for n in numbers}

    def apply(fresh: RepoMemory) -> RepoMemory:
        update: dict[str, object] = {"items": {**fresh.items, **changed}}
        if digest is not None:
            update["digest"] = digest
        return fresh.model_copy(update=update)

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


async def free_branch(
    gh: GitHubClient,
    repo: Path,
    release: str,
    reproposal: bool,
    *,
    suffix: str = "",
    probe_base: bool = False,
) -> str:
    """`apimend/<release><suffix>` for a first proposal (an existing local branch fails,
    as before). A re-proposal takes `apimend/<release><suffix>-r<N>`, N from 2, the first
    name that exists neither locally nor on GitHub. With `probe_base`, the plain name is
    tried first like the `-r<N>` names: taken locally or on GitHub, it moves on to `-r2`
    instead of failing (the feature pass, which has no first-proposal check)."""
    branch = f"apimend/{release}{suffix}"
    if not reproposal and not probe_base:
        await sandbox.check_new_branch(repo, branch)
        return branch
    candidates = [f"{branch}-r{n}" for n in range(2, _MAX_SUFFIX + 1)]
    if probe_base:
        candidates.insert(0, branch)
    for candidate in candidates:
        try:
            await sandbox.check_new_branch(repo, candidate)
        except SandboxError:
            continue
        if await gh.get_ref(candidate) is None:
            return candidate
    raise SandboxError(f"no free branch name for {branch} up to -r{_MAX_SUFFIX}")
