"""`RunState`: everything one pipeline run knows, passed from stage to stage."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from apimend.models.change import ChangeEvent
from apimend.models.fix import Patch
from apimend.models.impact import ImpactReport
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

    @property
    def source_dir(self) -> Path:
        """Where stages read and edit code: the workspace when there is one."""
        return self.workspace or self.repo
