"""`ChangeEvent`: one API change the Watcher decided is real and relevant."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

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


class WebhookRef(BaseModel):
    """A provider webhook event, e.g. `charge.succeeded` (OpenAPI `webhooks.<event>.post`)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    event: str = Field(min_length=1, pattern=r"^\S+$")

    def __str__(self) -> str:
        return f"webhook {self.event}"

    def __hash__(self) -> int:
        return hash(("webhook", self.event))


class AnyOperation(BaseModel):
    """Every operation of the provider: a manifest target of `operation: "*"` (auth kinds only)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    any: Literal["*"] = "*"

    def __str__(self) -> str:
        return "*"

    def __hash__(self) -> int:
        return hash("*")


# A dotted Python path, `package.Class.method`: at least two segments. The one place the
# pattern lives: the registry schema, the Watcher and the rename_symbol codemod use it.
SYMBOL_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+$"
SYMBOL_MAX = 200


class SdkRef(BaseModel):
    """An official SDK's Python symbols: a manifest target of `type: sdk`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    symbols: tuple[str, ...] = Field(min_length=1)

    def __str__(self) -> str:
        return ", ".join(self.symbols)

    def __hash__(self) -> int:
        return hash(("sdk", self.symbols))


TargetRef = OperationRef | WebhookRef | AnyOperation | SdkRef
# An auth scheme is an RFC 7235 token; a header name is `[A-Za-z0-9-]+`. The one place the
# patterns live: the registry schema, the Watcher and the auth codemod all use them.
AUTH_SCHEME_PATTERN = r"^[A-Za-z][A-Za-z0-9._~+-]*$"
AUTH_SCHEME_MAX = 40
HEADER_NAME_PATTERN = r"^[A-Za-z0-9-]+$"
HEADER_NAME_MAX = 100
WebhookLocation = Literal["payload", "header"]
SdkLocation = Literal["sdk"]
TargetLocation = Location | WebhookLocation | SdkLocation


class RenameFieldSpec(BaseModel):
    """`rename_field` (manifest spec §6): the payload key at `from_pointer` becomes `to_pointer`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    transform: Literal["rename_field"] = "rename_field"
    from_pointer: str
    to_pointer: str


class AddRequiredFieldSpec(BaseModel):
    """`add_required_field`: requests must now send `pointer`; `value_hint` says what."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    transform: Literal["add_required_field"] = "add_required_field"
    pointer: str
    type: str
    value_hint: str


