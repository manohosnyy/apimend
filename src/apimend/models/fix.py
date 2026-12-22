"""`Patch`: what the Fixer changed. Facts only: the Verifier never sees the Fixer's reasoning."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# applied: rewritten; not_present: the call doesn't send the field; unresolved: needs a human/LLM.
SiteStatus = Literal["applied", "not_present", "unresolved"]
EditedBy = Literal["codemod", "llm"]


class SiteOutcome(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    change_id: str
    file: str  # POSIX path relative to the repo root
    line: int = Field(ge=1)
    column: int = Field(ge=1)
    status: SiteStatus
    detail: str = ""
    by: EditedBy = "codemod"
    # Where the call starts after the edit, when an edit moved it (LLM edits add lines).
    after_line: int | None = Field(default=None, ge=1)
    after_column: int | None = Field(default=None, ge=1)


class Patch(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    diff: str  # unified diff, paths relative to the repo root
    files: list[str] = Field(default_factory=list[str])
    outcomes: list[SiteOutcome] = Field(default_factory=list[SiteOutcome])
    # The LLM Fixer edited files (whatever it claimed per site): the diff needs the Critic.
    llm_edits: bool = False
    # change id -> the test files whose pinned auth scheme `update_auth_test_expectations`
    # rewrote for that change (they are in the diff, not in the outcomes).
    test_expectations: dict[str, list[str]] = Field(default_factory=dict[str, list[str]])
    # change id -> the API versions its version bump replaced in the code, oldest first.
    moved_versions: dict[str, list[str]] = Field(default_factory=dict[str, list[str]])

    @property
    def applied(self) -> bool:
        return any(o.status == "applied" for o in self.outcomes)


class RepairFeedback(BaseModel):
    """What the Verifier found wrong, for the Fixer's next round. Facts only."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    round: int = Field(ge=1)
    failed_checks: list[str] = Field(default_factory=list[str])
    contract_violations: list[str] = Field(default_factory=list[str])
    objections: list[str] = Field(default_factory=list[str])  # the Critic's
    test_output: list[str] = Field(default_factory=list[str])  # failure lines from the tests
