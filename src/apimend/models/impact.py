"""`ImpactReport`: which call sites in the consumer repo a change affects."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from apimend.models.change import OperationRef


class CallSite(BaseModel):
    """One place in the consumer repo that calls the changed operation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    file: str  # POSIX path relative to the repo root
    line: int = Field(ge=1)
    column: int = Field(ge=1)
    client: str  # e.g. "requests", "httpx.AsyncClient"
    operation: OperationRef
    url: str  # resolved URL template; interpolations are "{}"
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    found_by: Literal["static", "llm"] = "static"


class ImpactReport(BaseModel):
    """The Analyst's answer for one change."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    change_id: str
    call_sites: list[CallSite] = Field(default_factory=list[CallSite])
