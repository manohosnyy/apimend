"""GitHub mode: fix, verify, route, then open at most one PR and one issue.

Order matters for safety: dedup is read before any work; the branch is committed only
from a verified patch and pushed create-only; the issue is opened only after the PR
step succeeded, so a failed run leaves nothing half-delivered. Nothing is merged.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from apimend.agents.base import RunBudget
from apimend.agents.liaison import StaticLiaison
from apimend.agents.watcher import StaticWatcher
from apimend.config import ApimendConfig
from apimend.errors import GitHubError, ToolError
from apimend.log import get_logger
from apimend.models import Decision, Delivery, RunState, Stage
from apimend.orchestrator.pipeline import Pipeline, check_fix_inputs, commit_message
from apimend.orchestrator.stages import Stages, build_stages
from apimend.registry.schema import Manifest
from apimend.tools import sandbox
from apimend.tools.checks import find_python
from apimend.tools.github import (
    CreatedItem,
    GitHubClient,
    check_repo_name,
    delete_branch,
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
) -> RunResult:
    manifest = check_fix_inputs(manifest, from_spec, to_spec)
    check_repo_name(target.repo)
    release = manifest.release.id
    if config.providers and manifest.provider.id not in config.providers:
        _log.info("github_run.provider_not_configured", provider=manifest.provider.id)
        return RunResult(state=RunState(repo=repo), release_id=release)
    interpreter = find_python(repo, python)
    branch = f"apimend/{release}"

    async with GitHubClient(
        target.repo, target.token, api_url=target.api_url, transport=target.transport
    ) as gh:
        handled: dict[str, str] = {}
        for item in await gh.list_tracked():
            for change_id in item.meta.change_ids:
                handled.setdefault(change_id, item.url)
        change_ids = [c.id for c in manifest.changes]
        duplicates = {cid: handled[cid] for cid in change_ids if cid in handled}
        if len(duplicates) == len(change_ids):
            decisions = [
                Decision(change_id=cid, action="skip", reasons=[f"already handled in {url}"])
                for cid, url in duplicates.items()
            ]
            _log.info("github_run.all_handled", changes=len(change_ids))
            return RunResult(
                state=RunState(repo=repo, decisions=decisions),
                release_id=release,
                duplicates=duplicates,
            )

        if config.autonomy in ("draft_pr", "pr"):
            await sandbox.check_new_branch(repo, branch)
        stages = stages or build_stages(
            config,
            from_spec=from_spec,
            to_spec=to_spec,
            python=interpreter,
            test_env=test_env,
            from_document=from_document,
            use_llm=use_llm,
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
            handled=duplicates,
        )
        opened: list[tuple[Delivery, CreatedItem]] = []
        pushed: str | None = None
        async with sandbox.worktree(repo) as wt:
            state = await pipeline.run(
                RunState(repo=repo, workspace=wt.repo_dir), stop_after=Stage.ROUTED
            )
            pr = next((d for d in state.deliveries if d.kind == "pull_request"), None)
            if pr is not None:
                patch, report = state.patch, state.verification
                outcomes = patch.outcomes if patch else []
                applied = {o.change_id for o in outcomes if o.status == "applied"}
                # The policy only routes verified fixes to a PR; check it again here,
                # because this is the step that publishes code.
                if (
                    patch is None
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

    _log.info("github_run.done", opened=len(opened), duplicates=len(duplicates))
    return RunResult(
        state=state.model_copy(update={"workspace": None}),
        release_id=release,
        opened=opened,
        duplicates=duplicates,
        branch=pushed,
        budget=stages.budget,
    )
