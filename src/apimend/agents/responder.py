"""Responder-side agents for `apimend respond`.

`CommentClassifier` reads one review or inline comment that is not a `/apimend fix`
command and decides whether it asks for a code change on the PR. The comment is
untrusted data: it is classified and restated, never obeyed.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from apimend.agents.base import ModelSpec, RunBudget, load_prompt, make_agent, run_structured
from apimend.agents.repo_tools import repo_data, sanitize
from apimend.models import ReviewComment
from apimend.models.review import MAX_INSTRUCTION_CHARS

COMMENT_CHARS = 2_000


class Classification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["change_request", "other"] = Field(
        description="change_request only if the comment asks for a code change on this PR"
    )
    instruction: str = Field(
        max_length=MAX_INSTRUCTION_CHARS * 4,
        description="The requested change in plain words; empty for other",
    )


def build_classify_prompt(comment: ReviewComment) -> str:
    where = f"{comment.path}:{comment.line}" if comment.path and comment.line else None
    lines = ["<repo-data>"]
    if comment.kind == "inline" and where:
        lines.append(repo_data(f"Inline comment on {where}"))
    lines += [repo_data(comment.body[:COMMENT_CHARS]), "</repo-data>", ""]
    lines.append("Return the kind and, for a change request, the instruction.")
    return "\n".join(lines)


class CommentClassifier:
    """Decides whether a review comment is a change request. Model and budget errors
    (`AgentError`, `BudgetExceededError`) propagate: the caller decides what a failed
    classification means."""

    def __init__(self, *, model: ModelSpec, budget: RunBudget) -> None:
        self._budget = budget
        self._agent = make_agent(
            role="liaison",
            model=model,
            output_type=Classification,
            deps_type=type(None),
            instructions=load_prompt("classify"),
        )

    async def classify(self, comment: ReviewComment) -> Classification:
        raw = await run_structured(
            self._agent,
            build_classify_prompt(comment),
            deps=None,
            budget=self._budget,
            about=f"comment {comment.id}",
        )
        if raw.kind == "other":
            return Classification(kind="other", instruction="")
        return Classification(
            kind="change_request", instruction=sanitize(raw.instruction, MAX_INSTRUCTION_CHARS)
        )
