"""Contract check: prove the requests a repo sends match the provider's *new* spec.

The repo's own tests usually mock the API, so they pass whatever the request looks
like. During verification apimend injects a recorder plugin (`_contract_recorder.py`,
stdlib only) into the repo's pytest run. It records each request at the client layer,
before the mocks intercept it. The recordings are validated here, in apimend's own
process, with `openapi-core`: the repo's environment needs nothing installed.
"""

from __future__ import annotations

import base64
import binascii
import json
import tempfile
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Any, NoReturn, cast
from urllib.parse import parse_qsl, urlsplit

from jsonschema_path import SchemaPath
from openapi_core import Config, OpenAPI
from openapi_core.datatypes import RequestParameters
from openapi_core.deserializing.media_types.util import json_loads
from openapi_spec_validator.validation.exceptions import OpenAPIValidationError
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from werkzeug.datastructures import Headers, ImmutableMultiDict

from apimend.errors import ToolError
from apimend.models import AnyOperation, CheckResult, ContractViolation, OperationRef
from apimend.tools.checks import TEST_TIMEOUT, run_tests
from apimend.tools.http_resolver import match_path, strip_server
from apimend.tools.nested_form import (
    FORM_TYPE,
    NESTED_FORM_TYPE,
    Node,
    nest,
    request_as_json,
    spec_for_json,
)
from apimend.tools.openapi_spec import SpecIndex

RECORDER_MODULE = "apimend_contract_recorder"
LOG_ENV = "APIMEND_CONTRACT_LOG"
ROOT_ENV = "APIMEND_CONTRACT_ROOT"


class RecordedRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    client: str
    method: str
    url: str
    headers: dict[str, str]
    body: bytes | None
    body_captured: bool
    # (path relative to the repo, line) of each calling frame inside the repo
    frames: list[tuple[str, int]] = Field(default_factory=list[tuple[str, int]])


class ContractResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    requests_checked: int
    requests_skipped: int
    violations: list[ContractViolation]
    operations_seen: frozenset[OperationRef]


def install_recorder(directory: Path) -> Path:
    """Write the recorder plugin into `directory` as an importable module."""
    directory.mkdir(parents=True, exist_ok=True)
    source = files("apimend.tools").joinpath("_contract_recorder.py").read_text(encoding="utf-8")
    (directory / f"{RECORDER_MODULE}.py").write_text(source, encoding="utf-8")
    return directory


def read_recordings(log: Path) -> tuple[list[RecordedRequest], int]:
    """Recorded requests, and how many lines were recording errors or unreadable."""
    if not log.exists():
        return [], 0
    recordings: list[RecordedRequest] = []
    errors = 0
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            entry = json.loads(line)
            if not isinstance(entry, dict) or "error" in entry:
                errors += 1
                continue
            data = cast(dict[str, Any], entry)
            encoded = data.pop("body_b64", None)
            body = base64.b64decode(encoded, validate=True) if encoded else None
            recordings.append(RecordedRequest.model_validate({**data, "body": body}))
        except (json.JSONDecodeError, binascii.Error, ValidationError, TypeError):
            errors += 1
    return recordings, errors


@dataclass
class _OpenAPIRequest:
    """Satisfies the runtime-checkable `openapi_core.protocols.Request`."""

    host_url: str
    path: str
    method: str
    body: bytes | None
    content_type: str
    parameters: RequestParameters  # openapi-core writes resolved path params here


def _to_openapi(
    request: RecordedRequest, spec: Mapping[str, Any], operation: OperationRef | None
) -> _OpenAPIRequest:
    """The request as `openapi-core` takes it, its nested form fields and query parameters
    decoded (`nested_form`) to match the spec `check_spec` validates against."""
    parts = urlsplit(request.url)
    headers = Headers(list(request.headers.items()))
    query, content_type, body = request_as_json(
        spec,
        method=request.method,
        template=operation.path if operation else None,
        query=parse_qsl(parts.query, keep_blank_values=True),
        content_type=(headers.get("Content-Type") or "").lower(),
        body=request.body,
    )
    return _OpenAPIRequest(
        host_url=f"{parts.scheme}://{parts.netloc}",
        path=parts.path or "/",
        method=request.method.lower(),
        body=body,
        content_type=content_type,
        parameters=RequestParameters(
            query=ImmutableMultiDict(query),
            header=headers,
            cookie=ImmutableMultiDict(),
            path={},
        ),
    )


