"""The pipeline as an explicit state machine over `RunState`.

Each transition maps the stage a run has completed to the step that advances it.
Steps return a new `RunState`; they never mutate the one they were given. A stage
whose implementation isn't given has no transition, so the run stops before it.
Watcher -> Analyst -> Planner -> Fixer -> Verifier -> (policy + Liaison). Changes in
`handled` (already delivered on GitHub) are dropped after the Watcher with a `skip`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from apimend.agents.analyst import StaticAnalyst
from apimend.agents.fixer import StaticFixer
from apimend.agents.planner import StaticPlanner
from apimend.agents.verifier import StaticVerifier
from apimend.agents.watcher import StaticWatcher
from apimend.errors import ManifestError, SandboxError, ToolError
from apimend.log import get_logger
from apimend.models import Autonomy, Decision, Patch, RunState, Stage
from apimend.orchestrator import policy
from apimend.orchestrator.interface import Analyst, Fixer, Liaison, Planner, Verifier, Watcher
from apimend.registry.schema import Manifest
from apimend.registry.validation import missing_operation_targets, missing_to_version_targets
from apimend.tools import sandbox
from apimend.tools.checks import find_python
from apimend.tools.contract_check import check_spec
from apimend.tools.openapi_spec import SpecIndex

_log = get_logger("apimend.orchestrator.pipeline")

Step = Callable[[RunState], Awaitable[RunState]]


class Pipeline:
    def __init__(
        self,
        *,
        watcher: Watcher,
        analyst: Analyst,
        planner: Planner | None = None,
        fixer: Fixer | None = None,
        verifier: Verifier | None = None,
        liaison: Liaison | None = None,
        autonomy: Autonomy = "draft_pr",
        handled: Mapping[str, str] | None = None,
    ) -> None:
        self._watcher = watcher
        self._analyst = analyst
        self._handled = dict(handled or {})
        self._transitions: dict[Stage, Step] = {
            Stage.START: self._watch,
            Stage.WATCHED: self._analyze,
        }
        if planner is not None:
            self._transitions[Stage.ANALYZED] = self._planning(planner)
        if fixer is not None:
            self._transitions[Stage.PLANNED] = self._fixing(fixer)
        if verifier is not None:
            self._transitions[Stage.FIXED] = self._verifying(verifier)
        if liaison is not None:
            self._transitions[Stage.VERIFIED] = self._routing(liaison, autonomy)

    async def run(self, state: RunState, *, stop_after: Stage = Stage.ANALYZED) -> RunState:
        while state.stage != stop_after and (step := self._transitions.get(state.stage)):
            state = await step(state)
        return state

    async def _watch(self, state: RunState) -> RunState:
        watched = await self._watcher.watch(state)
        events = [e for e in watched if e.change_id not in self._handled]
        duplicates = [
            Decision(
                change_id=e.change_id,
                action="skip",
                reasons=[f"already handled in {self._handled[e.change_id]}"],
            )
            for e in watched
            if e.change_id in self._handled
        ]
        _log.info(
            "pipeline.stage",
            stage=Stage.WATCHED.value,
            events=len(events),
            duplicates=len(duplicates),
        )
        return state.model_copy(
            update={
                "stage": Stage.WATCHED,
                "events": events,
                "decisions": [*state.decisions, *duplicates],
            }
        )

    async def _analyze(self, state: RunState) -> RunState:
        impacts = [await self._analyst.analyze(event, state) for event in state.events]
        _log.info(
            "pipeline.stage",
            stage=Stage.ANALYZED.value,
            call_sites=sum(len(r.call_sites) for r in impacts),
        )
        return state.model_copy(update={"stage": Stage.ANALYZED, "impacts": impacts})

    @staticmethod
    def _planning(planner: Planner) -> Step:
        async def step(state: RunState) -> RunState:
            impacts = {report.change_id: report for report in state.impacts}
            plans = [
                await planner.plan(event, impacts[event.change_id], state)
                for event in state.events
                if event.change_id in impacts and impacts[event.change_id].call_sites
            ]
            _log.info("pipeline.stage", stage=Stage.PLANNED.value, plans=len(plans))
            return state.model_copy(update={"stage": Stage.PLANNED, "plans": plans})

        return step

    @staticmethod
    def _fixing(fixer: Fixer) -> Step:
        async def step(state: RunState) -> RunState:
            patch = await fixer.fix(state.plans, state)
            _log.info("pipeline.stage", stage=Stage.FIXED.value, files=len(patch.files))
            return state.model_copy(update={"stage": Stage.FIXED, "patch": patch})

        return step

    @staticmethod
    def _verifying(verifier: Verifier) -> Step:
        async def step(state: RunState) -> RunState:
            report = None
            if state.patch is not None and state.patch.diff:
                report = await verifier.verify(state.patch, state)
            _log.info(
                "pipeline.stage",
                stage=Stage.VERIFIED.value,
                passed=report.passed if report else None,
            )
            return state.model_copy(update={"stage": Stage.VERIFIED, "verification": report})

        return step

    @staticmethod
    def _routing(liaison: Liaison, autonomy: Autonomy) -> Step:
        async def step(state: RunState) -> RunState:
            sites = {r.change_id: len(r.call_sites) for r in state.impacts}
            decisions = [
                policy.route(
                    event,
                    call_sites=sites.get(event.change_id, 0),
                    patch=state.patch,
                    verification=state.verification,
                    autonomy=autonomy,
                )
                for event in state.events
            ]
            routed = state.model_copy(update={"decisions": [*state.decisions, *decisions]})
            deliveries = await liaison.compose(routed)
            _log.info(
                "pipeline.stage",
                stage=Stage.ROUTED.value,
                actions=[d.action for d in decisions],
                deliveries=len(deliveries),
            )
            return routed.model_copy(update={"stage": Stage.ROUTED, "deliveries": deliveries})

        return step


def _preflight(manifest: Manifest, spec: SpecIndex) -> None:
    missing = missing_operation_targets(manifest, spec.operations)
    if missing:
        raise ManifestError("manifest targets are missing from the spec: " + "; ".join(missing))
    if not spec.servers:
        # Without one, no URL can resolve and the scan would report a false all-clear.
        raise ToolError("the OpenAPI spec has no absolute server URL; cannot resolve call sites")


def check_fix_inputs(manifest: Manifest, from_spec: SpecIndex, to_spec: Mapping[str, Any]) -> None:
    """Everything a fix run can check up front, so it never fails after the tests ran."""
    _preflight(manifest, from_spec)
    missing = missing_to_version_targets(manifest, SpecIndex.from_document(to_spec).operations)
    if missing:
        raise ManifestError(
            "manifest targets are missing from the to_version spec: " + "; ".join(missing)
        )
    check_spec(to_spec)


def commit_message(manifest: Manifest, patch: Patch) -> str:
    fixed = sorted({o.change_id for o in patch.outcomes if o.status == "applied"})
    return (
        f"fix({manifest.provider.id}): migrate to API {manifest.release.to_version}\n\n"
        + "\n".join(fixed)
    )


async def scan(
    repo: Path, manifest: Manifest, spec: SpecIndex, *, analyst: Analyst | None = None
) -> RunState:
    """Watch + analyze one manifest against `repo`. `analyst` defaults to the
    deterministic `StaticAnalyst`."""
    _preflight(manifest, spec)
    pipeline = Pipeline(watcher=StaticWatcher(manifest), analyst=analyst or StaticAnalyst(spec))
    return await pipeline.run(RunState(repo=repo))


@dataclass(frozen=True)
class FixResult:
    state: RunState
    release_id: str
    to_version: str
    branch: str | None  # set only when verification passed and a commit was made
    commit: str | None
    commit_error: str | None = None  # verification passed but the branch wasn't created


async def fix(
    repo: Path,
    manifest: Manifest,
    from_spec: SpecIndex,
    to_spec: Mapping[str, Any],
    *,
    python: Path | None = None,
    branch: str | None = None,
    test_env: Mapping[str, str] | None = None,
    from_document: Mapping[str, Any] | None = None,
) -> FixResult:
    """Fix, verify and (if verified) commit a local branch, in an isolated worktree.

    The user's working tree is never touched: the run starts from `HEAD` in a temp
    worktree, which is removed afterwards. Only the Fixer's files are committed.
    The repo's tests get an allowlisted environment plus `test_env`.
    """
    check_fix_inputs(manifest, from_spec, to_spec)
    interpreter = find_python(repo, python)
    branch_name = branch or f"apimend/{manifest.release.id}"
    await sandbox.check_new_branch(repo, branch_name)
    pipeline = Pipeline(
        watcher=StaticWatcher(manifest),
        analyst=StaticAnalyst(from_spec),
        planner=StaticPlanner(),
        fixer=StaticFixer(),
        verifier=StaticVerifier(to_spec, python=interpreter, env=test_env, from_spec=from_document),
    )
    commit: str | None = None
    commit_error: str | None = None
    async with sandbox.worktree(repo) as wt:
        state = await pipeline.run(
            RunState(repo=repo, workspace=wt.repo_dir), stop_after=Stage.VERIFIED
        )
        patch, report = state.patch, state.verification
        if patch is not None and patch.files and report is not None and report.passed:
            message = commit_message(manifest, patch)
            try:
                commit = await sandbox.commit_branch(
                    wt,
                    branch=branch_name,
                    files=patch.files,
                    expected_diff=patch.diff,
                    message=message,
                )
            except SandboxError as exc:
                # Keep the verified result: the report still says what was checked.
                commit_error = str(exc)
                _log.warning("pipeline.commit_failed", error=commit_error)
    return FixResult(
        state=state.model_copy(update={"workspace": None}),
        release_id=manifest.release.id,
        to_version=manifest.release.to_version,
        branch=branch_name if commit else None,
        commit=commit,
        commit_error=commit_error,
    )
