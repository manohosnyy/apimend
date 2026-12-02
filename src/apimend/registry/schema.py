"""Migration-manifest schema (docs/manifest-spec.md), the source of truth for the format.

S1 subset: `operation` targets and the `rename_field` transform. Later slices widen
`Target` and `Transform` into discriminated unions (webhooks in S7, more transforms
from S2). Unknown keys are rejected, so a manifest using a feature this version
doesn't support fails loudly instead of being half-understood.

`python -m apimend.registry.schema` prints the JSON Schema.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from apimend.models import Category, Fixability, Location, OperationRef, Provenance, Severity

_JSON_POINTER = r"^(/[^/]+)+$"
_CHANGE_ID = r"^[a-z0-9][a-z0-9-]*/[A-Za-z0-9._-]+/[a-z0-9][a-z0-9-]*$"
_OPERATION = r"^(GET|PUT|POST|DELETE|OPTIONS|HEAD|PATCH|TRACE) /\S*$"


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Versioning(_Strict):
    scheme: Literal["path", "header", "query", "none"]
    header: str | None = None

    @model_validator(mode="after")
    def _header_scheme_names_its_header(self) -> Self:
        if self.scheme == "header" and not self.header:
            raise ValueError("versioning scheme `header` requires a `header` name")
        return self


class Provider(_Strict):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    name: str = Field(min_length=1)
    spec: str = Field(min_length=1)
    versioning: Versioning


class Release(_Strict):
    id: str = Field(min_length=1)
    from_version: str = Field(min_length=1)
    to_version: str = Field(min_length=1)
    published: date
    provenance: Provenance
    reviewed_by: list[str] = Field(default_factory=list[str])
    sources: list[str] = Field(default_factory=list[str])

    @field_validator("from_version", "to_version", mode="before")
    @classmethod
    def _unquoted_yaml_dates_are_versions(cls, value: object) -> object:
        # YAML reads an unquoted 2026-05-01 as a date; date-versioned APIs mean the string.
        return value.isoformat() if isinstance(value, date) else value


class OperationTarget(_Strict):
    """The consumer *sends* a request to this operation (manifest spec §4.1)."""

    type: Literal["operation"]
    operation: str = Field(pattern=_OPERATION)
    operation_id: str | None = None
    location: Location
    pointer: str
    sdk_symbols: dict[str, list[str]] = Field(default_factory=dict[str, list[str]])

    @property
    def ref(self) -> OperationRef:
        method, path = self.operation.split(" ", 1)
        return OperationRef(method=method, path=path)


Target = OperationTarget


class Lifecycle(_Strict):
    deprecated_at: date | None = None
    sunset_at: date | None = None

    @model_validator(mode="after")
    def _sunset_not_before_deprecation(self) -> Self:
        if self.deprecated_at and self.sunset_at and self.sunset_at < self.deprecated_at:
            raise ValueError(
                f"sunset_at ({self.sunset_at}) is earlier than deprecated_at ({self.deprecated_at})"
            )
        return self


class RenameField(_Strict):
    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    from_: str = Field(alias="from", pattern=_JSON_POINTER)
    to: str = Field(pattern=_JSON_POINTER)


class RenameFieldTransform(_Strict):
    rename_field: RenameField


Transform = RenameFieldTransform


class Migration(_Strict):
    transforms: list[Transform] = Field(min_length=1)
    guidance: str | None = None
    confidence_hint: Literal["low", "medium", "high"] | None = None


class Verification(_Strict):
    contract: bool = True
    fixture_from_spec: bool = False


class Change(_Strict):
    id: str = Field(pattern=_CHANGE_ID)
    kind: str = Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")
    category: Category
    severity: Severity
    target: Target
    lifecycle: Lifecycle | None = None
    fixability: Fixability
    summary: str = Field(min_length=1)
    migration: Migration
    verification: Verification = Field(default_factory=Verification)
    evidence: list[str] = Field(default_factory=list[str])


class Manifest(_Strict):
    manifest: str = Field(pattern=r"^0\.3\.\d+$")
    provider: Provider
    release: Release
    changes: list[Change] = Field(min_length=1)

    @model_validator(mode="after")
    def _change_ids_are_unique_and_scoped(self) -> Self:
        seen: set[str] = set()
        for change in self.changes:
            provider, release, _slug = change.id.split("/")
            if provider != self.provider.id or release != self.release.to_version:
                raise ValueError(
                    f"change id {change.id!r} must start with "
                    f"'{self.provider.id}/{self.release.to_version}/'"
                )
            if change.id in seen:
                raise ValueError(f"duplicate change id {change.id!r}")
            seen.add(change.id)
        return self


def manifest_json_schema() -> dict[str, Any]:
    """JSON Schema for manifests, for non-Python tooling and editor autocomplete."""
    return Manifest.model_json_schema(by_alias=True)


if __name__ == "__main__":
    print(json.dumps(manifest_json_schema(), indent=2))
