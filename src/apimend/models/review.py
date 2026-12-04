"""A human comment on an apimend PR, read back for outcome learning."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict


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
