"""The pipeline as an explicit state machine over `RunState`.

Each transition maps the stage a run has completed to the step that advances it.
Steps return a new `RunState`; they never mutate the one they were given. A stage
whose implementation isn't given has no transition, so the run stops before it.
Watcher -> Analyst -> Planner -> Fixer -> Verifier -> (policy + Liaison). Changes in
`handled` (already delivered on GitHub; change id -> why) are dropped after the Watcher
with a `skip` that gives that reason; `pending` (those whose item is no merged PR; change
id -> URL) holds back a release's version bump at routing.

Verification includes the repair loop: while a fix fails verification for a reason a
repair can address, a `RepairingFixer` gets the feedback, up to `max_repair_rounds`.
An LLM fix that still fails is dropped: the workspace is reset and the codemods are
verified on their own. Running out of LLM budget or time stops LLM work the same way,
with a note; it never fails the run.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from apimend.agents.analyst import StaticAnalyst
from apimend.agents.fixer import StaticFixer
from apimend.agents.liaison import migration_title, versions_past
from apimend.agents.planner import StaticPlanner
from apimend.agents.watcher import StaticWatcher
from apimend.config import ApimendConfig
from apimend.errors import BudgetExceededError, ManifestError, SandboxError, ToolError
from apimend.log import get_logger
from apimend.models import (
    Autonomy,
    ChangeEvent,
    Decision,
    ImpactReport,
    LearnedRule,
    MigrationPlan,
    Patch,
    RepairRound,
    RunState,
    SiteOutcome,
    Stage,
    VerificationReport,
)
from apimend.orchestrator import policy
from apimend.orchestrator.interface import (
    Analyst,
    Fixer,
    Liaison,
    Planner,
    RepairingFixer,
    Verifier,
    Watcher,
)
from apimend.orchestrator.repair import feedback_from
from apimend.orchestrator.stages import Stages, build_stages
from apimend.registry.schema import Change, Manifest, WebhookTarget
from apimend.registry.validation import (
    missing_operation_targets,
    missing_to_version_targets,
    missing_webhook_targets,
    removed_targets,
)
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
        pending: Mapping[str, str] | None = None,
        max_repair_rounds: int = 0,
    ) -> None:
        self._watcher = watcher
        self._analyst = analyst
        self._handled = dict(handled or {})
        self._fixer = fixer
        self._max_rounds = max_repair_rounds
        self._transitions: dict[Stage, Step] = {
            Stage.START: self._watch,
            Stage.WATCHED: self._analyze,
        }
        if planner is not None:
            self._transitions[Stage.ANALYZED] = self._planning(planner)
        if fixer is not None:
            self._transitions[Stage.PLANNED] = self._fixing(fixer)
        if verifier is not None:
            self._transitions[Stage.FIXED] = self._verifying(verifier, fixer)
        if liaison is not None:
            self._transitions[Stage.VERIFIED] = self._routing(liaison, autonomy, pending or {})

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
                reasons=[self._handled[e.change_id]],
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
        # The report and the Liaison render run notes: an analysis note (a handler the
        # resolver could not follow, an LLM pass that stopped) must reach them too.
        notes = [*state.notes, *(f"{r.change_id}: {note}" for r in impacts for note in r.notes)]
        if (assumed := _assumed_note(state.events, impacts)) is not None:
            notes.append(assumed)
        return state.model_copy(
            update={"stage": Stage.ANALYZED, "impacts": impacts, "notes": notes}
        )

    @staticmethod
    def _planning(planner: Planner) -> Step:
        async def step(state: RunState) -> RunState:
            impacts = {report.change_id: report for report in state.impacts}
            plans: list[MigrationPlan] = []
            notes = list(state.notes)
            current: Planner = planner
            for event in state.events:
                impact = impacts.get(event.change_id)
                if impact is None or not impact.call_sites:
                    continue
                try:
                    plans.append(await current.plan(event, impact, state))
                except BudgetExceededError as exc:
                    notes.append(_budget_note(exc, "planning"))
                    current = StaticPlanner()  # the routing table: no more model calls
                    plans.append(await current.plan(event, impact, state))
            _log.info("pipeline.stage", stage=Stage.PLANNED.value, plans=len(plans))
            return state.model_copy(update={"stage": Stage.PLANNED, "plans": plans, "notes": notes})

        return step

    @staticmethod
    def _fixing(fixer: Fixer) -> Step:
        async def step(state: RunState) -> RunState:
            try:
                patch = await fixer.fix(state.plans, state)
            except BudgetExceededError as exc:
                state = _noted(state, _budget_note(exc, "fixing"))
                patch = await _codemod_only(state, None, _stopped(exc))
            _log.info("pipeline.stage", stage=Stage.FIXED.value, files=len(patch.files))
            return state.model_copy(update={"stage": Stage.FIXED, "patch": patch})

        return step

    def _verifying(self, verifier: Verifier, fixer: Fixer | None) -> Step:
        max_rounds = self._max_rounds

        async def step(state: RunState) -> RunState:
            patch = state.patch
            report: VerificationReport | None = None
            rounds: list[RepairRound] = []
            stopped: str | None = None  # why LLM work stopped early
            if patch is not None and patch.diff:
                phase = "verification"
                try:
                    report = await verifier.verify(patch, state)
                    phase = "repair"
                    while (
                        not report.passed
                        and len(rounds) < max_rounds
                        and isinstance(fixer, RepairingFixer)
                        and (feedback := feedback_from(report, len(rounds) + 1)) is not None
                    ):
                        patch = await fixer.repair(
                            state.plans, feedback, state.model_copy(update={"patch": patch})
                        )
                        report = await verifier.verify(
                            patch, state.model_copy(update={"patch": patch})
                        )
                        rounds.append(
                            RepairRound(
                                round=feedback.round, feedback=feedback, passed=report.passed
                            )
                        )
                except BudgetExceededError as exc:
                    state = _noted(state, _budget_note(exc, phase))
                    stopped = _stopped(exc)  # `report` stays the last one: never a pass
            state = state.model_copy(update={"repair_rounds": [*state.repair_rounds, *rounds]})
            # An LLM edit that work stopped on goes: nobody finished checking it. One that
            # failed goes too, unless there are no codemods to fall back to: then it stays
            # with its failed report, and policy never ships it.
            has_codemods = any(p.strategy == "codemod" for p in state.plans)
            if (
                patch is not None
                and _llm_edited(patch)
                and (stopped or (has_codemods and (report is None or not report.passed)))
            ):
                reason = stopped or f"LLM fix not verified after {len(rounds)} repair rounds"
                patch = await _codemod_only(state, patch, reason)
                state = _noted(state, _DROPPED_FOR_CODEMODS if has_codemods else _DROPPED)
                fresh = state.model_copy(update={"patch": patch})
                report = await verifier.verify(patch, fresh) if patch.diff else None
            _log.info(
                "pipeline.stage",
                stage=Stage.VERIFIED.value,
                passed=report.passed if report else None,
                repair_rounds=len(rounds),
            )
            return state.model_copy(
                update={"stage": Stage.VERIFIED, "verification": report, "patch": patch}
            )

        return step

    @staticmethod
    def _routing(liaison: Liaison, autonomy: Autonomy, pending: Mapping[str, str]) -> Step:
        async def step(state: RunState) -> RunState:
            decisions = policy.route_all(state, autonomy, pending=pending)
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


_DROPPED = "LLM edits dropped"
_DROPPED_FOR_CODEMODS = f"{_DROPPED}; codemod changes verified on their own"


def _budget_note(exc: BudgetExceededError, stage: str) -> str:
    return f"{exc.what} used up during {stage}; LLM work stopped"


def _stopped(exc: BudgetExceededError) -> str:
    return f"LLM work stopped: {exc.what} used up"


def _assumed_note(events: list[ChangeEvent], impacts: list[ImpactReport]) -> str | None:
    """That the code sends no version and what to send, once per run. Only a PR's routing
    says it otherwise: a local fix isn't routed, and an issue has no fix to merge."""
    found = {r.change_id for r in impacts if r.assumed_version is not None and r.call_sites}
    for event in events:
        default = event.default_version
        if default is not None and event.change_id in found:
            return (
                f"your code sends no {default.header}, so {default.provider_name} uses "
                f"{default.version}: these changes apply once it sends {event.to_version}, "
                "so send that together with the fix"
            )
    return None


