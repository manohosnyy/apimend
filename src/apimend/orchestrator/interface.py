"""Swap points: the protocols the pipeline is written against.

Stage protocols let deterministic implementations (S1, S2) and LLM agents (S4+) be used
interchangeably; `Orchestrator` lets a future hosted service replace the in-process
pipeline (design doc §5).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from apimend.models import (
    ChangeEvent,
    ChangeRequest,
    Delivery,
    ImpactReport,
    MigrationPlan,
    Patch,
    RepairFeedback,
    RunState,
    VerificationReport,
)


class Watcher(Protocol):
    async def watch(self, state: RunState) -> list[ChangeEvent]: ...


class Analyst(Protocol):
    async def analyze(self, event: ChangeEvent, state: RunState) -> ImpactReport: ...


class Planner(Protocol):
    async def plan(
        self, event: ChangeEvent, impact: ImpactReport, state: RunState
    ) -> MigrationPlan: ...


class Fixer(Protocol):
    """Edits `state.source_dir` and returns the resulting diff."""

    async def fix(self, plans: Sequence[MigrationPlan], state: RunState) -> Patch: ...


@runtime_checkable
class RepairingFixer(Fixer, Protocol):
    """A Fixer that can take verification feedback and try again (the LLM Fixer)."""

    async def repair(
        self, plans: Sequence[MigrationPlan], feedback: RepairFeedback, state: RunState
    ) -> Patch: ...


@runtime_checkable
class RevisingFixer(Fixer, Protocol):
    """A Fixer that can revise an open PR by instruction (`apimend respond`)."""

    async def revise(
        self,
        requests: Sequence[ChangeRequest],
        state: RunState,
        *,
        base: str,
        scope: frozenset[str],
        feedback: RepairFeedback | None = None,
    ) -> Patch: ...


class Verifier(Protocol):
    """Judges a `Patch` on its own: it never sees how the Fixer reasoned."""

    async def verify(self, patch: Patch, state: RunState) -> VerificationReport: ...


class Liaison(Protocol):
    """Writes the PRs and issues for `state.decisions`. It never opens them itself."""

    async def compose(self, state: RunState) -> list[Delivery]: ...


class Orchestrator(Protocol):
    async def run(self, state: RunState) -> RunState: ...
