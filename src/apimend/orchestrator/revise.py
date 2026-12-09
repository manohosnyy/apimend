"""Revising an open apimend PR by instruction (spec §6.3).

The PR head and its base branch are fetched from GitHub, never read from the checkout
(on `pull_request_review` that is the PR's merge ref), and their merge base is the PR's
base. In a worktree at the fetched head, the LLM Fixer edits the PR's files and test
files as the requests ask. The revision's own diff (head → worktree) goes through the
secret guard; the full PR diff (merge base → worktree) is verified like a fix: secret
guard, tests, contract, webhooks, lint, types and the Critic, with repair rounds.

Only a verified, non-empty revision is committed, on top of the fetched head, and pushed
with a lease on that head: if anyone pushed meanwhile, nothing is pushed. Every file it
changes must be one of the PR's files or a test file (never `conftest.py`): the tests
verification runs can write anywhere, and a change they made fails the `scope` check.
The PR's title, body, meta block and draft state are never touched, and nothing is
merged.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path, PurePosixPath

from apimend.agents.analyst import StaticAnalyst
from apimend.agents.planner import StaticPlanner
from apimend.agents.watcher import StaticWatcher
from apimend.errors import BranchMovedError, SecretGuardError, ToolError
from apimend.log import get_logger
from apimend.models import (
    ChangeEvent,
    ChangeRequest,
    CheckResult,
    LearnedRule,
    PRMeta,
    RevisionResult,
    RunState,
    SiteOutcome,
    Stage,
    VerificationReport,
    WebhookRef,
)
from apimend.orchestrator.github_run import GitHubTarget
from apimend.orchestrator.interface import RevisingFixer
from apimend.orchestrator.pipeline import Pipeline
from apimend.orchestrator.repair import feedback_from
from apimend.orchestrator.stages import Stages
from apimend.registry.schema import Manifest
from apimend.tools import sandbox
from apimend.tools.code_search import is_test_file
from apimend.tools.github import PullInfo, fetch_refs, push_commit
from apimend.tools.openapi_spec import SpecIndex
from apimend.tools.secret_guard import ensure_safe

_log = get_logger("apimend.orchestrator.revise")

__all__ = ["RevisionResult", "revise_pr", "revision_message"]


def revision_message(run_id: str) -> str:
    return f"apimend: revise per review (run {run_id})"


class _PRWatcher:
    """The manifest's changes that this PR delivers (its meta block's change ids)."""

    def __init__(self, manifest: Manifest, change_ids: Sequence[str]) -> None:
        self._watcher = StaticWatcher(manifest)
        self._ids = frozenset(change_ids)

    async def watch(self, state: RunState) -> list[ChangeEvent]:
        return [e for e in await self._watcher.watch(state) if e.change_id in self._ids]


def _pipeline(manifest: Manifest, meta: PRMeta, from_spec: SpecIndex) -> Pipeline:
    # A fresh analyst each time: it caches what it found per directory, and the
    # verification plans must describe the tree as it is now.
    return Pipeline(
        watcher=_PRWatcher(manifest, meta.change_ids),
        analyst=StaticAnalyst(from_spec),
        planner=StaticPlanner(),
    )


def _handler_outcomes(state: RunState) -> list[SiteOutcome]:
    """One `applied` outcome per webhook handler the plans found, so the `webhooks`
    check runs every handler of the PR's webhook changes on a `to_version` fixture."""
    return [
        SiteOutcome(
            change_id=plan.change_id,
            file=site.file,
            line=site.line,
            column=site.column,
            status="applied",
            detail="checked again after the revision",
        )
        for plan in state.plans
        if isinstance(plan.operation, WebhookRef)
        for site in plan.sites
    ]


def _guard(revision: str) -> VerificationReport | None:
    """A failed report when the revision's own diff touches secrets, else None."""
    try:
        ensure_safe(revision)
    except SecretGuardError:
        _log.warning("revise.secret_guard_blocked")
        guard = CheckResult(
            name="secret_guard", status="failed", summary="the revision's diff touches secrets"
        )
        return VerificationReport(checks=[guard])
    return None


_SHOWN_FILES = 5


