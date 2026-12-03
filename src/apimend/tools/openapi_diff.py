"""oasdiff, pinned: diff two OpenAPI specs and map each check to manifest fields.

`changelog` is run rather than `breaking` because it is a superset (levels 1 info,
2 warn, 3 error); callers keep level >= 2 for breaking changes. oasdiff's JSON has no
structured argument field, so a target pointer is parsed from the backticked name in
the entry's `text` and kept only when every segment is a plain name (design §6).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from apimend.errors import SandboxError, ToolError
from apimend.log import get_logger
from apimend.models import Category, Location, OperationRef, Severity
from apimend.tools.sandbox import CommandResult, run_command

_log = get_logger("apimend.tools.openapi_diff")

OASDIFF_VERSION = "1.41.0"
DIFF_TIMEOUT = 300.0
MAX_DIFF_OUTPUT = 512 * 2**20  # Stripe's full changelog is tens of MB of JSON
_INSTALL = (
    f"oasdiff not found: install oasdiff {OASDIFF_VERSION} "
    "(https://github.com/oasdiff/oasdiff#installation)"
)


class OasdiffChange(BaseModel):
    """One entry of `oasdiff changelog --format json` (fields verified at 1.41.0)."""

    model_config = ConfigDict(frozen=True, extra="ignore", populate_by_name=True)

    id: str
    text: str
    level: int
    operation: str | None = None
    operation_id: str | None = Field(default=None, alias="operationId")
    path: str | None = None
    section: str | None = None
    fingerprint: str | None = None
    comment: str | None = None


class MappedChange(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str
    category: Category
    severity: Severity
    operation: OperationRef
    operation_id: str | None
    location: Location
    pointer: str
    text: str


SkipReason = Literal[
    "no operation",
    "webhook",
    "cookie parameter",
    "security",
    "response-side widening",
    "unknown location",
]


class Skipped(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str
    reason: SkipReason


async def _oasdiff(argv: list[str], *, cwd: Path, timeout: float = DIFF_TIMEOUT) -> CommandResult:
    try:
        result = await run_command(
            ["oasdiff", *argv], cwd=cwd, timeout=timeout, max_output_bytes=MAX_DIFF_OUTPUT
        )
    except SandboxError as exc:
        if "not found" in str(exc):
            raise ToolError(_INSTALL) from exc
        raise ToolError(f"oasdiff failed: {exc}") from exc
    if result.returncode != 0:
        raise ToolError(f"oasdiff {argv[0]} failed: {result.stderr.strip()[-500:]}")
    return result


def _json(result: CommandResult) -> object:
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ToolError(f"oasdiff printed invalid JSON: {exc}") from exc


async def oasdiff_version() -> str:
    """The installed oasdiff's version (`oasdiff --version` prints `oasdiff version X`)."""
    result = await _oasdiff(["--version"], cwd=Path.cwd(), timeout=30.0)
    return result.stdout.strip().rsplit(" ", 1)[-1]


async def diff_specs(base: Path, revision: Path) -> list[OasdiffChange]:
    """Every changelog entry between two local spec files, external `$ref`s refused."""
    result = await _oasdiff(
        [
            "changelog",
            "--format",
            "json",
            "--allow-external-refs=false",
            str(base),
            str(revision),
        ],
        cwd=base.parent,
    )
    data = _json(result)
    if not isinstance(data, list):
        raise ToolError("oasdiff printed JSON that is not a list of changes")
    try:
        changes = [OasdiffChange.model_validate(entry) for entry in data]  # pyright: ignore[reportUnknownVariableType]
    except ValidationError as exc:
        raise ToolError(f"unexpected oasdiff JSON: {exc.errors()[0]['msg']}") from exc
    _log.info("oasdiff.diff", entries=len(changes))
    return changes


