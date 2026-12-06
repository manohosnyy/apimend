"""What the Liaison does with each change, and the policy vocabulary it is routed by."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# The repo's `autonomy` setting: an upper bound on what any change can produce.
Autonomy = Literal["report", "issue", "draft_pr", "pr"]
# What one change gets, least to most autonomous. `pr` is ready for review, never merged.
Action = Literal["skip", "report", "digest", "issue", "draft_pr", "pr"]


class Decision(BaseModel):
    """The action the policy chose for one change, and the signals that bound it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    change_id: str
    action: Action
    reasons: list[str] = Field(default_factory=list[str])


class Delivery(BaseModel):
    """A PR or issue the Liaison wrote. The orchestrator opens it; agents never do."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["pull_request", "issue"]
    draft: bool = False
    title: str
    body: str
    change_ids: list[str] = Field(min_length=1)
