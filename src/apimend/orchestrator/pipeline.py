"""The pipeline as an explicit state machine over `RunState`.

Each transition maps the stage a run has completed to the step that advances it.
Steps return a new `RunState`; they never mutate the one they were given.
S1 covers Watcher -> Analyst; later slices add Planner, Fixer, Verifier and Liaison.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

from apimend.agents.analyst import StaticAnalyst
from apimend.agents.watcher import StaticWatcher
from apimend.errors import ManifestError, ToolError
from apimend.log import get_logger
from apimend.models import RunState, Stage
from apimend.orchestrator.interface import Analyst, Watcher
from apimend.registry.schema import Manifest
from apimend.registry.validation import missing_operation_targets
from apimend.tools.openapi_spec import SpecIndex

_log = get_logger("apimend.orchestrator.pipeline")

Step = Callable[[RunState], Awaitable[RunState]]


class Pipeline:
    def __init__(self, *, watcher: Watcher, analyst: Analyst) -> None:
        self._watcher = watcher
        self._analyst = analyst
        self._transitions: dict[Stage, Step] = {
            Stage.START: self._watch,
            Stage.WATCHED: self._analyze,
        }

    async def run(self, state: RunState, *, stop_after: Stage = Stage.ANALYZED) -> RunState:
        while state.stage != stop_after and (step := self._transitions.get(state.stage)):
            state = await step(state)
        return state

    async def _watch(self, state: RunState) -> RunState:
        events = await self._watcher.watch(state)
        _log.info("pipeline.stage", stage=Stage.WATCHED.value, events=len(events))
        return state.model_copy(update={"stage": Stage.WATCHED, "events": events})

    async def _analyze(self, state: RunState) -> RunState:
        impacts = [await self._analyst.analyze(event, state) for event in state.events]
        _log.info(
            "pipeline.stage",
            stage=Stage.ANALYZED.value,
            call_sites=sum(len(r.call_sites) for r in impacts),
        )
        return state.model_copy(update={"stage": Stage.ANALYZED, "impacts": impacts})


async def scan(repo: Path, manifest: Manifest, spec: SpecIndex) -> RunState:
    """Watch + analyze one manifest against `repo`, with the deterministic stages."""
    missing = missing_operation_targets(manifest, spec.operations)
    if missing:
        raise ManifestError("manifest targets are missing from the spec: " + "; ".join(missing))
    if not spec.servers:
        # Without one, no URL can resolve and the scan would report a false all-clear.
        raise ToolError("the OpenAPI spec has no absolute server URL; cannot resolve call sites")
    pipeline = Pipeline(watcher=StaticWatcher(manifest), analyst=StaticAnalyst(spec))
    return await pipeline.run(RunState(repo=repo))
