"""GitHub mode in two steps: `prepare_run` fixes, verifies and routes without writing
anything, and hands a `WritePlan` to `publish.publish_plan`, which re-checks it and opens
at most one migration PR, the issues, at most one feature PR and the digest issue.
`run_github` is the two in one process.

Order matters for safety: dedup is read before any work; publish commits only a
verified patch's diff, on the commit it was verified on, and pushes it create-only; the
issues are opened only after the migration PR step succeeded, so a failed run leaves
nothing half-delivered. Nothing is merged.

Repo memory (spec §5.7) wraps the run: load (or rebuild) and sync it, plan the
outcomes of closed PRs, dedup from it, run with its learned rules; publish then records
the outcomes and what was opened, and saves it. `autonomy: report` writes nothing to
GitHub, memory included.

Feature changes (spec §7) never enter the migration PR: they are analysed read-only on
the migration worktree before the migration pass, routed, and listed in the one digest
issue, which is opened once, then PATCHed in place, and never written once closed. A
migration PR that edits a feature's call site gets a related-opportunity note. Under
`adoption: pr` a second pass, after the migration pass, fixes the feature candidates in
a fresh worktree and plans a standalone feature PR through the same planning step; what
it does not adopt goes to the digest, never to an issue. While a migration PR is
planned or open, the feature pass waits.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from apimend.agents.base import ModelSpec, RunBudget
from apimend.agents.liaison import StaticLiaison, with_opportunities
from apimend.agents.watcher import StaticWatcher
from apimend.config import ApimendConfig, ModelRole
from apimend.errors import ConfigError, ToolError
from apimend.log import get_logger
from apimend.memory.branch_store import BranchStore
from apimend.memory.digest import choose_digest
from apimend.memory.store import MemoryStore
from apimend.memory.sync import (
    handled_changes,
    has_pull_request,
    open_pull_requests,
    reproposed,
    with_digest_issue,
)
from apimend.models import Decision, Delivery, RunState, Stage
from apimend.models.write_plan import (
    OutcomePatch,
    PlannedDigest,
    PlannedIssue,
    PlannedPullRequest,
    WritePlan,
)
from apimend.orchestrator.features import (
    PLANNED_MIGRATION_PR,
    PlanningPublisher,
    analyze_features,
    candidates,
    digest_entries,
    opportunities_for,
    route_features,
    run_feature_pass,
    split_manifest,
    to_digest,
    wait_reason,
    waiting,
    without,
)
from apimend.orchestrator.memory_run import free_branch, load_memory, plan_outcomes
from apimend.orchestrator.pipeline import Pipeline, check_fix_inputs, commit_message
from apimend.orchestrator.publish import PublishContext, manifest_digest, publish_plan
from apimend.orchestrator.run_types import AnalysisMode, GitHubTarget, RunResult
from apimend.orchestrator.stages import Stages, build_stages
from apimend.registry.digest import change_digest
from apimend.registry.schema import Manifest
from apimend.tools import sandbox
from apimend.tools.checks import find_python
from apimend.tools.github import GitHubClient, check_repo_name
from apimend.tools.openapi_spec import SpecIndex

__all__ = ["GitHubTarget", "Prepared", "RunResult", "prepare_run", "run_github"]

_log = get_logger("apimend.orchestrator.github_run")


@dataclass(frozen=True)
class Prepared:
    """What `prepare_run` decided: the plan for publish, and the run's own view of it.
    `feature_fallback` holds the feature decisions to report if publish cannot open the
    planned feature PR (None when none is planned)."""

    plan: WritePlan
    state: RunState
    budget: RunBudget | None
    feature_decisions: list[Decision]
    duplicates: dict[str, str]  # change id -> URL
    notes: list[str]
    feature_fallback: list[Decision] | None = None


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
    """`prepare_run`, then `publish_plan` in the same process, on the same checkout.
    `models` replaces config model resolution (tests); `memory_store` defaults to the
    `apimend/state` branch of `target.repo`."""
    if _provider_skipped(config, manifest):
        check_fix_inputs(manifest, from_spec, to_spec)
        check_repo_name(target.repo)
        _log.info("github_run.provider_not_configured", provider=manifest.provider.id)
        return RunResult(state=RunState(repo=repo), release_id=manifest.release.id)
    prepared = await _prepare(
        repo,
        manifest,
        from_spec,
        to_spec,
        config=config,
        target=target,
        manifest_ref=f"{manifest.provider.id}/{manifest.release.id}",
        config_path=None,
        working_directory=None,
        workflow_run_id=None,
        workflow_run_attempt=None,
        python=python,
        test_env=test_env,
        from_document=from_document,
        stages=stages,
        use_llm=use_llm,
        models=models,
        memory_store=memory_store,
    )
    # The in-process context: no workflow run to match, the checkout is the one prepare
    # read, and the manifest and config are the objects prepare ran with.
    ctx = PublishContext(
        repo=target.repo,
        checkout=await _git_root(repo),
        strict=False,
        workflow_run_id=None,
        workflow_run_attempt=None,
        working_directory=prepared.plan.working_directory,
        config_path=None,
        expected_base=prepared.plan.base_sha,
        manifest=manifest,
        config=config,
    )
    published = await publish_plan(prepared.plan, target=target, ctx=ctx, memory_store=memory_store)
    feature_decisions = prepared.feature_decisions
    if prepared.feature_fallback is not None and published.feature_branch is None:
        feature_decisions = prepared.feature_fallback
    notes = published.notes
    state = prepared.state
    run_notes = [*state.notes, *(n for n in notes if n not in state.notes)]
    return RunResult(
        state=state.model_copy(update={"notes": run_notes}),
        release_id=prepared.plan.release_id,
        opened=published.opened,
        duplicates=prepared.duplicates,
        branch=published.branch,
        budget=prepared.budget,
        notes=notes,
        digest=published.digest,
        feature_decisions=feature_decisions,
        feature_branch=published.feature_branch,
    )


async def prepare_run(
    repo: Path,
    manifest: Manifest,
    from_spec: SpecIndex,
    to_spec: Mapping[str, Any],
    *,
    config: ApimendConfig,
    target: GitHubTarget,
    manifest_ref: str,
    config_path: str | None,
    working_directory: str,
    workflow_run_id: str | None = None,
    workflow_run_attempt: str | None = None,
    python: Path | None = None,
    test_env: Mapping[str, str] | None = None,
    from_document: Mapping[str, Any] | None = None,
    stages: Stages | None = None,
    use_llm: bool = False,
    models: Mapping[ModelRole, ModelSpec] | None = None,
    memory_store: MemoryStore | None = None,
    analysis: AnalysisMode = "full",
) -> Prepared:
    """Everything up to the writes: read GitHub and memory, plan outcomes, fix, verify
    and route both passes, and plan the PRs, issues, digest and memory save. Makes no
    GitHub write request and no push; `target.token` only reads.

    `manifest_ref` (a registry id, or a path relative to `<checkout>/<working_directory>`)
    and `config_path` (relative to the checkout, or None for the `.apimend.yml` lookup)
    tell publish where to load the same manifest and config. `working_directory` is
    `repo` relative to its git root. The plan is based on the checkout's HEAD.
    `analysis="static"` finds call sites without a model: a release the repo is already
    past runs every day, and once its findings have a PR or an issue no model analyses it."""
    return await _prepare(
        repo,
        manifest,
        from_spec,
        to_spec,
        config=config,
        target=target,
        manifest_ref=manifest_ref,
        config_path=config_path,
        working_directory=working_directory,
        workflow_run_id=workflow_run_id,
        workflow_run_attempt=workflow_run_attempt,
        python=python,
        test_env=test_env,
        from_document=from_document,
        stages=stages,
        use_llm=use_llm,
        models=models,
        memory_store=memory_store,
        analysis=analysis,
    )


async def _prepare(
    repo: Path,
    manifest: Manifest,
    from_spec: SpecIndex,
    to_spec: Mapping[str, Any],
    *,
    config: ApimendConfig,
    target: GitHubTarget,
    manifest_ref: str,
    config_path: str | None,
    working_directory: str | None,
    workflow_run_id: str | None,
    workflow_run_attempt: str | None,
    python: Path | None,
    test_env: Mapping[str, str] | None,
    from_document: Mapping[str, Any] | None,
    stages: Stages | None,
    use_llm: bool,
    models: Mapping[ModelRole, ModelSpec] | None,
    memory_store: MemoryStore | None,
    analysis: AnalysisMode = "full",
) -> Prepared:
    """`prepare_run`; a None `working_directory` is `repo`'s place in its checkout
    (`run_github`). The checkout is read only once the stages are built, as before the
    split."""
    digest = manifest_digest(manifest)  # of the manifest as loaded, which publish reloads
    # Change digests as publish computes them for the metadata it writes: of the changes
    # as loaded, before `check_fix_inputs` may rewrite one, so dedup compares like with like.
    loaded_digests = _digests(manifest)
    manifest = check_fix_inputs(manifest, from_spec, to_spec)
    check_repo_name(target.repo)
    release = manifest.release.id
    initial = RunState(repo=repo)
    write = config.autonomy != "report"

    async def checkout() -> tuple[str, str]:
        """(working directory, base_sha): where `repo` is in its checkout, and HEAD."""
        git_root = await _git_root(repo)
        if working_directory is None:
            wd = _working_directory(repo, git_root)
        elif repo.resolve() == (git_root / working_directory).resolve():
            wd = working_directory
        else:
            raise ConfigError(
                f"working directory {working_directory!r} is not {repo} in its checkout {git_root}"
            )
        return wd, await sandbox.resolve_commit(git_root, "HEAD")

    def plan_of(
        *,
        working_directory: str,
        base_sha: str,
        pull_requests: list[PlannedPullRequest],
        issues: list[PlannedIssue],
        outcome_patches: list[OutcomePatch],
        planned_digest: PlannedDigest | None,
        memory_write: bool,
        notes: list[str],
    ) -> WritePlan:
        """The plan, or `ToolError` (as `PlanningPublisher` raises for a PR) when it is
        over the plan's limits: more than `MAX_ISSUES` issues, an over-long body."""
        try:
            return WritePlan(
                version=1,
                repo=target.repo,
                workflow_run_id=workflow_run_id,
                workflow_run_attempt=workflow_run_attempt,
                run_id=initial.run_id,
                release_id=release,
                base_sha=base_sha,
                manifest_ref=manifest_ref,
                manifest_digest=digest,
                config_path=config_path,
                working_directory=working_directory,
                autonomy=config.autonomy,
                pull_requests=pull_requests,
                issues=issues,
                outcome_patches=outcome_patches,
                digest=planned_digest,
                memory_write=memory_write,
                notes=notes,
            )
        except ValidationError as exc:
            raise ToolError(
                f"the run exceeds the write plan's limits ({exc.error_count()} problem(s))"
            ) from exc

    if _provider_skipped(config, manifest):
        _log.info("github_run.provider_not_configured", provider=manifest.provider.id)
        directory, base_sha = await checkout()
        empty = plan_of(
            working_directory=directory,
            base_sha=base_sha,
            pull_requests=[],
            issues=[],
            outcome_patches=[],
            planned_digest=None,
            memory_write=False,
            notes=[],
        )
        return Prepared(
            plan=empty, state=initial, budget=None, feature_decisions=[], duplicates={}, notes=[]
        )
    interpreter = find_python(repo, python)
    stages = stages or build_stages(
        config,
        from_spec=from_spec,
        to_spec=to_spec,
        python=interpreter,
        test_env=test_env,
        from_document=from_document,
        use_llm=use_llm,
        models=models,
        analysis=analysis,
    )
    directory, base_sha = await checkout()
    notes: list[str] = []

    migrations, features = split_manifest(manifest)
    mig_digests = {cid: loaded_digests[cid] for cid in _digests(migrations)}
    feat_digests = {cid: loaded_digests[cid] for cid in _digests(features)}

    async with GitHubClient(
        target.repo, target.token, api_url=target.api_url, transport=target.transport
    ) as gh:
        store = memory_store or BranchStore(gh, run_id=initial.run_id)
        tracked, digest_issues = await gh.tracked_and_digest()
        loaded = await load_memory(store, tracked, notes)
        memory = with_digest_issue(loaded.memory, choose_digest(digest_issues, loaded.memory))
        patches: list[OutcomePatch] = []
        if write:  # `autonomy: report` records no outcome, so it learns none either
            memory, patches = await plan_outcomes(
                gh, memory, stages.outcome_learner, notes, tracked=tracked
            )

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
            await free_branch(
                gh,
                repo,
                release,
                bool(again),
                # The manifest gained a change after the release's PR: that PR's branch may
                # still be there, merged or not.
                probe_base=not again and has_pull_request(memory, mig_digests),
            )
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
        migration_pr = PlanningPublisher("migration")
        needed = to_migrate is not None or pending is not None
        async with _worktree_if(repo, base_sha, needed) as wt:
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
                    pending={cid: h.url for cid, h in handled.items() if not h.settled},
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
                    # Before the planning guard: pure, and leaves change_ids alone.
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
                    await migration_pr(
                        branch=branch,
                        pr=pr,
                        patch=patch,
                        report=state.verification,
                        message=partial(commit_message, to_migrate, state),
                        decisions=state.decisions,
                    )
        issues = _planned_issues(state.deliveries)
        feature_pr: PlannedPullRequest | None = None
        fallback: list[Decision] | None = None
        # The feature fix is verified against the whole new contract from the base
        # commit, without the migration's edits, so it waits while a migration PR of
        # this manifest is open (planned now, or known from memory) instead of spending
        # budget on a doomed pass.
        holding = ([PLANNED_MIGRATION_PR] if migration_pr.planned is not None else []) + [
            r.url for r in open_pull_requests(memory, mig_digests)
        ]
        # The feature pass needs a branch, so only autonomy draft_pr or pr runs it.
        if features is not None and chosen and config.autonomy in ("draft_pr", "pr") and holding:
            feature_decisions = waiting(feature_decisions, chosen, holding[0])
            notes.append(wait_reason(holding[0]))
        elif features is not None and chosen and config.autonomy in ("draft_pr", "pr"):
            before = feature_decisions
            passed = await run_feature_pass(
                gh,
                repo,
                features,
                chosen,
                stages=stages,
                start=initial.model_copy(update={"learned_rules": learned}),
                autonomy=config.autonomy,
                publish=PlanningPublisher("features"),
                ref=base_sha,
            )
            notes += [n for n in passed.notes if n not in notes]
            final = passed.decisions()
            feature_decisions = [final.get(d.change_id, d) for d in before]
            feature_pr = passed.planned
            if feature_pr is not None:
                # If publish cannot open it: every candidate to the digest, as a failed
                # pass would have sent them.
                failed = {d.change_id: d for d in to_digest(chosen)}
                fallback = [failed.get(d.change_id, d) for d in before]

    planned_digest: PlannedDigest | None = None
    # `adoption: off` maintains no digest: no open, no PATCH; memory keeps its state.
    if write and config.adoption != "off":
        entries = []
        fallback_entries = None
        if feature_state is not None and features is not None:
            entries = digest_entries(feature_state, features, feature_decisions, initial.run_id)
            if fallback is not None:
                fallback_entries = digest_entries(feature_state, features, fallback, initial.run_id)
        # Only the features this run analysed can drop out of the digest (no call
        # sites any more); a handled feature keeps its entry, marked adopted.
        analysed = {e.change_id for e in feature_state.events} if feature_state else set[str]()
        planned_digest = PlannedDigest(
            entries=entries, released=sorted(analysed), fallback_entries=fallback_entries
        )

    plan = plan_of(
        working_directory=directory,
        base_sha=base_sha,
        pull_requests=[p for p in (migration_pr.planned, feature_pr) if p is not None],
        issues=issues,
        outcome_patches=patches,
        planned_digest=planned_digest,
        memory_write=write,
        notes=list(notes),
    )
    _log.info(
        "github_run.prepared",
        pull_requests=len(plan.pull_requests),
        issues=len(plan.issues),
        duplicates=len(duplicates),
    )
    run_notes = [*state.notes, *(n for n in notes if n not in state.notes)]
    return Prepared(
        plan=plan,
        state=state.model_copy(update={"workspace": None, "notes": run_notes}),
        budget=stages.budget,
        feature_decisions=feature_decisions,
        duplicates=duplicates,
        notes=notes,
        feature_fallback=fallback,
    )


