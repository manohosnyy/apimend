"""Which calls a change to one request-body field can reach, from the fields each call
sends (`HttpCall.body_keys` and `optional_keys`, `SdkCall` likewise; `tools/body_keys.py`).

The Analyst uses it to drop calls that certainly escape a change; the Verifier uses it to
check a rewritten SDK call from its source when no test request came from it."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from apimend.errors import ToolError
from apimend.models import ChangeEvent
from apimend.tools.code_search import HttpCall, SdkCall, find_sdk_calls_in_source
from apimend.tools.transforms import safe_path

# Kinds where a change to one request-body field reaches only the calls that send it: the
# field is gone, retyped, narrowed or deprecated. Others (a new required field) reach the calls that
# don't send it, so they keep every call of the operation.
SENT_FIELD_KINDS = frozenset(
    {
        "request-property-removed",
        "request-property-removed-before-sunset",
        "request-property-removed-with-deprecation",
        "request-property-type-changed",
        "request-property-list-of-types-narrowed",
        "request-property-became-enum",
        "request-property-enum-value-removed",
        "request-property-x-extensible-enum-value-removed",
        "request-property-any-of-removed",
        "request-property-one-of-removed",
        "request-property-deprecated",
        "request-property-deprecated-with-sunset",
        "request-property-deprecated-sunset-invalid",
        "request-property-deprecated-sunset-missing",
    }
)


# Kinds where a request-body field becomes required. Nested (`/a/b`), it matters only to
# calls that send the parent `a`; top-level (`/a`), only to calls that don't send `a`.
REQUIRED_FIELD_KINDS = frozenset(
    {"new-required-request-property", "request-property-became-required"}
)


def may_be_affected(event: ChangeEvent, call: HttpCall | SdkCall) -> bool:
    """False only when a call certainly escapes a change to one request-body field, by
    the top-level fields it certainly sends (`body_keys`) and may also send
    (`optional_keys`): it can't send a removed, retyped, narrowed or deprecated field, or
    the parent of a nested field that became required; or it always sends a top-level
    field that became required."""
    keys = call.body_keys
    if keys is None or event.location != "request.body" or not event.pointer.startswith("/"):
        return True
    if event.kind in SENT_FIELD_KINDS:
        return shows_field(event, call)
    if event.kind in REQUIRED_FIELD_KINDS:
        nested = "/" in event.pointer[1:]
        return shows_field(event, call) if nested else _top_level(event) not in keys
    return True


def shows_field(event: ChangeEvent, call: HttpCall | SdkCall) -> bool:
    """True when `call`'s source names the request-body field `event` changes, or the parent
    of a nested one, among those it sends or may send."""
    if event.location != "request.body" or not event.pointer.startswith("/"):
        return False
    return _top_level(event) in (*(call.body_keys or ()), *call.optional_keys)


def _top_level(event: ChangeEvent) -> str:
    """The first name in the pointer: `a` for `/a/b`."""
    return event.pointer[1:].split("/", 1)[0].replace("~1", "/").replace("~0", "~")


def sdk_call_at(
    repo_dir: Path, file: str, *, line: int, column: int, symbols: Sequence[str]
) -> SdkCall | None:
    """The call to one of `symbols` at `line:column` of `file`, or else the only such call
    starting on `line`; None when there is none, or the file can't be read."""
    try:
        source = safe_path(repo_dir, file).read_text(encoding="utf-8")
    except (ToolError, OSError, UnicodeDecodeError):
        return None
    calls = [c for c in find_sdk_calls_in_source(source, file, symbols) if c.line == line]
    exact = [c for c in calls if c.column == column]
    if exact:
        return exact[0]
    return calls[0] if len(calls) == 1 else None


def unchecked_reason(event: ChangeEvent, call: SdkCall | None) -> str | None:
    """None when `call`'s source shows it escapes `event` (a removed top-level field it can't
    send, a required top-level field it always sends); otherwise why it can't be checked."""
    if call is None or call.body_keys is None:
        return "its arguments can't be read from the source"
    if not may_be_affected(event, call):
        return None
    top_level = event.pointer.startswith("/") and "/" not in event.pointer[1:]
    if event.location == "request.body" and top_level:
        if event.kind in SENT_FIELD_KINDS:
            return f"its call still may send {event.pointer}"
        if event.kind in REQUIRED_FIELD_KINDS:
            return f"its call may not send {event.pointer}"
    return "this change can't be checked from the source"
