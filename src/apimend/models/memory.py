"""Repo memory, recovery layer (design doc §9): metadata apimend leaves on GitHub.

Metadata only: change ids, the release, the run and the action. Never code,
payloads or secrets.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class PRMeta(BaseModel):
    """The hidden `<!-- apimend:meta {...} -->` block in every PR and issue body."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: Literal[1] = 1
    release: str
    run_id: str
    action: Literal["issue", "draft_pr", "pr"]
    change_ids: list[str] = Field(min_length=1)


class TrackedItem(BaseModel):
    """An existing apimend PR or issue, read back for dedup."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    number: int
    kind: Literal["pull_request", "issue"]
    state: Literal["open", "closed"]
    merged: bool
    url: str
    meta: PRMeta
