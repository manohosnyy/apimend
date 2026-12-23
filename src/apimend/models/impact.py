"""`ImpactReport`: which call sites in the consumer repo a change affects."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from apimend.models.change import TargetRef


class CallSite(BaseModel):
    """One place in the consumer repo that calls the changed operation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    file: str  # POSIX path relative to the repo root
    line: int = Field(ge=1)
    column: int = Field(ge=1)
    client: str  # e.g. "requests", "httpx.AsyncClient", "acmepay.Charge.create" (SDK)
    operation: TargetRef
    url: str | None = None  # resolved URL template ("{}" per interpolation); None if unknown
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    found_by: Literal["static", "llm"] = "static"
    reasoning: str | None = None  # why the LLM Analyst thinks the site is affected


class ImpactReport(BaseModel):
    """The Analyst's answer for one change."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    change_id: str
    call_sites: list[CallSite] = Field(default_factory=list[CallSite])
    notes: list[str] = Field(default_factory=list[str])  # e.g. why the LLM pass stopped
    # The LLM pass started and stopped (model error, budget or time used up): `call_sites`
    # holds only what static analysis found. False when no model is set up.
    llm_failed: bool = False
    # A version bump only: what looks like a call another change of the release breaks, on an
    # SDK client or object the scan can't follow, `<symbol> (<file>:<line>)`. It is no site of
    # any change.
    unscanned_calls: list[str] = Field(default_factory=list[str])
    # A version bump only: why no edit can move the version, when the repo sends the old one
    # because its SDK release does. No other change of the release may ship then: it would be
    # written for a version the repo doesn't send.
    unmovable_version: str | None = None
    # A version bump only: every version the repo's requests send, oldest first: those the
    # code sets, else the one its locked SDK release does. Empty when that isn't known.
    code_versions: list[str] = Field(default_factory=list[str])
    # Every change of the release: that the code sends no version, so the provider uses its
    # default, and what to send instead. No PR may be more than a draft then: its fix is for
    # a version the code doesn't send.
    assumed_version: str | None = None
