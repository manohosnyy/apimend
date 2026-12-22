"""Migration-manifest schema (docs/manifest-spec.md), the source of truth for the format.

Supported so far: `operation` and `webhook` targets; the transforms `rename_field`,
`add_required_field`, `replace_operation`, `bump_version`, `payload_shape_change`,
`change_default`, `change_enum`, `remove_field`, `move_field`, `change_type`,
`add_optional_header`, `change_auth_header`, `error_contract_change` and `manual`;
spec pins (`release.from_spec` / `to_spec`) and `adoption` on feature changes.
Later slices widen `Transform`. Unknown keys are rejected, so a
manifest using a feature this version doesn't support fails loudly instead of being
half-understood.

`apimend registry schema` prints the JSON Schema.
"""

from __future__ import annotations

import keyword
from collections import Counter
from datetime import date
from typing import Annotated, Literal, Self, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    TypeAdapter,
    field_validator,
    model_validator,
)

from apimend.models import (
    AUTH_SCHEME_MAX,
    AUTH_SCHEME_PATTERN,
    HEADER_NAME_MAX,
    HEADER_NAME_PATTERN,
    SYMBOL_MAX,
    SYMBOL_PATTERN,
    AnyOperation,
    Category,
    Fixability,
    Location,
    OperationRef,
    Provenance,
    SdkRef,
    Severity,
    WebhookLocation,
    WebhookRef,
)
from apimend.tools.pinned_versions import VERSION_PATTERN, version_date

_JSON_POINTER = r"^(/[^/]+)+$"
_FIELD_POINTER = r"^/?[^/\s]+(/[^/\s]+)*$"
_CHANGE_ID = r"^[a-z0-9][a-z0-9-]*/[A-Za-z0-9._-]+/[a-z0-9][a-z0-9-]*$"
_OPERATION = r"^(GET|PUT|POST|DELETE|OPTIONS|HEAD|PATCH|TRACE) /\S*$"
_HOST = r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$"
_OPERATION_OR_ANY = r"^((GET|PUT|POST|DELETE|OPTIONS|HEAD|PATCH|TRACE) /\S*|\*)$"


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Versioning(_Strict):
    scheme: Literal["path", "header", "query", "none"]
    header: str | None = None
    # The version the provider documents for a request that sends no `header`, and the hosts
    # it serves that API on. Only for a default that is the same for every account.
    default_version: str | None = Field(default=None, pattern=VERSION_PATTERN.pattern)
    hosts: list[Annotated[str, Field(pattern=_HOST, max_length=253)]] = Field(
        default_factory=list[str]
    )

    @field_validator("default_version", mode="before")
    @classmethod
    def _an_unquoted_yaml_date_is_a_version(cls, value: object) -> object:
        return value.isoformat() if isinstance(value, date) else value

    @model_validator(mode="after")
    def _header_scheme_names_its_header(self) -> Self:
        if self.scheme == "header" and not self.header:
            raise ValueError("versioning scheme `header` requires a `header` name")
        if (self.default_version is None) != (not self.hosts):
            raise ValueError("default_version and hosts go together")
        if self.default_version is not None and self.scheme != "header":
            raise ValueError("default_version needs the versioning scheme `header`")
        return self


class Provider(_Strict):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    name: str = Field(min_length=1)
    spec: str = Field(min_length=1)
    versioning: Versioning


