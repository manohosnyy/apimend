"""What the Liaison does with each change, and the policy vocabulary it is routed by."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# The repo's `autonomy` setting: an upper bound on what any change can produce.
Autonomy = Literal["report", "issue", "draft_pr", "pr"]
# What one change gets, least to most autonomous. `pr` is ready for review, never merged.
Action = Literal["skip", "report", "issue", "draft_pr", "pr"]


class Decision(BaseModel):
    """The action the policy chose for one change, and the signals that bound it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    change_id: str
    action: Action
    reasons: list[str] = Field(default_factory=list[str])
