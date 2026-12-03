"""`MigrationPlan`: how the Planner decided to fix one change."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from apimend.models.change import TargetLocation, TargetRef, TransformSpec
from apimend.models.impact import CallSite

# codemod: deterministic transforms; llm_edit: the LLM Fixer edits; escalate: a human
# must (no fixer, or the Planner judged it); report_only: no code fix exists.
FixStrategy = Literal["codemod", "llm_edit", "escalate", "report_only"]


class MigrationPlan(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    change_id: str
    strategy: FixStrategy
    operation: TargetRef
    location: TargetLocation
    transforms: list[TransformSpec] = Field(default_factory=list[TransformSpec])
    sites: list[CallSite] = Field(default_factory=list[CallSite])  # to edit
    escalated: list[CallSite] = Field(default_factory=list[CallSite])  # left to a human
    instructions: list[str] = Field(default_factory=list[str])  # Planner steps for the Fixer
    # codemod plans: sites the transforms leave unresolved may go to the LLM Fixer.
    llm_glue: bool = False
    reason: str  # one line, shown in the report
