"""`MigrationPlan`: how the Planner decided to fix one change."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from apimend.models.change import Location, OperationRef, TransformSpec
from apimend.models.impact import CallSite

# codemod: deterministic transforms; llm_edit: an LLM Fixer edits (S5); report_only: no edit.
FixStrategy = Literal["codemod", "llm_edit", "report_only"]


class MigrationPlan(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    change_id: str
    strategy: FixStrategy
    operation: OperationRef
    location: Location
    transforms: list[TransformSpec] = Field(default_factory=list[TransformSpec])
    sites: list[CallSite] = Field(default_factory=list[CallSite])
    reason: str  # one line, shown in the report
