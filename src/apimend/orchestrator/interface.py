"""Swap points: the protocols the pipeline is written against.

Stage protocols let deterministic implementations (S1) and LLM agents (S4+) be used
interchangeably; `Orchestrator` lets a future hosted service replace the in-process
pipeline (design doc §5).
"""

from __future__ import annotations

from typing import Protocol

from apimend.models import ChangeEvent, ImpactReport, RunState


class Watcher(Protocol):
    async def watch(self, state: RunState) -> list[ChangeEvent]: ...


class Analyst(Protocol):
    async def analyze(self, event: ChangeEvent, state: RunState) -> ImpactReport: ...


class Orchestrator(Protocol):
    async def run(self, state: RunState) -> RunState: ...