def _planned_issues(deliveries: Sequence[Delivery]) -> list[PlannedIssue]:
    """The issue deliveries as planned issues, or `ToolError` when one is over the write
    plan's limits (an over-long title or body), as `PlanningPublisher` does for a PR."""
    try:
        return [
            PlannedIssue(title=d.title, body=d.body, change_ids=list(d.change_ids))
            for d in deliveries
            if d.kind == "issue"
        ]
    except ValidationError as exc:
        raise ToolError(
            f"an issue exceeds the write plan's limits ({exc.error_count()} problem(s))"
        ) from exc


def _provider_skipped(config: ApimendConfig, manifest: Manifest) -> bool:
    """The config names providers, and not this manifest's: the run does nothing."""
    return bool(config.providers) and manifest.provider.id not in config.providers


async def _git_root(repo: Path) -> Path:
    """The top level of the git checkout `repo` is in."""
    out = await sandbox.run_git(["rev-parse", "--show-toplevel"], cwd=repo.resolve())
    return Path(out.strip()).resolve()


async def checkout_location(repo: Path) -> tuple[Path, str]:
    """(git top level, working directory): `repo`'s checkout and its place in it, as
    `prepare_run` records them in the plan. A repo outside its own top level is a
    `ConfigError`."""
    root = await _git_root(repo)
    try:
        return root, _working_directory(repo, root)
    except ValueError as exc:
        raise ConfigError(f"{repo} is outside its git checkout {root}") from exc


def _working_directory(repo: Path, git_root: Path) -> str:
    """`repo` relative to `git_root`, POSIX style; "." at the root."""
    return repo.resolve().relative_to(git_root).as_posix()


def _digests(manifest: Manifest | None) -> dict[str, str]:
    return {c.id: change_digest(c) for c in manifest.changes} if manifest is not None else {}


@asynccontextmanager
async def _worktree_if(
    repo: Path, ref: str, needed: bool
) -> AsyncGenerator[sandbox.Worktree | None]:
    """A worktree of `repo` at `ref` when `needed`, else None (nothing to analyse or fix)."""
    if not needed:
        yield None
        return
    async with sandbox.worktree(repo, ref) as wt:
        yield wt