class SpecPin(_Strict):
    """An immutable spec location and the sha256 of its bytes (manifest spec §2)."""

    url: str = Field(pattern=r"^https://\S+$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class Release(_Strict):
    id: str = Field(min_length=1)
    from_version: str = Field(min_length=1)
    # Older versions with no breaking change between them and `from_version`: a repo on one
    # of them can take this release too. Listed, not derived from the version's name.
    also_from: list[Annotated[str, Field(min_length=1)]] = Field(default_factory=list[str])
    to_version: str = Field(min_length=1)
    published: date
    provenance: Provenance
    reviewed_by: list[str] = Field(default_factory=list[str])
    sources: list[str] = Field(default_factory=list[str])
    from_spec: SpecPin | None = None
    to_spec: SpecPin | None = None

    @field_validator("from_version", "to_version", mode="before")
    @classmethod
    def _unquoted_yaml_dates_are_versions(cls, value: object) -> object:
        # YAML reads an unquoted 2026-05-01 as a date; date-versioned APIs mean the string.
        return value.isoformat() if isinstance(value, date) else value

    @field_validator("also_from", mode="before")
    @classmethod
    def _unquoted_yaml_dates_in_a_list_are_versions(cls, value: object) -> object:
        if not isinstance(value, list):
            return value
        entries = cast("list[object]", value)
        return [v.isoformat() if isinstance(v, date) else v for v in entries]

    @model_validator(mode="after")
    def _also_from_lists_older_versions(self) -> Self:
        """Checked on load, not only by registry CI: a repo on a version that isn't older
        would be moved backwards. (Whether an entry skips another release is for registry
        CI, which knows the others.)"""
        if not self.also_from:
            return self
        start = version_date(self.from_version)
        if start is None:
            raise ValueError("also_from needs a from_version that starts with a YYYY-MM-DD date")
        for entry, count in Counter(self.also_from).items():
            older = version_date(entry)
            if entry == self.from_version:
                raise ValueError(f"also_from repeats from_version {entry}")
            if count > 1:
                raise ValueError(f"also_from lists {entry} more than once")
            if older is None:
                raise ValueError(f"also_from {entry} doesn't start with a YYYY-MM-DD date")
            if older >= start:
                raise ValueError(
                    f"also_from {entry} is not older than from_version {self.from_version}"
                )
        return self


def _operation_ref(operation: str) -> OperationRef:
    method, path = operation.split(" ", 1)
    return OperationRef(method=method, path=path)


class OperationTarget(_Strict):
    """The consumer *sends* a request to this operation (manifest spec §4.1)."""

    type: Literal["operation"]
    operation: str = Field(pattern=_OPERATION_OR_ANY)
    operation_id: str | None = None
    location: Location
    pointer: str
    sdk_symbols: dict[str, list[str]] = Field(default_factory=dict[str, list[str]])

    @property
    def ref(self) -> OperationRef | AnyOperation:
        return AnyOperation() if self.operation == "*" else _operation_ref(self.operation)


class WebhookTarget(_Strict):
    """The consumer *receives* this webhook event (manifest spec §4.2)."""

    type: Literal["webhook"]
    event: str = Field(pattern=r"^\S+$")
    location: WebhookLocation
    pointer: str
    sdk_symbols: dict[str, list[str]] = Field(default_factory=dict[str, list[str]])

    @property
    def ref(self) -> WebhookRef:
        return WebhookRef(event=self.event)


_SYMBOL_PATH = Annotated[str, Field(pattern=SYMBOL_PATTERN, max_length=SYMBOL_MAX)]


def _keyword_segment(path: str) -> str | None:
    """The first segment of the dotted `path` that is a Python keyword or `__debug__`."""
    return next((p for p in path.split(".") if keyword.iskeyword(p) or p == "__debug__"), None)


class SdkTarget(_Strict):
    """The consumer calls these symbols of an official SDK (manifest spec §4.3)."""

    type: Literal["sdk"]
    sdk_symbols: dict[str, list[str]]

    @model_validator(mode="after")
    def _python_symbols(self) -> Self:
        symbols = self.sdk_symbols.get("python")
        if not symbols:
            raise ValueError("an sdk target needs a non-empty sdk_symbols.python list")
        adapter = TypeAdapter(_SYMBOL_PATH)
        for symbol in symbols:
            adapter.validate_python(symbol)
            if (bad := _keyword_segment(symbol)) is not None:
                raise ValueError(f"sdk symbol {symbol!r}: {bad!r} is a Python keyword")
        return self

    @property
    def location(self) -> Literal["sdk"]:
        return "sdk"

    @property
    def pointer(self) -> str:
        return ""

    @property
    def ref(self) -> SdkRef:
        return SdkRef(symbols=tuple(self.sdk_symbols["python"]))


Target = Annotated[OperationTarget | WebhookTarget | SdkTarget, Field(discriminator="type")]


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


class AddRequiredField(_Strict):
    pointer: str = Field(pattern=_JSON_POINTER)
    type: str = Field(min_length=1)
    value_hint: str = Field(min_length=1)


class AddRequiredFieldTransform(_Strict):
    add_required_field: AddRequiredField


class ReplaceOperation(_Strict):
    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    from_: str = Field(alias="from", pattern=_OPERATION)
    to: str = Field(pattern=_OPERATION)
    param_mapping: dict[str, str] = Field(default_factory=dict[str, str])

    @property
    def from_ref(self) -> OperationRef:
        return _operation_ref(self.from_)

    @property
    def to_ref(self) -> OperationRef:
        return _operation_ref(self.to)


class ReplaceOperationTransform(_Strict):
    replace_operation: ReplaceOperation


class BumpVersion(_Strict):
    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    header: str | None = Field(default=None, min_length=1)
    path: str | None = Field(default=None, min_length=1)
    from_: str = Field(alias="from", min_length=1)
    to: str = Field(min_length=1)

    @field_validator("from_", "to", mode="before")
    @classmethod
    def _unquoted_yaml_dates_are_versions(cls, value: object) -> object:
        return value.isoformat() if isinstance(value, date) else value

    @model_validator(mode="after")
    def _one_location(self) -> Self:
        if (self.header is None) == (self.path is None):
            raise ValueError("bump_version needs exactly one of `header` or `path`")
        return self


class BumpVersionTransform(_Strict):
    bump_version: BumpVersion


class PayloadShapeChange(_Strict):
    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    pointer: str = Field(pattern=_JSON_POINTER)
    from_: str = Field(alias="from", pattern=_JSON_POINTER)
    to: str = Field(pattern=_JSON_POINTER)


class PayloadShapeChangeTransform(_Strict):
    payload_shape_change: PayloadShapeChange


FieldPointer = Annotated[str, Field(pattern=_FIELD_POINTER)]
JsonScalar = StrictBool | StrictInt | StrictFloat | StrictStr | None
SchemaType = Literal["string", "integer", "number", "boolean", "array", "object"]
RequestLocation = Literal["request.body", "request.query", "request.header", "request.path"]


class ChangeDefault(_Strict):
    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    pointer: FieldPointer
    from_: JsonScalar = Field(alias="from")
    to: JsonScalar
    preserve: Literal["explicit_old_value"] = "explicit_old_value"


class ChangeDefaultTransform(_Strict):
    change_default: ChangeDefault


class ChangeEnum(_Strict):
    pointer: FieldPointer
    mapping: dict[str, str] = Field(min_length=1)

    @model_validator(mode="after")
    def _no_identity_entries(self) -> Self:
        same = sorted(k for k, v in self.mapping.items() if k == v)
        if same:
            raise ValueError(f"change_enum maps {same} to themselves")
        return self


class ChangeEnumTransform(_Strict):
    change_enum: ChangeEnum


class RemoveField(_Strict):
    pointer: FieldPointer
    replacement_note: str | None = None


class RemoveFieldTransform(_Strict):
    remove_field: RemoveField


class FieldRef(_Strict):
    location: RequestLocation
    pointer: FieldPointer


class MoveField(_Strict):
    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    from_: FieldRef = Field(alias="from")
    to: FieldRef

    @model_validator(mode="after")
    def _moves_somewhere(self) -> Self:
        if self.from_ == self.to:
            raise ValueError("move_field `from` and `to` are the same")
        return self


class MoveFieldTransform(_Strict):
    move_field: MoveField


class ChangeType(_Strict):
    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    pointer: FieldPointer
    from_: SchemaType = Field(alias="from")
    to: SchemaType
    convert: str | None = None

    @model_validator(mode="after")
    def _changes_the_type(self) -> Self:
        if self.from_ == self.to:
            raise ValueError("change_type `from` and `to` are the same")
        return self


class ChangeTypeTransform(_Strict):
    change_type: ChangeType


class AddOptionalHeader(_Strict):
    name: str = Field(pattern=HEADER_NAME_PATTERN, max_length=HEADER_NAME_MAX)
    value_hint: str = Field(min_length=1)


class AddOptionalHeaderTransform(_Strict):
    add_optional_header: AddOptionalHeader


_HeaderName = Annotated[str, Field(pattern=HEADER_NAME_PATTERN, max_length=HEADER_NAME_MAX)]
_AuthScheme = Annotated[str, Field(pattern=AUTH_SCHEME_PATTERN, max_length=AUTH_SCHEME_MAX)]


class ChangeAuthHeader(_Strict):
    """Only the scheme word or the header name changes; the credential is carried over."""

    header: _HeaderName
    from_scheme: _AuthScheme
    to_scheme: _AuthScheme
    to_header: _HeaderName | None = None

    @model_validator(mode="after")
    def _changes_something(self) -> Self:
        same_scheme = self.from_scheme.lower() == self.to_scheme.lower()
        if same_scheme and self.to_header is None:
            raise ValueError("change_auth_header changes nothing")
        return self


class ChangeAuthHeaderTransform(_Strict):
    change_auth_header: ChangeAuthHeader


class RenameSymbol(_Strict):
    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    from_: _SYMBOL_PATH = Field(alias="from")
    to: _SYMBOL_PATH

    @model_validator(mode="after")
    def _valid_paths(self) -> Self:
        for path in (self.from_, self.to):
            if (bad := _keyword_segment(path)) is not None:
                raise ValueError(f"rename_symbol path {path!r}: {bad!r} is a Python keyword")
        if self.from_ == self.to:
            raise ValueError("rename_symbol changes nothing")
        if self.from_.split(".")[0] != self.to.split(".")[0]:
            raise ValueError(
                "rename_symbol must stay in the same top-level package: "
                "a rename cannot point consumer code at another package"
            )
        return self


class RenameSymbolTransform(_Strict):
    rename_symbol: RenameSymbol


class ErrorContractChange(_Strict):
    status: int = Field(ge=100, le=599)
    added_codes: list[str] = Field(default_factory=list[str])
    removed_codes: list[str] = Field(default_factory=list[str])
    related: list[str] = Field(default_factory=list[str])

    @model_validator(mode="after")
    def _changes_some_code(self) -> Self:
        if not (self.added_codes or self.removed_codes):
            raise ValueError("error_contract_change needs added_codes or removed_codes")
        return self


class ErrorContractChangeTransform(_Strict):
    error_contract_change: ErrorContractChange


class Manual(_Strict):
    guidance: str = Field(min_length=1)


class ManualTransform(_Strict):
    manual: Manual


Transform = (
    RenameFieldTransform
    | AddRequiredFieldTransform
    | ReplaceOperationTransform
    | BumpVersionTransform
    | PayloadShapeChangeTransform
    | ChangeDefaultTransform
    | ChangeEnumTransform
    | RemoveFieldTransform
    | MoveFieldTransform
    | ChangeTypeTransform
    | AddOptionalHeaderTransform
    | ChangeAuthHeaderTransform
    | RenameSymbolTransform
    | ErrorContractChangeTransform
    | ManualTransform
)

_REQUEST_TRANSFORMS = (
    ChangeDefaultTransform
    | ChangeEnumTransform
    | RemoveFieldTransform
    | MoveFieldTransform
    | ChangeTypeTransform
    | AddOptionalHeaderTransform
    | ChangeAuthHeaderTransform
)


class Migration(_Strict):
    transforms: list[Transform] = Field(min_length=1)
    guidance: str | None = None
    confidence_hint: Literal["low", "medium", "high"] | None = None


class Verification(_Strict):
    contract: bool = True
    fixture_from_spec: bool = False


class Adoption(_Strict):
    """When to suggest adopting a new feature (manifest spec §5); feature changes only."""

    suggest_when: str = Field(min_length=1)
    benefit: str = Field(min_length=1)
    replaces: str | None = Field(default=None, pattern=_CHANGE_ID)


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
    adoption: Adoption | None = None

    @model_validator(mode="after")
    def _adoption_only_on_features(self) -> Self:
        if self.adoption is not None and self.category != "feature":
            raise ValueError("adoption is allowed only on category: feature")
        return self

    @model_validator(mode="after")
    def _transforms_fit_the_target(self) -> Self:
        transforms = self.migration.transforms
        has_shape = any(isinstance(t, PayloadShapeChangeTransform) for t in transforms)
        target = self.target
        renames = [t.rename_symbol for t in transforms if isinstance(t, RenameSymbolTransform)]
        if renames and not isinstance(target, SdkTarget):
            raise ValueError("rename_symbol needs an sdk target")
        if isinstance(target, SdkTarget):
            if not all(isinstance(t, RenameSymbolTransform | ManualTransform) for t in transforms):
                raise ValueError("sdk targets take only rename_symbol and manual transforms")
            known = target.sdk_symbols["python"]
            for rename in renames:
                if rename.from_ not in known:
                    raise ValueError(
                        f"rename_symbol.from {rename.from_!r} must be one of the target's "
                        "sdk_symbols.python"
                    )
        if isinstance(target, WebhookTarget) and not all(
            isinstance(t, PayloadShapeChangeTransform | ManualTransform) for t in transforms
        ):
            raise ValueError("webhook targets take only payload_shape_change and manual transforms")
        body = target.location == (
            "payload" if isinstance(target, WebhookTarget) else "response.body"
        )
        if has_shape and not body:
            raise ValueError(
                "payload_shape_change applies only to webhook payloads and response bodies"
            )
        if isinstance(target, OperationTarget):
            if target.operation == "*" and target.location != "request.header":
                raise ValueError('operation "*" needs location request.header')
            for t in transforms:
                if not isinstance(t, ChangeAuthHeaderTransform):
                    continue
                if target.location != "request.header":
                    raise ValueError(
                        f"change_auth_header needs location request.header, not {target.location}"
                    )
                if t.change_auth_header.header.lower() != target.pointer.lower():
                    raise ValueError(
                        f"change_auth_header.header {t.change_auth_header.header!r} "
                        f"must match the target pointer {target.pointer!r}"
                    )
            response = target.location.startswith("response.")
            if response and any(isinstance(t, _REQUEST_TRANSFORMS) for t in transforms):
                raise ValueError(
                    f"request-side transforms need a request.* location, not {target.location}"
                )
            if not response and any(
                isinstance(t, ErrorContractChangeTransform) for t in transforms
            ):
                raise ValueError(
                    f"error_contract_change needs a response.* location, not {target.location}"
                )
        return self

    @model_validator(mode="after")
    def _report_only_is_manual(self) -> Self:
        manual = all(isinstance(t, ManualTransform) for t in self.migration.transforms)
        if self.fixability == "report_only" and not manual:
            raise ValueError("report_only changes may contain only `manual` transforms")
        return self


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
