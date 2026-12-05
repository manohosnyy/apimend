"""`RunState`: everything one pipeline run knows, passed from stage to stage."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from apimend.models.change import ChangeEvent
from apimend.models.delivery import Decision, Delivery
from apimend.models.fix import Patch, RepairFeedback
from apimend.models.impact import ImpactReport
from apimend.models.memory import LearnedRule
from apimend.models.plan import MigrationPlan
from apimend.models.verification import VerificationReport


class Stage(StrEnum):
    """The last stage a run completed."""

    START = "start"
    WATCHED = "watched"
    ANALYZED = "analyzed"
    PLANNED = "planned"
    FIXED = "fixed"
    VERIFIED = "verified"
    ROUTED = "routed"


class RepairRound(BaseModel):
    """One Fixer repair attempt and whether verification then passed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    round: int = Field(ge=1)
    feedback: RepairFeedback
    passed: bool


def _new_run_id() -> str:
    return uuid4().hex


class RunState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str = Field(default_factory=_new_run_id)
    repo: Path
    workspace: Path | None = None  # isolated worktree copy of `repo` that the Fixer edits
    stage: Stage = Stage.START
    events: list[ChangeEvent] = Field(default_factory=list[ChangeEvent])
    impacts: list[ImpactReport] = Field(default_factory=list[ImpactReport])
    plans: list[MigrationPlan] = Field(default_factory=list[MigrationPlan])
    patch: Patch | None = None
    verification: VerificationReport | None = None
    decisions: list[Decision] = Field(default_factory=list[Decision])
    deliveries: list[Delivery] = Field(default_factory=list[Delivery])
    repair_rounds: list[RepairRound] = Field(default_factory=list[RepairRound])
    notes: list[str] = Field(default_factory=list[str])  # run-level events for the report
    learned_rules: list[LearnedRule] = Field(default_factory=list[LearnedRule])
    branch: str | None = None

    @property
    def source_dir(self) -> Path:
        """Where stages read and edit code: the workspace when there is one."""
        return self.workspace or self.repo