class ReplaceOperationSpec(BaseModel):
    """`replace_operation`: calls to `from_operation` must go to `to_operation`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    transform: Literal["replace_operation"] = "replace_operation"
    from_operation: OperationRef
    to_operation: OperationRef
    param_mapping: dict[str, str] = Field(default_factory=dict[str, str])


class BumpVersionSpec(BaseModel):
    """`bump_version`: the API version sent in `header` (or the `path` prefix) changes.
    `also_from`: older versions a release-wide bump moves too (the release's `also_from`).
    It is left out of dumps, so what a model reads about a bump doesn't depend on it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    transform: Literal["bump_version"] = "bump_version"
    header: str | None = None
    path: str | None = None
    from_version: str
    to_version: str
    also_from: tuple[str, ...] = Field(default=(), exclude=True)

    @property
    def from_versions(self) -> frozenset[str]:
        """Every version the bump moves."""
        return frozenset({self.from_version, *self.also_from})


class PayloadShapeChangeSpec(BaseModel):
    """`payload_shape_change`: inside the webhook payload at `pointer`, the key at
    `from_pointer` becomes `to_pointer`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    transform: Literal["payload_shape_change"]
    pointer: str
    from_pointer: str
    to_pointer: str

    @property
    def old_path(self) -> str:
        return self.pointer + self.from_pointer

    @property
    def new_path(self) -> str:
        return self.pointer + self.to_pointer


ScalarValue = bool | int | float | str | None
SchemaTypeName = Literal["string", "integer", "number", "boolean", "array", "object"]
RequestLocationName = Literal["request.body", "request.query", "request.header", "request.path"]


class ChangeDefaultSpec(BaseModel):
    """`change_default`: the server default at JSON-pointer `pointer` moves; callers that
    relied on the old default keep it by sending `from_value` explicitly."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    transform: Literal["change_default"] = "change_default"
    pointer: str
    from_value: ScalarValue
    to_value: ScalarValue
    preserve: Literal["explicit_old_value"] = "explicit_old_value"


class ChangeEnumSpec(BaseModel):
    """`change_enum`: values of the enum at `pointer` are renamed per `mapping`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    transform: Literal["change_enum"] = "change_enum"
    pointer: str
    mapping: dict[str, str]


class RemoveFieldSpec(BaseModel):
    """`remove_field`: `pointer` is no longer accepted; `replacement_note` says what to use."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    transform: Literal["remove_field"] = "remove_field"
    pointer: str
    replacement_note: str | None = None


class MoveFieldSpec(BaseModel):
    """`move_field`: a parameter moves between request locations (and/or pointers)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    transform: Literal["move_field"] = "move_field"
    from_location: RequestLocationName
    from_pointer: str
    to_location: RequestLocationName
    to_pointer: str


class ChangeTypeSpec(BaseModel):
    """`change_type`: the field at `pointer` changes JSON type; `convert` hints how."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    transform: Literal["change_type"] = "change_type"
    pointer: str
    from_type: SchemaTypeName
    to_type: SchemaTypeName
    convert: str | None = None


class AddOptionalHeaderSpec(BaseModel):
    """`add_optional_header`: requests may now send header `name`; `value_hint` says what."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    transform: Literal["add_optional_header"] = "add_optional_header"
    name: str
    value_hint: str


class ChangeAuthHeaderSpec(BaseModel):
    """`change_auth_header`: the credential in `header` is sent with scheme `to_scheme`
    instead of `from_scheme`, and/or in header `to_header`. The credential is never touched."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    transform: Literal["change_auth_header"] = "change_auth_header"
    header: str
    from_scheme: str
    to_scheme: str
    to_header: str | None = None


class RenameSymbolSpec(BaseModel):
    """`rename_symbol`: the SDK symbol `from_symbol` is now `to_symbol` (dotted paths)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    transform: Literal["rename_symbol"] = "rename_symbol"
    from_symbol: str
    to_symbol: str


class ErrorContractChangeSpec(BaseModel):
    """`error_contract_change`: error responses with `status` gain/lose error codes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    transform: Literal["error_contract_change"] = "error_contract_change"
    status: int
    added_codes: list[str] = Field(default_factory=list[str])
    removed_codes: list[str] = Field(default_factory=list[str])
    related: list[str] = Field(default_factory=list[str])


class ManualSpec(BaseModel):
    """`manual`: no transform expresses the change; `guidance` says what to do."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    transform: Literal["manual"] = "manual"
    guidance: str


TransformSpec = Annotated[
    RenameFieldSpec
    | AddRequiredFieldSpec
    | ReplaceOperationSpec
    | BumpVersionSpec
    | PayloadShapeChangeSpec
    | ChangeDefaultSpec
    | ChangeEnumSpec
    | RemoveFieldSpec
    | MoveFieldSpec
    | ChangeTypeSpec
    | AddOptionalHeaderSpec
    | ChangeAuthHeaderSpec
    | RenameSymbolSpec
    | ErrorContractChangeSpec
    | ManualSpec,
    Field(discriminator="transform"),
]
# Transforms a codemod can apply without a model (manifest spec §6).
DETERMINISTIC_TRANSFORMS: frozenset[str] = frozenset(
    {
        "rename_field",
        "replace_operation",
        "bump_version",
        "change_default",
        "change_enum",
        "remove_field",
        "move_field",
        "change_auth_header",
        "rename_symbol",
    }
)
# Transforms a codemod can apply to a webhook handler without a model.
WEBHOOK_CODEMODS: frozenset[str] = frozenset({"payload_shape_change"})


class DefaultVersion(BaseModel):
    """The version a provider uses for a request that sends no `header`, on its `hosts`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_name: str
    header: str
    version: str
    hosts: tuple[str, ...]

    # Pydantic generates this for frozen models; declared so type checkers see it.
    def __hash__(self) -> int:
        return hash((self.provider_name, self.header, self.version, self.hosts))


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
    operation: TargetRef
    location: TargetLocation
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
    content_digest: str = ""
    default_version: DefaultVersion | None = None  # the provider's, when it documents one
