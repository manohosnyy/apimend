"""GitHub mode: fix, verify, route, then open at most one PR and one issue.

Order matters for safety: dedup is read before any work; the branch is committed only
from a verified patch and pushed create-only; the issue is opened only after the PR
step succeeded, so a failed run leaves nothing half-delivered. Nothing is merged.

Repo memory (spec §5.7) wraps the run: load (or rebuild) and sync it, record the
outcomes of closed PRs, dedup from it, run with its learned rules, then record what was
opened and save it. `autonomy: report` writes nothing to GitHub, memory included.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from apimend.agents.base import ModelSpec, RunBudget
from apimend.agents.liaison import StaticLiaison
from apimend.agents.watcher import StaticWatcher
from apimend.config import ApimendConfig, ModelRole
from apimend.errors import GitHubError, ToolError
from apimend.log import get_logger
from apimend.memory.branch_store import BranchStore
from apimend.memory.store import MemoryStore
from apimend.memory.sync import handled_changes, reproposed, with_item
from apimend.models import Decision, Delivery, RepoMemory, RunState, Stage
from apimend.models.memory import ItemRecord, TrackedItem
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

    async with GitHubClient(
        target.repo, target.token, api_url=target.api_url, transport=target.transport
    ) as gh:
        store = memory_store or BranchStore(gh, run_id=initial.run_id)
        tracked = await gh.list_tracked()
        loaded = await load_memory(store, tracked, notes)
        base = loaded.base
        memory, changed = await record_outcomes(
            gh, loaded.memory, stages.outcome_learner, notes, tracked=tracked, write=write
        )
        before = base.memory if base is not None else RepoMemory()

        async def save(final: RepoMemory) -> None:
            if write and (final != before or loaded.unreadable):
                await save_memory(store, final, base, reapply(final, changed), notes)

        digests = {c.id: change_digest(c) for c in manifest.changes}
        found = handled_changes(memory, digests)
        handled = {cid: found[cid] for cid in digests if cid in found}
        duplicates = {cid: h.url for cid, h in handled.items()}
        if len(handled) == len(digests):
            decisions = [
                Decision(change_id=cid, action="skip", reasons=[h.reason])
                for cid, h in handled.items()
            ]
            _log.info("github_run.all_handled", changes=len(digests))
            await save(memory)
            return RunResult(
                state=initial.model_copy(update={"decisions": decisions, "notes": list(notes)}),
                release_id=release,
                duplicates=duplicates,
                budget=stages.budget,
                notes=notes,
            )

        again = reproposed(memory, digests)
        body_notes = [
            f"{cid}: re-proposed: the manifest changed since #{record.number} was closed"
            for cid, record in again.items()
        ]
        notes += body_notes
        branch = (
            await free_branch(gh, repo, release, bool(again))
            if config.autonomy in ("draft_pr", "pr")
            else None
        )
        pipeline = Pipeline(
            watcher=StaticWatcher(manifest),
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
                "learned_rules": memory.learned_rules() if config.conventions.learn else [],
                "branch": branch,
                "notes": body_notes,
            }
        )
        opened: list[tuple[Delivery, CreatedItem]] = []
        pushed: str | None = None
        async with sandbox.worktree(repo) as wt:
            state = await pipeline.run(
                start.model_copy(update={"workspace": wt.repo_dir}), stop_after=Stage.ROUTED
            )
            pr = next((d for d in state.deliveries if d.kind == "pull_request"), None)
            if pr is not None:
                patch, report = state.patch, state.verification
                outcomes = patch.outcomes if patch else []
                applied = {o.change_id for o in outcomes if o.status == "applied"}
                # The policy only routes verified fixes to a PR; check it again here,
                # because this is the step that publishes code.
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
                    message=commit_message(manifest, patch),
                )
                await push_branch(
                    wt.git_root,
                    repo=target.repo,
                    branch=branch,
                    token=target.token,
                    server_url=target.server_url,
                )
                try:
                    created = await gh.open_pull_request(
                        head=branch,
                        base=await gh.default_branch(),
                        title=pr.title,
                        body=pr.body,
                        draft=pr.draft,
                    )
                except GitHubError as exc:
                    # Without its PR (and the metadata dedup reads) the branch would
                    # block every later run: take it back, then report the failure.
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
                pushed = branch
                opened.append((pr, created))
        for issue in (d for d in state.deliveries if d.kind == "issue"):
            opened.append((issue, await gh.open_issue(title=issue.title, body=issue.body)))
        for delivery, created in opened:
            memory = with_item(memory, _record(delivery, created))
            changed.add(created.number)
        await save(memory)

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
    )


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