def _public(message: str) -> str:
    """The message with the form type the spec names, not the one it is validated as."""
    return message.replace(NESTED_FORM_TYPE, FORM_TYPE)


def error_message(error: BaseException) -> str:
    """The most specific text along the error's cause chain (jsonschema messages),
    prefixed with the parameter it concerns, e.g. `query parameter limit: ...`."""
    prefix = ""
    current: BaseException | None = error
    while current is not None:
        name: object = getattr(current, "name", None)
        location: object = getattr(current, "location", None)
        if not prefix and isinstance(name, str) and isinstance(location, str):
            prefix = f"{location} parameter {name}: "
        schema_errors: object = getattr(current, "schema_errors", None)
        if schema_errors:
            return prefix + "; ".join(
                str(getattr(e, "message", e)) for e in cast(Sequence[object], schema_errors)
            )
        current = current.__cause__
    return prefix + str(error)


_REF_KEYWORDS = ("$ref", "$dynamicRef", "$recursiveRef")


def _reject_external_refs(doc: Mapping[str, Any]) -> None:
    """Only in-document references (`#...`) are allowed: resolving any other would make
    openapi-core read local files or fetch URLs named by a possibly untrusted spec.

    `$id` is refused outright: it moves the base URI, so even a `"#"` reference beneath
    it resolves to whatever document the `$id` names. A `discriminator.mapping` value
    is a reference too: the validator resolves the matched one as a `$ref`.

    This gives a clear error up front; `_NoRetrieval` is what guarantees nothing loads.
    """
    stack: list[object] = [doc]
    while stack:
        node = stack.pop()
        if isinstance(node, Mapping):
            mapping = cast(Mapping[str, object], node)
            if "$id" in mapping:
                raise ToolError(
                    f"OpenAPI spec sets a schema $id ({mapping['$id']!r}); not supported"
                )
            for keyword in _REF_KEYWORDS:
                ref = mapping.get(keyword)
                if isinstance(ref, str) and not ref.startswith("#"):
                    raise ToolError(
                        f"OpenAPI spec uses an external {keyword} ({ref!r}); not supported"
                    )
            discriminator = mapping.get("discriminator")
            if isinstance(discriminator, Mapping):
                targets = cast(Mapping[str, object], discriminator).get("mapping")
                if isinstance(targets, Mapping):
                    for target in cast(Mapping[str, object], targets).values():
                        if isinstance(target, str) and not target.startswith("#"):
                            raise ToolError(
                                "OpenAPI spec uses an external discriminator mapping "
                                f"({target!r}); not supported"
                            )
            stack.extend(mapping.values())
        elif isinstance(node, list):
            stack.extend(cast(list[object], node))


def _refuse_retrieval(uri: str) -> NoReturn:
    raise ToolError(f"refused to load {uri!r}: only in-document references are allowed")


class _NoRetrieval(Mapping[str, Callable[[str], NoReturn]]):
    """Resolver handlers that claim every URI scheme and refuse it.

    jsonschema_path falls back to `urlopen` (file, http, ftp, data, ...) for any scheme
    missing from its handlers, so an empty dict would not block anything. Claiming
    every scheme means no reference keyword, known to `_reject_external_refs` or not,
    can make the validator read a file or open a connection.
    """

    def __getitem__(self, scheme: str) -> Callable[[str], NoReturn]:
        return _refuse_retrieval

    def __contains__(self, scheme: object) -> bool:
        return True

    def __iter__(self) -> Iterator[str]:
        return iter(())

    def __len__(self) -> int:
        return 0


def _operation_of(method: str, path: str, index: SpecIndex) -> OperationRef | None:
    templates = [op.path for op in index.operations if op.method == method]
    template = match_path(path, templates)
    return OperationRef(method=method, path=template) if template else None


def _segments(pointer: str) -> list[str]:
    return [p.replace("~1", "/").replace("~0", "~") for p in pointer.split("/")[1:]]