async def list_checks() -> list[dict[str, str]]:
    """The installed oasdiff's changelog checks: `id`, `level`, `description`."""
    data = _json(await _oasdiff(["checks", "changelog", "-f", "json"], cwd=Path.cwd()))
    if not isinstance(data, list):
        raise ToolError("oasdiff printed JSON that is not a list of checks")
    out: list[dict[str, str]] = []
    for raw in data:  # pyright: ignore[reportUnknownVariableType]
        if isinstance(raw, dict):
            out.append({k: str(raw.get(k, "")) for k in ("id", "level", "description")})  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
    return out


_NAME_AFTER = re.compile(r"(?:request |response )?property `([^`]+)`")
_NAME_BEFORE = re.compile(r"`([^`]+)` (?:request |response )?property")
_RESPONSE_HEADER = re.compile(r"response header `([^`]+)`")
_PARAMETER = re.compile(r"`([a-z]+)` request parameter `([^`]+)`")
_SEGMENT = re.compile(r"^[A-Za-z0-9_.-]+$")
_SEVERITY: dict[int, Severity] = {3: "error", 2: "warn", 1: "info"}


def _as_pointer(name: str) -> str:
    segments = name.split("/")
    return "/" + name if all(_SEGMENT.match(s) for s in segments) else ""


def _property_pointer(text: str) -> str:
    # oasdiff writes both "the `a/b` request property `type` changed" (the name before
    # is the property, the word after an attribute) and "removed the request property
    # `a/b`" (no name before). Prefer the name before.
    match = _NAME_BEFORE.search(text) or _NAME_AFTER.search(text)
    return _as_pointer(match.group(1)) if match else ""


def _category(check: str, level: int) -> Category:
    if "deprecated" in check or "sunset" in check:
        return "deprecation"
    return "breaking" if level >= 2 else "feature"


def map_change(change: OasdiffChange) -> MappedChange | Skipped:
    """Manifest fields for one oasdiff entry, or why it can't be drafted (design §6)."""
    check = change.id
    if not change.operation or not change.path:
        return Skipped(kind=check, reason="no operation")
    if change.path.startswith("webhook:"):
        return Skipped(kind=check, reason="webhook")
    if "security" in check:
        return Skipped(kind=check, reason="security")

    location: Location
    pointer = ""
    if "request-parameter" in check:
        match = _PARAMETER.search(change.text)
        where = match.group(1) if match else None
        if where == "cookie":
            return Skipped(kind=check, reason="cookie parameter")
        if where not in {"query", "path", "header"} or match is None:
            return Skipped(kind=check, reason="unknown location")
        location = (
            "request.query"
            if where == "query"
            else ("request.path" if where == "path" else "request.header")
        )
        pointer = _as_pointer(match.group(2))
        if location == "request.header":
            pointer = pointer.lower()
    elif "request-header" in check:
        location = "request.header"  # a header parameter's property: no plain pointer
    elif "response-header" in check:  # also required-/optional-response-header-removed
        if "removed" not in check and "became-optional" not in check:
            return Skipped(kind=check, reason="response-side widening")
        location = "response.header"
        match = _RESPONSE_HEADER.search(change.text)
        pointer = _as_pointer(match.group(1)).lower() if match else ""
    elif (
        "request-property" in check
        or "request-body" in check
        or (check.startswith("request-") and "property" in check)
    ):
        # *request-property-*, request-required-property-*, request-optional-property-*
        location = "request.body"
        pointer = _property_pointer(change.text)
    elif check.startswith("response-"):
        if "removed" not in check and "became-optional" not in check:
            return Skipped(kind=check, reason="response-side widening")
        location = "response.body"
        pointer = _property_pointer(change.text)
    else:
        location = "request.path"  # path- and operation-level checks (AcmePay precedent)

    return MappedChange(
        kind=check,
        category=_category(check, change.level),
        severity=_SEVERITY.get(change.level, "error" if change.level > 3 else "info"),
        operation=OperationRef(method=change.operation, path=change.path),
        operation_id=change.operation_id,
        location=location,
        pointer=pointer,
        text=change.text,
    )
