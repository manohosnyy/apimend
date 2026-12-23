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
from apimend.models.write_plan import OutcomePatch
from apimend.registry.validation import free_text_problem
from apimend.tools import sandbox
from apimend.tools.github import GitHubClient
from apimend.tools.memory_text import REASON_LIMIT, RULE_LIMIT, clean_text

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
    if not write:
        return memory, set()
    _, patches = await plan_outcomes(gh, memory, learner, notes, tracked=tracked)
    return await apply_outcome_patches(gh, memory, patches, notes, tracked=tracked)


async def plan_outcomes(
    gh: GitHubClient,
    memory: RepoMemory,
    learner: OutcomeLearner | None,
    notes: list[str],
    *,
    tracked: Sequence[TrackedItem],
) -> tuple[RepoMemory, list[OutcomePatch]]:
    """What `record_outcomes` would write, without writing: a patch stripping the outcome
    of each reopened PR, then one per closed PR without an outcome (learned from its
    comments), at most ten. Learned text that `apply_outcome_patches` would refuse (the
    memory text filter, the free-text rules) is dropped here with a note, so publish and
    `run_github` apply what is planned. Returns the memory with the planned outcomes
    recorded, and the patches. Makes no write request."""
    items = {t.number: t for t in tracked}
    patches = [
        OutcomePatch(number=t.number, outcome=None)
        for t in tracked
        if t.state == "open" and t.meta.outcome is not None
    ]
    # Only listed items have a body to write; the rest wait until GitHub lists them.
    for record in pending_outcomes(memory, among=items):
        outcome, learner = await _outcome(gh, record, learner, notes)
        if outcome is None:
            continue  # left pending: a later run records it
        patches.append(OutcomePatch(number=record.number, outcome=outcome))
        memory = with_outcome(memory, record.number, outcome)
    return memory, patches


async def apply_outcome_patches(
    gh: GitHubClient,
    memory: RepoMemory,
    patches: Sequence[OutcomePatch],
    notes: list[str],
    *,
    tracked: Sequence[TrackedItem],
) -> tuple[RepoMemory, set[int]]:
    """Write planned patches. They come from an untrusted job, so each is re-checked
    against `tracked` (GitHub's live state) and the text filters first; a refused patch
    is skipped with a note. Returns the memory and the numbers written."""
    items = {t.number: t for t in tracked}
    changed: set[int] = set()
    seen: set[int] = set()
    for patch in patches:
        if patch.number in seen:
            reason: str | None = "a patch for this number was already applied or refused"
        else:
            reason = _refusal(patch, items.get(patch.number))
            if (
                reason is None
                and patch.outcome is not None
                and str(patch.number) not in memory.items
            ):
                reason = "not in memory"
            if reason is None:
                reason = await _unproven_learning(gh, patch)
        seen.add(patch.number)
        if reason is not None:
            _log.warning("memory.outcome_patch_refused", number=patch.number)
            notes.append(f"memory: outcome patch for #{patch.number} refused: {reason}")
            continue
        if not await _patch_meta(gh, items[patch.number], patch.outcome, notes):
            continue
        if patch.outcome is not None:
            memory = with_outcome(memory, patch.number, patch.outcome)
        changed.add(patch.number)
    return memory, changed


def _refusal(patch: OutcomePatch, item: TrackedItem | None) -> str | None:
    if item is None:
        return "not a tracked item"
    outcome = patch.outcome
    if outcome is None:
        if item.state != "open" or item.meta.outcome is None:
            return "only a reopened item with an outcome can lose it"
        return None
    if item.kind != "pull_request":
        return "not a pull request"
    if item.state != "closed":
        return "the item is not closed"
    if item.merged != (outcome.status == "merged"):
        return "the outcome status does not match how GitHub closed it"
    if item.meta.outcome is not None:
        return "the item already has an outcome"
    texts = [(outcome.reason, REASON_LIMIT, "reason")] if outcome.reason is not None else []
    texts += [(rule, RULE_LIMIT, "rule") for rule in outcome.rules]
    for text, limit, label in texts:
        problem = _text_problem(text, limit)
        if problem is not None:
            return f"{label} text {problem}"
    return None


def _text_problem(text: str, limit: int) -> str | None:
    """Why publish refuses `text` as learned text, or None: it must pass the memory text
    filter unchanged, and the manifest free-text rules (no URLs, @-mentions, ...)."""
    if clean_text(text, limit=limit) != text:
        return "failed the memory text filter"
    return free_text_problem(text)


def _publishable(outcome: Outcome) -> tuple[Outcome, int]:
    """`outcome` without the learned reason or rules publish would refuse
    (`_text_problem`), and how many were dropped. Planning drops them, as the learner
    drops what looks like code or secrets, so an honest outcome is never refused in
    publish and left pending for every later run to re-learn."""
    reason = outcome.reason
    dropped = 0
    if reason is not None and _text_problem(reason, REASON_LIMIT) is not None:
        reason = None
        dropped += 1
    rules = [rule for rule in outcome.rules if _text_problem(rule, RULE_LIMIT) is None]
    dropped += len(outcome.rules) - len(rules)
    if not dropped:
        return outcome, 0
    return outcome.model_copy(update={"reason": reason, "rules": rules}), dropped


async def _writer_comments(gh: GitHubClient, number: int) -> tuple[list[ReviewComment], set[str]]:
    """The PR's comments by authors with write access, and the authors whose access
    could not be checked."""
    comments: list[ReviewComment] = []
    unknown: set[str] = set()
    for comment in await gh.list_pr_comments(number):
        access = await gh.write_access(comment.author)
        if access is None:
            unknown.add(comment.author)
        elif access:
            comments.append(comment)
        else:
            _log.info(
                "memory.comment_ignored",
                pr=number,
                comment=comment.id,
                reason="no write access",
            )
    return comments, unknown


async def _unproven_learning(gh: GitHubClient, patch: OutcomePatch) -> str | None:
    """Learned text must come from a write-access commenter's feedback, re-derived from
    GitHub here: the plan is untrusted. An outcome without text proves nothing and
    needs nothing."""
    outcome = patch.outcome
    if outcome is None:
        return None
    if not outcome.learned:
        if outcome.reason is not None or outcome.rules:
            return "an unlearned outcome carries learned text"
        return None
    if outcome.reason is None and not outcome.rules:
        return None
    comments, unknown = await _writer_comments(gh, patch.number)
    if unknown:
        return "commenter permissions could not be checked"
    if not comments:
        return "learned text without a comment by a user with write access"
    return None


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
    comments, unknown = await _writer_comments(gh, record.number)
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
    except BudgetExceededError as exc:
        notes.append(f"memory: {exc.what} used up; outcomes recorded without learning")
        return unlearned, None
    except AgentError as exc:
        notes.append(f"memory: could not learn from #{record.number} ({exc})")
        return unlearned, learner
    outcome, refused = _publishable(outcome)
    if dropped:
        notes.append(
            f"memory: dropped {dropped} learned item(s) from #{record.number} "
            "that looked like code or secrets"
        )
    if refused:
        notes.append(
            f"memory: dropped {refused} learned item(s) from #{record.number} "
            "that failed the memory text rules"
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
    instead of failing (the feature pass, which has no first-proposal check, and a change
    added to a release that already had a PR)."""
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