def _body_has(request: RecordedRequest, segments: list[str]) -> bool:
    return _body_value(request, segments) is not _ABSENT


_ABSENT = object()


def _plain(node: Node) -> object:
    """A nested form as plain data, its values still text."""
    if isinstance(node, list):
        return node[-1]
    return {key: _plain(child) for key, child in node.items()}


def _body_value(request: RecordedRequest, segments: list[str]) -> object:
    """The body value at `segments` (JSON or form), or `_ABSENT`."""
    if request.body is None:
        return _ABSENT
    content_type = request.headers.get("Content-Type") or next(
        (v for k, v in request.headers.items() if k.lower() == "content-type"), ""
    )
    node: object
    if "form-urlencoded" in content_type.lower():
        text = request.body.decode("utf-8", errors="replace")
        node = _plain(nest(parse_qsl(text, keep_blank_values=True)))
    else:
        try:
            node = json.loads(request.body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _ABSENT
    for segment in segments:
        if not isinstance(node, Mapping) or segment not in node:
            return _ABSENT
        node = cast(Mapping[str, object], node)[segment]
    return node


def find_stale_fields(
    recordings: Sequence[RecordedRequest],
    spec: Mapping[str, Any],
    *,
    operation: OperationRef,
    location: str,
    pointer: str,
    replacement: str | None,
) -> list[ContractViolation]:
    """Requests to `operation` that still send the field a `rename_field` (or
    `remove_field`, with `replacement=None`) removed.

    This does not depend on the spec being strict: a to_version spec without
    `additionalProperties: false`, or one that still lists the field as deprecated,
    accepts it, but the migration says it must be gone."""
    index = SpecIndex.from_document(spec)
    segments = _segments(pointer)
    stale: list[ContractViolation] = []
    for request in recordings:
        path = strip_server(request.url, index.servers)
        method = request.method.upper()
        if path is None or _operation_of(method, path, index) != operation:
            continue
        if location == "request.query":
            query = dict(parse_qsl(urlsplit(request.url).query, keep_blank_values=True))
            found = len(segments) == 1 and segments[0] in query
        else:
            found = _body_has(request, segments)
        if found:
            outcome = "removes" if replacement is None else f"renames to {replacement}"
            stale.append(
                ContractViolation(
                    method=method,
                    path=path,
                    operation=operation,
                    message=f"still sends {pointer}, which this migration {outcome}",
                )
            )
    return stale


def find_stale_values(
    recordings: Sequence[RecordedRequest],
    spec: Mapping[str, Any],
    *,
    operation: OperationRef,
    location: str,
    pointer: str,
    mapping: Mapping[str, str],
) -> list[ContractViolation]:
    """Requests to `operation` that still send an enum value a `change_enum` renames."""
    segments = _segments(pointer)
    stale: list[ContractViolation] = []
    for request, path in _requests_to(recordings, spec, operation):
        value: object = _ABSENT
        if location == "request.query":
            query = dict(parse_qsl(urlsplit(request.url).query, keep_blank_values=True))
            if len(segments) == 1 and segments[0] in query:
                value = query[segments[0]]
        else:
            value = _body_value(request, segments)
        if isinstance(value, str) and value in mapping:
            stale.append(
                ContractViolation(
                    method=request.method.upper(),
                    path=path,
                    operation=operation,
                    message=(
                        f"still sends {pointer}={value!r}, "
                        f"which this migration renames to {mapping[value]!r}"
                    ),
                )
            )
    return stale


def find_missing_header(
    recordings: Sequence[RecordedRequest],
    spec: Mapping[str, Any],
    *,
    operation: OperationRef,
    header: str,
) -> list[ContractViolation]:
    """Requests to `operation` that don't send the header an `add_optional_header` adds."""
    wanted = header.lower()
    return [
        ContractViolation(
            method=request.method.upper(),
            path=path,
            operation=operation,
            message=f"does not send the {header} header, which this change adds",
        )
        for request, path in _requests_to(recordings, spec, operation)
        if not any(name.lower() == wanted for name in request.headers)
    ]


def _requests_to(
    recordings: Sequence[RecordedRequest],
    spec: Mapping[str, Any],
    operation: OperationRef | AnyOperation,
) -> Iterator[tuple[RecordedRequest, str]]:
    """The recorded requests that `spec` maps to `operation`, with their paths. For
    `"*"`, every request that maps to some operation of `spec`."""
    index = SpecIndex.from_document(spec)
    for request in recordings:
        path = strip_server(request.url, index.servers)
        method = request.method.upper()
        if path is None:
            continue
        found = _operation_of(method, path, index)
        if found is not None and (isinstance(operation, AnyOperation) or found == operation):
            yield request, path


def find_missing_fields(
    recordings: Sequence[RecordedRequest],
    spec: Mapping[str, Any],
    *,
    operation: OperationRef,
    location: str,
    pointer: str,
) -> list[ContractViolation]:
    """Requests to `operation` that don't send the field an `add_required_field` adds.
    Uncaptured bodies are left to `validate_requests` (they are counted as skipped)."""
    segments = _segments(pointer)
    missing: list[ContractViolation] = []
    for request, path in _requests_to(recordings, spec, operation):
        if location == "request.query":
            query = dict(parse_qsl(urlsplit(request.url).query, keep_blank_values=True))
            found = len(segments) == 1 and segments[0] in query
        elif not request.body_captured:
            continue
        else:
            found = _body_has(request, segments)
        if not found:
            missing.append(
                ContractViolation(
                    method=request.method.upper(),
                    path=path,
                    operation=operation,
                    message=f"does not send {pointer}, which this migration requires",
                )
            )
    return missing


def find_stale_operations(
    recordings: Sequence[RecordedRequest],
    from_spec: Mapping[str, Any],
    *,
    from_operation: OperationRef,
    to_operation: OperationRef,
) -> list[ContractViolation]:
    """Requests still sent to the operation a `replace_operation` replaces. Matched
    against the *from* spec: the old operation may be gone from the new one."""
    return [
        ContractViolation(
            method=request.method.upper(),
            path=path,
            operation=from_operation,
            message=(
                f"still calls {from_operation}, which this migration replaces with {to_operation}"
            ),
        )
        for request, path in _requests_to(recordings, from_spec, from_operation)
    ]


def sends_header(
    recordings: Sequence[RecordedRequest], spec: Mapping[str, Any], *, header: str, value: str
) -> bool:
    """Whether a recorded request to some operation of `spec` sends `header: value`."""
    return any(
        name.lower() == header.lower() and sent == value
        for request, _ in _requests_to(recordings, spec, AnyOperation())
        for name, sent in request.headers.items()
    )


def find_stale_header(
    recordings: Sequence[RecordedRequest],
    spec: Mapping[str, Any],
    *,
    operation: OperationRef | AnyOperation,
    header: str,
    from_values: Collection[str],
) -> list[ContractViolation]:
    """Requests to `operation` (for `"*"`, to any operation of `spec`) that still send one
    of `from_values` in `header` (`bump_version`)."""
    index = SpecIndex.from_document(spec)
    stale: list[ContractViolation] = []
    for request, path in _requests_to(recordings, spec, operation):
        sent = [v for k, v in request.headers.items() if k.lower() == header.lower()]
        old = next((v for v in sent if v in from_values), None)
        if old is not None:
            # A violation names one operation; for "*" it is the one the request maps to.
            named = _operation_of(request.method.upper(), path, index)
            if named is None:
                continue
            stale.append(
                ContractViolation(
                    method=request.method.upper(),
                    path=path,
                    operation=named,
                    message=f"still sends {header} {old}, which this migration replaces",
                )
            )
    return stale


def find_stale_auth(
    recordings: Sequence[RecordedRequest],
    spec: Mapping[str, Any],
    *,
    operation: OperationRef | AnyOperation,
    header: str,
    from_scheme: str,
    to_header: str | None,
) -> list[ContractViolation]:
    """Requests to `operation` that still send `header` with scheme `from_scheme`, and,
    with `to_header`, requests that don't send it (`change_auth_header`). The recorder
    keeps only the scheme word of a credential (`token <redacted>`), so the scheme is the
    first whitespace-separated token of the value; a fully redacted value is its own
    first token and never matches. The check never sees a credential."""
    index = SpecIndex.from_document(spec)
    stale: list[ContractViolation] = []
    for request, path in _requests_to(recordings, spec, operation):
        # A violation names one operation; for "*" it is the one the request maps to.
        resolved = _operation_of(request.method.upper(), path, index)
        if resolved is None:
            continue
        names = {name.lower() for name in request.headers}
        schemes = [
            value.split(maxsplit=1)[0].lower()
            for name, value in request.headers.items()
            if name.lower() == header.lower() and value.strip()
        ]
        messages: list[str] = []
        if from_scheme.lower() in schemes:
            messages.append(
                f"still sends {header}: {from_scheme} \u2026, which this migration replaces"
            )
        if to_header is not None and to_header.lower() not in names:
            messages.append(f"does not send {to_header}")
        stale += [
            ContractViolation(
                method=request.method.upper(), path=path, operation=resolved, message=message
            )
            for message in messages
        ]
    return stale


def site_reached(
    recordings: Sequence[RecordedRequest], file: str, first_line: int, last_line: int
) -> bool:
    """Whether a recorded request was sent from inside a call spanning these lines."""
    return any(
        frame_file == file and first_line <= line <= last_line
        for request in recordings
        for frame_file, line in request.frames
    )


def check_spec(spec: Mapping[str, Any]) -> OpenAPI:
    """The spec as an `OpenAPI` validator; `ToolError` if it is invalid or not self-contained."""
    _reject_external_refs(spec)
    try:
        return OpenAPI(
            SchemaPath.from_dict(spec_for_json(spec), handlers=_NoRetrieval()),
            config=Config(extra_media_type_deserializers={NESTED_FORM_TYPE: json_loads}),
        )
    except OpenAPIValidationError as exc:
        raise ToolError(
            f"the to_version spec is not a valid OpenAPI document: {exc.message}"
        ) from exc


def validate_requests(
    recordings: Sequence[RecordedRequest], spec: Mapping[str, Any]
) -> ContractResult:
    """Validate the recordings that target one of the spec's servers."""
    openapi = check_spec(spec)
    index = SpecIndex.from_document(spec)
    checked = skipped = 0
    violations: list[ContractViolation] = []
    seen: set[OperationRef] = set()
    for request in recordings:
        path = strip_server(request.url, index.servers)
        if path is None:
            continue
        if not request.body_captured:
            skipped += 1
            continue
        checked += 1
        method = request.method.upper()
        operation = _operation_of(method, path, index)
        if operation is not None:
            seen.add(operation)
        for error in openapi.unmarshal_request(_to_openapi(request, spec, operation)).errors:
            violations.append(
                ContractViolation(
                    method=method,
                    path=path,
                    operation=operation,
                    message=_public(error_message(error)),
                )
            )
    return ContractResult(
        requests_checked=checked,
        requests_skipped=skipped,
        violations=violations,
        operations_seen=frozenset(seen),
    )


async def record_test_run(
    python: Path,
    repo_dir: Path,
    *,
    timeout: float = TEST_TIMEOUT,
    env: Mapping[str, str] | None = None,
    args: Sequence[str] = (),
    paths: Sequence[str] = (),
) -> tuple[CheckResult, list[RecordedRequest], int]:
    """Run the repo's tests with the recorder; return the `tests` check and recordings.

    `env` adds variables the user chose to pass through (`--pass-env`); `args` and `paths`
    (the config's `tests:`) follow the recorder's own arguments."""
    with tempfile.TemporaryDirectory(prefix="apimend-contract-") as tmp:
        plugin_dir = install_recorder(Path(tmp) / "plugin")
        log = Path(tmp) / "requests.jsonl"
        result = await run_tests(
            python,
            repo_dir,
            extra_pythonpath=[plugin_dir],
            extra_args=["-p", RECORDER_MODULE, *args, *paths],
            env={**(env or {}), LOG_ENV: str(log), ROOT_ENV: str(repo_dir)},
            timeout=timeout,
        )
        recordings, errors = read_recordings(log)
    return result, recordings, errors
