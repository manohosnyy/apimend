"""`ChangeEvent`: one API change the Watcher decided is real and relevant."""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Category = Literal["breaking", "deprecation", "feature", "behavioral"]
Severity = Literal["error", "warn", "info"]
Fixability = Literal["auto", "assisted", "report_only"]
Provenance = Literal["provider", "community", "generated"]
Location = Literal[
    "request.body",
    "request.query",
    "request.header",
    "request.path",
    "response.body",
    "response.header",
]


class OperationRef(BaseModel):
    """An OpenAPI operation: HTTP method plus path template, e.g. `POST /v1/charges`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    method: str = Field(pattern=r"^[A-Z]+$")
    path: str = Field(pattern=r"^/")

    @field_validator("method", mode="before")
    @classmethod
    def _upper(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    def __str__(self) -> str:
        return f"{self.method} {self.path}"

    # Pydantic generates this for frozen models; declared so type checkers see it.
    def __hash__(self) -> int:
        return hash((self.method, self.path))


class RenameFieldSpec(BaseModel):
    """`rename_field` (manifest spec §6): the payload key at `from_pointer` becomes `to_pointer`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    transform: Literal["rename_field"] = "rename_field"
    from_pointer: str
    to_pointer: str


# A discriminated union on `transform` once a second transform is supported.
TransformSpec = RenameFieldSpec


class ChangeEvent(BaseModel):
    """A manifest change, flattened for the rest of the pipeline."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    change_id: str
    provider: str
    release: str
    from_version: str
    to_version: str
    kind: str
    category: Category
    severity: Severity
    operation: OperationRef
    location: Location
    pointer: str
    sdk_symbols: list[str] = Field(default_factory=list[str])  # Python SDK callables
    fixability: Fixability
    provenance: Provenance
    summary: str
    deprecated_at: date | None = None
    sunset_at: date | None = None
    evidence: list[str] = Field(default_factory=list[str])
    transforms: list[TransformSpec] = Field(default_factory=list[TransformSpec])
    guidance: str | None = None
