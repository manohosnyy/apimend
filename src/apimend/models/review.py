"""Human comments on an apimend PR (outcome learning, `apimend respond`) and what a
revision did about them."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from apimend.models.verification import VerificationReport

MAX_INSTRUCTION_CHARS = 1000
MAX_REQUESTS = 10


class ReviewComment(BaseModel):
    """`association` is GitHub's `author_association` (e.g. "OWNER", "MEMBER")."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: int
    author: str
    association: str
    kind: Literal["comment", "review", "inline"]
    body: str
    path: str | None = None
    line: int | None = None
    created_at: str = ""


class ChangeRequest(BaseModel):
    """One `/apimend fix` instruction, with the comment ids it answers."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    comment_ids: list[int] = Field(min_length=1)
    instruction: str = Field(max_length=MAX_INSTRUCTION_CHARS)
    path: str | None = None
    line: int | None = None


class ReplyMeta(BaseModel):
    """The JSON inside an apimend reply's marker comment."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    answered: list[int]


class RespondEvent(BaseModel):
    """The comment event that triggered `apimend respond`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    pr: int
    author: str
    association: str
    user_type: str
    body: str
    comment_id: int


class RevisionResult(BaseModel):
    """What one `respond` revision did. `pushed` is the new head sha when a commit was
    pushed; `moved` is set when the push lost its lease (someone pushed meanwhile).
    `notes` are deterministic apimend text for the reply, never model or comment text."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    pushed: str | None = None
    files: list[str] = Field(default_factory=list[str])
    verification: VerificationReport | None = None
    notes: list[str] = Field(default_factory=list[str])
    moved: bool = False