def _scope_check(
    report: VerificationReport, files: Sequence[str], scope: frozenset[str]
) -> VerificationReport:
    """`report` with a failed `scope` check when a changed file is neither in the PR's
    files nor a test file (or is a `conftest.py`). The Fixer can't edit those, but the
    tests a verification ran can write any file, and a repair round's diff picks the
    change up: it must never be committed."""
    outside = [
        f
        for f in files
        if PurePosixPath(f).name == "conftest.py" or (f not in scope and not is_test_file(f))
    ]
    if not outside:
        return report
    _log.warning("revise.out_of_scope", files=len(outside))
    shown = ", ".join(outside[:_SHOWN_FILES])
    if len(outside) > _SHOWN_FILES:
        shown += f" and {len(outside) - _SHOWN_FILES} more"
    check = CheckResult(
        name="scope",
        status="failed",
        summary=f"files outside this PR's files and tests changed: {shown}",
    )
    return report.model_copy(update={"checks": [*report.checks, check]})


async def revise_pr(
    repo: Path,
    pull: PullInfo,
    meta: PRMeta,
    manifest: Manifest,
    requests: Sequence[ChangeRequest],
    *,
    stages: Stages,
    target: GitHubTarget,
    learned: list[LearnedRule],
    from_spec: SpecIndex,
    run_id: str,
) -> RevisionResult:
    """Revise PR `pull` as `requests` ask; push one verified commit on its head.

    Errors from git, GitHub, the models and the budget propagate, except a lost lease,
    which is `moved=True`. `run_id` names the commit and the reply."""
    fixer = stages.fixer
    if not isinstance(fixer, RevisingFixer):
        raise ToolError("revising a pull request needs a fixer model")
    git_root = Path((await sandbox.run_git(["rev-parse", "--show-toplevel"], cwd=repo)).strip())
    fetched = await fetch_refs(
        git_root,
        repo=target.repo,
        refs=[pull.head_ref, pull.base_ref],
        token=target.token,
        server_url=target.server_url,
    )
    head = fetched[pull.head_ref]  # the lease: never the API's possibly stale head sha
    base = await sandbox.merge_base(git_root, head, fetched[pull.base_ref])
    async with sandbox.worktree(repo, head) as wt:
        root = wt.repo_dir
        scope = frozenset(await sandbox.files_since(root, base))  # before any edit
        start = RunState(run_id=run_id, repo=repo, workspace=root, learned_rules=learned)
        watched = await _pipeline(manifest, meta, from_spec).run(start, stop_after=Stage.WATCHED)
        patch = await fixer.revise(requests, watched, base=base, scope=scope)
        rounds = 0
        report: VerificationReport | None = None  # the last verification, once there is one
        while True:
            revision = await sandbox.diff(root)
            if not revision:
                _log.info("revise.no_change", rounds=rounds)
                # After a repair round that reverted every edit, the reply must show the
                # failed checks, not claim that nothing needed changing.
                return RevisionResult(verification=report)
            files = await sandbox.changed_files(root)
            planned = await _pipeline(manifest, meta, from_spec).run(
                watched, stop_after=Stage.PLANNED
            )
            patch = patch.model_copy(update={"outcomes": _handler_outcomes(planned)})
            state = planned.model_copy(update={"patch": patch})
            report = _guard(revision) or await stages.verifier.verify(patch, state)
            if report.passed or rounds >= stages.max_repair_rounds:
                break
            feedback = feedback_from(report, rounds + 1)
            if feedback is None:
                break
            rounds += 1
            patch = await fixer.revise(requests, state, base=base, scope=scope, feedback=feedback)
        _log.info("revise.verified", passed=report.passed, rounds=rounds, files=len(files))
        if report.passed:
            report = _scope_check(report, files, scope)
        if not report.passed:
            return RevisionResult(files=files, verification=report)
        sha = await sandbox.commit_detached(
            wt, files=files, expected_diff=revision, message=revision_message(run_id)
        )
        try:
            await push_commit(
                wt.git_root,
                repo=target.repo,
                branch=pull.head_ref,
                sha=sha,
                expected_sha=head,
                token=target.token,
                server_url=target.server_url,
            )
        except BranchMovedError:
            return RevisionResult(files=files, verification=report, moved=True)
    return RevisionResult(pushed=sha, files=files, verification=report)