def _noted(state: RunState, note: str) -> RunState:
    _log.warning("pipeline.note", note=note)
    return state.model_copy(update={"notes": [*state.notes, note]})


def _llm_edited(patch: Patch) -> bool:
    """Whether the patch holds LLM work, claimed or not."""
    return patch.llm_edits or any(o.by == "llm" and o.status == "applied" for o in patch.outcomes)


async def _codemod_only(state: RunState, previous: Patch | None, reason: str) -> Patch:
    """Reset the workspace and re-apply only the codemods. Every site the LLM was to
    fix becomes `unresolved` with `reason`."""
    root = state.source_dir
    await sandbox.reset(root)
    codemods = [
        p.model_copy(update={"llm_glue": False}) for p in state.plans if p.strategy == "codemod"
    ]
    static = await StaticFixer().fix(codemods, state)
    outcomes = {(o.change_id, o.file, o.line, o.column): o for o in static.outcomes}
    llm_sites = (
        [(o.change_id, o.file, o.line, o.column) for o in previous.outcomes if o.by == "llm"]
        if previous is not None
        else [
            (p.change_id, s.file, s.line, s.column)
            for p in state.plans
            if p.strategy == "llm_edit"
            for s in p.sites
        ]
    )
    for change_id, file, line, column in llm_sites:
        outcomes[(change_id, file, line, column)] = SiteOutcome(
            change_id=change_id,
            file=file,
            line=line,
            column=column,
            status="unresolved",
            detail=reason,
            by="llm",
        )
    ordered = sorted(outcomes.values(), key=lambda o: (o.change_id, o.file, o.line, o.column))
    return static.model_copy(update={"outcomes": ordered})


