"""GitHub mode: fix, verify, route, then open at most one PR and one issue.

Order matters for safety: dedup is read before any work; the branch is committed only
from a verified patch and pushed create-only; the issue is opened only after the PR
step succeeded, so a failed run leaves nothing half-delivered. Nothing is merged.

Repo memory (spec §5.7) wraps the run: load (or rebuild) and sync it, record the
outcomes of closed PRs, dedup from it, run with its learned rules, then record what was
opened and save it. `autonomy: report` writes nothing to GitHub, memory included.

Feature changes (spec §7) never enter the migration PR: they are analysed read-only on
the migration worktree before the migration pass, routed, and listed in the one digest
issue, which is opened once, then PATCHed in place, and never written once closed. A
migration PR that edits a feature's call site gets a related-opportunity note. Under
`adoption: pr` a second pass, after the migration pass, fixes the feature candidates in
a fresh worktree and opens a standalone feature PR through the same publish step; what
it does not adopt goes to the digest, never to an issue.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import httpx

from apimend.agents.base import ModelSpec, RunBudget
from apimend.agents.liaison import StaticLiaison, with_opportunities
from apimend.agents.watcher import StaticWatcher
from apimend.config import ApimendConfig, ModelRole
from apimend.errors import GitHubError, ToolError
from apimend.log import get_logger
from apimend.memory.branch_store import BranchStore
from apimend.memory.digest import choose_digest
from apimend.memory.store import MemoryStore
from apimend.memory.sync import (
    handled_changes,
    open_pull_requests,
    reproposed,
    with_digest_issue,
    with_item,
)
from apimend.models import (
    Decision,
    Delivery,
    Patch,
    RepoMemory,
    RunState,
    Stage,
    VerificationReport,
)
from apimend.models.memory import DigestIssue, DigestState, ItemRecord, TrackedItem
from apimend.orchestrator.features import (
    analyze_features,
    candidates,
    digest_entries,
    opportunities_for,
    publish_digest,
    route_features,
    run_feature_pass,
    split_manifest,
    to_digest,
    wait_reason,
    waiting,
    without,
)
from apimend.orchestrator.memory_run import (
    free_branch,
    load_memory,
    reapply,
    record_outcomes,
    save_memory,
)
from apimend.orchestrator.pipeline import Pipeline, check_fix_inputs, commit_message
from apimend.orchestrator.stages import Stages, build_stages
from apimend.registry.digest import change_digest
from apimend.registry.schema import Manifest
from apimend.tools import sandbox
from apimend.tools.checks import find_python
from apimend.tools.github import (
    CreatedItem,
    GitHubClient,
    check_repo_name,
    delete_branch,
    parse_meta,
    push_branch,
)
from apimend.tools.openapi_spec import SpecIndex

_log = get_logger("apimend.orchestrator.github_run")


@dataclass(frozen=True)
class GitHubTarget:
    repo: str  # OWNER/NAME
    token: str = field(repr=False)
    api_url: str = "https://api.github.com"
    server_url: str = "https://github.com"
    transport: httpx.AsyncBaseTransport | None = field(default=None, repr=False)


@dataclass(frozen=True)
class RunResult:
    state: RunState
    release_id: str
    opened: list[tuple[Delivery, CreatedItem]] = field(
        default_factory=list[tuple[Delivery, CreatedItem]]
    )
    duplicates: dict[str, str] = field(default_factory=dict[str, str])  # change id -> URL
    branch: str | None = None  # pushed branch, when a PR was opened
    budget: RunBudget | None = None  # the run's LLM spend, when a model ran
    notes: list[str] = field(default_factory=list[str])  # memory notes, also in state.notes
    digest: DigestIssue | None = None  # the digest issue after the run, when one counts
    feature_decisions: list[Decision] = field(default_factory=list[Decision])
    feature_branch: str | None = None  # pushed feature branch, when a feature PR was opened


async def run_github(
    repo: Path,
    manifest: Manifest,
    from_spec: SpecIndex,
    to_spec: Mapping[str, Any],
    *,
    config: ApimendConfig,
    target: GitHubTarget,
    python: Path | None = None,
    test_env: Mapping[str, str] | None = None,
    from_document: Mapping[str, Any] | None = None,
    stages: Stages | None = None,
    use_llm: bool = False,
    models: Mapping[ModelRole, ModelSpec] | None = None,
    memory_store: MemoryStore | None = None,
) -> RunResult:
    """`models` replaces config model resolution (tests); `memory_store` defaults to the
    `apimend/state` branch of `target.repo`."""
    manifest = check_fix_inputs(manifest, from_spec, to_spec)
    check_repo_name(target.repo)
    release = manifest.release.id
    if config.providers and manifest.provider.id not in config.providers:
        _log.info("github_run.provider_not_configured", provider=manifest.provider.id)
        return RunResult(state=RunState(repo=repo), release_id=release)
    interpreter = find_python(repo, python)
    write = config.autonomy != "report"
    stages = stages or build_stages(
        config,
        from_spec=from_spec,
        to_spec=to_spec,
        python=interpreter,
        test_env=test_env,
        from_document=from_document,
        use_llm=use_llm,
        models=models,
    )
    initial = RunState(repo=repo)
    notes: list[str] = []

    migrations, features = split_manifest(manifest)
    mig_digests = _digests(migrations)
    feat_digests = _digests(features)

    async with GitHubClient(
        target.repo, target.token, api_url=target.api_url, transport=target.transport
    ) as gh:
        store = memory_store or BranchStore(gh, run_id=initial.run_id)
        tracked, digest_issues = await gh.tracked_and_digest()
        loaded = await load_memory(store, tracked, notes)
        base = loaded.base
        digest_issue = choose_digest(digest_issues, loaded.memory)
        memory, changed = await record_outcomes(
            gh,
            with_digest_issue(loaded.memory, digest_issue),
            stages.outcome_learner,
            notes,
            tracked=tracked,
            write=write,
        )
        before = base.memory if base is not None else RepoMemory()

        async def save(final: RepoMemory, digest: DigestState | None) -> None:
            if write and (final != before or loaded.unreadable):
                changes = reapply(final, changed, digest=digest)
                await save_memory(store, final, base, changes, notes)

        found = handled_changes(memory, {**mig_digests, **feat_digests})
        handled = {cid: found[cid] for cid in mig_digests if cid in found}
        feature_handled = {cid: found[cid].reason for cid in feat_digests if cid in found}
        duplicates = {cid: found[cid].url for cid in (*mig_digests, *feat_digests) if cid in found}
        # The migration pass runs unless every migration change is already handled.
        to_migrate = migrations if len(handled) < len(mig_digests) else None
        if migrations is not None and to_migrate is None:
            _log.info("github_run.all_handled", changes=len(mig_digests))
        # Features to analyse: not handled, and adoption on.
        pending = (
            without(features, feature_handled)
            if features is not None and config.adoption != "off"
            else None
        )

        again = reproposed(memory, mig_digests) if to_migrate is not None else {}
        body_notes = [
            f"{cid}: re-proposed: the manifest changed since #{record.number} was closed"
            for cid, record in again.items()
        ]
        notes += body_notes
        branch = (
            await free_branch(gh, repo, release, bool(again))
            if to_migrate is not None and config.autonomy in ("draft_pr", "pr")
            else None
        )
        state = initial.model_copy(
            update={
                "decisions": [
                    Decision(change_id=cid, action="skip", reasons=[h.reason])
                    for cid, h in handled.items()
                ],
                "notes": list(notes),
            }
        )
        feature_state: RunState | None = None
        feature_decisions: list[Decision] = []
        chosen: list[Decision] = []  # the feature pass's candidates (`adoption: pr`)
        learned = memory.learned_rules() if config.conventions.learn else []
        opened: list[tuple[Delivery, CreatedItem]] = []
        pushed: str | None = None
        async with _worktree_if(repo, to_migrate is not None or pending is not None) as wt:
            # Features are analysed and routed first (decision 1), so the migration PR
            # can carry their piggyback notes.
            if wt is not None and pending is not None:
                feature_state = await analyze_features(pending, stages, wt.repo_dir, repo)
                # An analysis that stopped early explains a feature missing from the digest.
                notes += feature_state.notes
            if features is not None:
                routed = route_features(
                    features,
                    feature_state,
                    handled=feature_handled,
                    adoption=config.adoption,
                    autonomy=config.autonomy,
                )
                chosen = candidates(routed, config.adoption)
                # Until the feature pass runs, its candidates count as digest entries.
                feature_decisions = to_digest(routed)
            if wt is not None and to_migrate is not None:
                pipeline = Pipeline(
                    watcher=StaticWatcher(to_migrate),
                    analyst=stages.analyst,
                    planner=stages.planner,
                    fixer=stages.fixer,
                    verifier=stages.verifier,
                    max_repair_rounds=stages.max_repair_rounds,
                    liaison=StaticLiaison(),
                    autonomy=config.autonomy,
                    handled={cid: h.reason for cid, h in handled.items()},
                )
                start = initial.model_copy(
                    update={
                        "learned_rules": learned,
                        "branch": branch,
                        "notes": body_notes,
                    }
                )
                state = await pipeline.run(
                    start.model_copy(update={"workspace": wt.repo_dir}), stop_after=Stage.ROUTED
                )
                pr = next((d for d in state.deliveries if d.kind == "pull_request"), None)
                if pr is not None:
                    patch = state.patch
                    # Before the guard in _publish_pr: pure, and leaves change_ids alone.
                    if patch is not None and feature_state is not None and features is not None:
                        noted = opportunities_for(patch, feature_state, features, feature_decisions)
                        if noted:
                            original = pr
                            pr = pr.model_copy(update={"body": with_opportunities(pr.body, noted)})
                            state = state.model_copy(
                                update={
                                    "deliveries": [
                                        pr if d is original else d for d in state.deliveries
                                    ]
                                }
                            )
                    created = await _publish_pr(
                        gh,
                        target,
                        wt,
                        branch=branch,
                        pr=pr,
                        patch=patch,
                        report=state.verification,
                        message=partial(commit_message, to_migrate),
                    )
                    pushed = branch
                    opened.append((pr, created))
        for issue in (d for d in state.deliveries if d.kind == "issue"):
            opened.append((issue, await gh.open_issue(title=issue.title, body=issue.body)))
        feature_pushed: str | None = None
        # The feature fix is verified against the whole new contract from HEAD, without the
        # migration's edits, so it waits while a migration PR of this manifest is open
        # (opened now, or known from memory) instead of spending budget on a doomed pass.
        holding = [c.url for d, c in opened if d.kind == "pull_request"] + [
            r.url for r in open_pull_requests(memory, mig_digests)
        ]
        # The feature pass needs a branch, so only autonomy draft_pr or pr runs it.
        if features is not None and chosen and config.autonomy in ("draft_pr", "pr") and holding:
            feature_decisions = waiting(feature_decisions, chosen, holding[0])
            notes.append(wait_reason(holding[0]))
        elif features is not None and chosen and config.autonomy in ("draft_pr", "pr"):
            passed = await run_feature_pass(
                gh,
                repo,
                features,
                chosen,
                stages=stages,
                start=initial.model_copy(update={"learned_rules": learned}),
                autonomy=config.autonomy,
                publish=partial(_publish_pr, gh, target),
            )
            notes += [n for n in passed.notes if n not in notes]
            if passed.opened is not None:
                opened.append(passed.opened)
                feature_pushed = passed.branch
            final = passed.decisions()
            feature_decisions = [final.get(d.change_id, d) for d in feature_decisions]
        for delivery, created in opened:
            memory = with_item(memory, _record(delivery, created))
            changed.add(created.number)
        stored: DigestState | None = None
        digest: DigestIssue | None = None
        # `adoption: off` maintains no digest: no open, no PATCH; memory keeps its state.
        if write and config.adoption != "off":
            entries = (
                digest_entries(feature_state, features, feature_decisions, initial.run_id)
                if feature_state is not None and features is not None
                else []
            )
            # Only the features this run analysed can drop out of the digest (no call
            # sites any more); a handled feature keeps its entry, marked adopted.
            analysed = {e.change_id for e in feature_state.events} if feature_state else set[str]()
            stored, digest = await publish_digest(
                gh,
                digest_issue,
                memory,
                entries,
                release=release,
                released=analysed,
                notes=notes,
            )
            if stored is not None:
                memory = memory.model_copy(update={"digest": stored})
        await save(memory, stored)

    _log.info("github_run.done", opened=len(opened), duplicates=len(duplicates))
    run_notes = [*state.notes, *(n for n in notes if n not in state.notes)]
    return RunResult(
        state=state.model_copy(update={"workspace": None, "notes": run_notes}),
        release_id=release,
        opened=opened,
        duplicates=duplicates,
        branch=pushed,
        budget=stages.budget,
        notes=notes,
        digest=digest,
        feature_decisions=feature_decisions,
        feature_branch=feature_pushed,
    )


async def _publish_pr(
    gh: GitHubClient,
    target: GitHubTarget,
    wt: sandbox.Worktree,
    *,
    branch: str | None,
    pr: Delivery,
    patch: Patch | None,
    report: VerificationReport | None,
    message: Callable[[Patch], str],
) -> CreatedItem:
    """Commit a verified patch to `branch`, push it create-only and open `pr` from it.

    The one step that publishes code, for the migration PR and the feature PR alike.
    The policy only routes verified fixes to a PR; check it again here. A PR that fails
    to open takes its branch back, so it cannot block later runs."""
    outcomes = patch.outcomes if patch else []
    applied = {o.change_id for o in outcomes if o.status == "applied"}
    if (
        branch is None
        or patch is None
        or not patch.files
        or report is None
        or not report.passed
        or not applied <= set(pr.change_ids)
    ):
        raise ToolError("refusing to open a PR for a patch that is not verified")
    sha = await sandbox.commit_branch(
        wt,
        branch=branch,
        files=patch.files,
        expected_diff=patch.diff,
        message=message(patch),
    )
    await push_branch(
        wt.git_root,
        repo=target.repo,
        branch=branch,
        sha=sha,
        token=target.token,
        server_url=target.server_url,
    )
    try:
        return await gh.open_pull_request(
            head=branch,
            base=await gh.default_branch(),
            title=pr.title,
            body=pr.body,
            draft=pr.draft,
        )
    except GitHubError as exc:
        # Without its PR (and the metadata dedup reads) the branch would block every
        # later run: take it back, then report the failure.
        try:
            await delete_branch(
                repo=target.repo,
                branch=branch,
                sha=sha,
                token=target.token,
                server_url=target.server_url,
            )
        except GitHubError as cleanup:
            raise GitHubError(f"{exc} (and {cleanup})") from exc
        raise


def _digests(manifest: Manifest | None) -> dict[str, str]:
    return {c.id: change_digest(c) for c in manifest.changes} if manifest is not None else {}


@asynccontextmanager
async def _worktree_if(repo: Path, needed: bool) -> AsyncGenerator[sandbox.Worktree | None]:
    """A worktree of `repo` when `needed`, else None (nothing to analyse or fix)."""
    if not needed:
        yield None
        return
    async with sandbox.worktree(repo) as wt:
        yield wt


def _record(delivery: Delivery, created: CreatedItem) -> ItemRecord:
    """The memory record of an item this run opened, from the metadata in its body."""
    meta = parse_meta(delivery.body)
    if meta is None:  # the Liaison always writes one
        raise ToolError(f"opened #{created.number} has no apimend metadata")
    return ItemRecord.from_tracked(
        TrackedItem(
            number=created.number,
            kind=delivery.kind,
            state="open",
            merged=False,
            url=created.url,
            meta=meta,
            body=delivery.body,
        )
    )
