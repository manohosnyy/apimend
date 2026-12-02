"""`RunState`: everything one pipeline run knows, passed from stage to stage."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from apimend.models.change import ChangeEvent
from apimend.models.impact import ImpactReport


class Stage(StrEnum):
    """The last stage a run completed."""

    START = "start"
    WATCHED = "watched"
    ANALYZED = "analyzed"


def _new_run_id() -> str:
    return uuid4().hex


class RunState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str = Field(default_factory=_new_run_id)
    repo: Path
    stage: Stage = Stage.START
    events: list[ChangeEvent] = Field(default_factory=list[ChangeEvent])
    impacts: list[ImpactReport] = Field(default_factory=list[ImpactReport])