def _preflight(manifest: Manifest, spec: SpecIndex) -> None:
    missing = missing_operation_targets(manifest, spec.operations)
    if missing:
        raise ManifestError("manifest targets are missing from the spec: " + "; ".join(missing))
    unknown = missing_webhook_targets(manifest, spec.webhooks)
    if unknown:
        raise ManifestError("manifest targets are missing from the spec: " + "; ".join(unknown))
    if not spec.servers:
        # Without one, no URL can resolve and the scan would report a false all-clear.
        raise ToolError("the OpenAPI spec has no absolute server URL; cannot resolve call sites")


def check_fix_inputs(
    manifest: Manifest, from_spec: SpecIndex, to_spec: Mapping[str, Any]
) -> Manifest:
    """Everything a fix run can check up front, so it never fails after the tests ran.
    Returns the manifest to run: a change whose operation is gone from to_version runs as
    `report_only` (reported, never edited), since no code edit migrates a removal."""
    _preflight(manifest, from_spec)
    to_index = SpecIndex.from_document(to_spec)
    operations = to_index.operations
    missing = missing_to_version_targets(manifest, operations)
    if missing:
        raise ManifestError(
            "manifest targets are missing from the to_version spec: " + "; ".join(missing)
        )
    check_spec(to_spec)
    removed = removed_targets(manifest, operations)
    changes = [
        _checked(change, manifest, removed, to_index.webhooks) for change in manifest.changes
    ]
    if changes == manifest.changes:
        return manifest
    return manifest.model_copy(update={"changes": changes})


def _checked(
    change: Change, manifest: Manifest, removed: set[str], to_webhooks: frozenset[str] | None
) -> Change:
    if change.id in removed:
        return _removal(change, manifest.release.to_version)
    target = change.target
    if (
        isinstance(target, WebhookTarget)
        and change.fixability == "auto"
        and (to_webhooks is None or target.event not in to_webhooks)
    ):
        # No to_version contract to verify a handler against: a person reviews it.
        data = change.model_dump(mode="json", by_alias=True, exclude_none=True)
        data["fixability"] = "assisted"
        return Change.model_validate(data)
    return change


def _removal(change: Change, to_version: str) -> Change:
    guidance = (
        f"{change.target.ref} is not in the {to_version} spec: the operation was "
        "removed. Move these calls to its replacement by hand; apimend does not edit them."
    )
    data = change.model_dump(mode="json", by_alias=True, exclude_none=True)
    data["fixability"] = "report_only"
    data["migration"] = {**data["migration"], "transforms": [{"manual": {"guidance": guidance}}]}
    return Change.model_validate(data)


def commit_message(manifest: Manifest, state: RunState, patch: Patch) -> str:
    """The migration PR's title, then the ids of the changes `patch` fixes. `state`: the
    run's, for whether the code is already past the release."""
    fixed = sorted({o.change_id for o in patch.outcomes if o.status == "applied"})
    release = manifest.release
    past = bool(versions_past(state, release.id))
    title = migration_title(manifest.provider.id, release.to_version, past=past)
    return f"{title}\n\n" + "\n".join(fixed)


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
    stages: Stages | None = None,
    learned_rules: list[LearnedRule] | None = None,
) -> FixResult:
    """Fix, verify and (if verified) commit a local branch, in an isolated worktree.

    The user's working tree is never touched: the run starts from `HEAD` in a temp
    worktree, which is removed afterwards. Only the Fixer's files are committed.
    The repo's tests get an allowlisted environment plus `test_env`. Without `stages`
    the run is fully deterministic.
    """
    manifest = check_fix_inputs(manifest, from_spec, to_spec)
    interpreter = find_python(repo, python)
    branch_name = branch or f"apimend/{manifest.release.id}"
    await sandbox.check_new_branch(repo, branch_name)
    stages = stages or build_stages(
        ApimendConfig(),
        from_spec=from_spec,
        to_spec=to_spec,
        python=interpreter,
        test_env=test_env,
        from_document=from_document,
        use_llm=False,
    )
    pipeline = Pipeline(
        watcher=StaticWatcher(manifest),
        analyst=stages.analyst,
        planner=stages.planner,
        fixer=stages.fixer,
        verifier=stages.verifier,
        max_repair_rounds=stages.max_repair_rounds,
    )
    commit: str | None = None
    commit_error: str | None = None
    async with sandbox.worktree(repo) as wt:
        state = await pipeline.run(
            RunState(repo=repo, workspace=wt.repo_dir, learned_rules=learned_rules or []),
            stop_after=Stage.VERIFIED,
        )
        patch, report = state.patch, state.verification
        if patch is not None and patch.files and report is not None and report.passed:
            message = commit_message(manifest, state, patch)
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
