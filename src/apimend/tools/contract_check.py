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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qsl, urlsplit

from openapi_core import OpenAPI
from openapi_core.datatypes import RequestParameters
from pydantic import BaseModel, ConfigDict, ValidationError
from werkzeug.datastructures import Headers, ImmutableMultiDict

from apimend.errors import ToolError
from apimend.models import CheckResult, ContractViolation, OperationRef
from apimend.tools.checks import TEST_TIMEOUT, run_tests
from apimend.tools.http_resolver import match_path, strip_server
from apimend.tools.openapi_spec import SpecIndex

RECORDER_MODULE = "apimend_contract_recorder"
LOG_ENV = "APIMEND_CONTRACT_LOG"


class RecordedRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    client: str
    method: str
    url: str
    headers: dict[str, str]
    body: bytes | None
    body_captured: bool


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


def _to_openapi(request: RecordedRequest) -> _OpenAPIRequest:
    parts = urlsplit(request.url)
    headers = Headers(list(request.headers.items()))
    return _OpenAPIRequest(
        host_url=f"{parts.scheme}://{parts.netloc}",
        path=parts.path or "/",
        method=request.method.lower(),
        body=request.body,
        content_type=(headers.get("Content-Type") or "").lower(),
        parameters=RequestParameters(
            query=ImmutableMultiDict(parse_qsl(parts.query, keep_blank_values=True)),
            header=headers,
            cookie=ImmutableMultiDict(),
            path={},
        ),
    )


def _message(error: BaseException) -> str:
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


def _reject_external_refs(doc: Mapping[str, Any]) -> None:
    """Only in-document `$ref`s (`#/...`) are allowed: resolving any other would make
    openapi-core read local files or fetch URLs named by a possibly untrusted spec."""
    stack: list[object] = [doc]
    while stack:
        node = stack.pop()
        if isinstance(node, Mapping):
            mapping = cast(Mapping[str, object], node)
            ref = mapping.get("$ref")
            if isinstance(ref, str) and not ref.startswith("#"):
                raise ToolError(f"OpenAPI spec uses an external $ref ({ref!r}); not supported")
            stack.extend(mapping.values())
        elif isinstance(node, list):
            stack.extend(cast(list[object], node))


def validate_requests(
    recordings: Sequence[RecordedRequest], spec: Mapping[str, Any]
) -> ContractResult:
    """Validate the recordings that target one of the spec's servers."""
    _reject_external_refs(spec)
    index = SpecIndex.from_document(spec)
    openapi = OpenAPI.from_dict(dict(spec))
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
        templates = [op.path for op in index.operations if op.method == method]
        template = match_path(path, templates)
        operation = OperationRef(method=method, path=template) if template else None
        if operation is not None:
            seen.add(operation)
        for error in openapi.unmarshal_request(_to_openapi(request)).errors:
            violations.append(
                ContractViolation(
                    method=method, path=path, operation=operation, message=_message(error)
                )
            )
    return ContractResult(
        requests_checked=checked,
        requests_skipped=skipped,
        violations=violations,
        operations_seen=frozenset(seen),
    )


async def record_test_run(
    python: Path, repo_dir: Path, *, timeout: float = TEST_TIMEOUT
) -> tuple[CheckResult, list[RecordedRequest], int]:
    """Run the repo's tests with the recorder; return the `tests` check and recordings."""
    with tempfile.TemporaryDirectory(prefix="apimend-contract-") as tmp:
        plugin_dir = install_recorder(Path(tmp) / "plugin")
        log = Path(tmp) / "requests.jsonl"
        result = await run_tests(
            python,
            repo_dir,
            extra_pythonpath=[plugin_dir],
            extra_args=["-p", RECORDER_MODULE],
            env={LOG_ENV: str(log)},
            timeout=timeout,
        )
        recordings, errors = read_recordings(log)
    return result, recordings, errors
