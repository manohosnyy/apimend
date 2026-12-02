"""pytest plugin injected into the consumer's test run by `apimend.tools.contract_check`.

It records every outgoing request at the client layer (`requests.Session.send`,
`httpx.Client.send`, `httpx.AsyncClient.send`), *before* mocking libraries such as
`responses` or `respx` intercept it, and appends it as one JSON line to the file named
by `APIMEND_CONTRACT_LOG`. apimend validates the recordings in its own process.

It runs inside the consumer's interpreter, so it uses only the standard library and
Python 3.9 syntax, and never imports apimend. Credentials are redacted before anything
is written: header values keep only their scheme word (`token <redacted>`), and
credential-like query parameters are replaced. Recording never breaks a request.
"""

from __future__ import annotations

import base64
import contextlib
import functools
import inspect
import json
import os
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

LOG_ENV = "APIMEND_CONTRACT_LOG"
ROOT_ENV = "APIMEND_CONTRACT_ROOT"  # frames under this directory are recorded
_MAX_FRAMES = 50
REDACTED = "<redacted>"
SENSITIVE_HEADERS = frozenset(
    {"authorization", "proxy-authorization", "cookie", "x-api-key", "api-key"}
)
_SENSITIVE_QUERY = re.compile(r"(?i)api[_-]?key|token|secret|password|signature")
_SCHEME = re.compile(r"^([A-Za-z]+) ")

_originals: list[tuple[Any, str, Any]] = []


def _redact_header(name: str, value: str) -> str:
    if name.lower() not in SENSITIVE_HEADERS:
        return value
    match = _SCHEME.match(value)
    return f"{match.group(1)} {REDACTED}" if match else REDACTED


def _redact_url(url: str) -> str:
    parts = urlsplit(url)
    if not parts.query:
        return url
    pairs = [
        (k, REDACTED if _SENSITIVE_QUERY.search(k) else v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
    ]
    return urlunsplit(parts._replace(query=urlencode(pairs)))


@functools.lru_cache(maxsize=4096)
def _relative(filename: str, root: str) -> str | None:
    if not os.path.isabs(filename):  # "<frozen runpy>", "<string>": not a file
        return None
    path = os.path.realpath(filename)
    return path[len(root) :].replace(os.sep, "/") if path.startswith(root) else None


def _frames() -> list[list[Any]]:
    """[file, line] of each calling frame inside the repo, innermost first.

    apimend uses them to prove each rewritten call site was exercised, and that it
    ran from this checkout rather than another one installed in the environment."""
    root = os.environ.get(ROOT_ENV)
    if not root:
        return []
    root = os.path.join(os.path.realpath(root), "")
    frames: list[list[Any]] = []
    current = inspect.currentframe()
    frame = current.f_back if current is not None else None
    while frame is not None and len(frames) < _MAX_FRAMES:
        relative = _relative(frame.f_code.co_filename, root)
        if relative is not None:
            frames.append([relative, frame.f_lineno])
        frame = frame.f_back
    return frames


def _write(entry: dict[str, Any]) -> None:
    path = os.environ.get(LOG_ENV)
    if not path:
        return
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as log:
        log.write(json.dumps(entry) + "\n")


def _record(client: str, method: str, url: str, headers: Any, body: Any, captured: bool) -> None:
    try:
        if isinstance(body, str):
            body = body.encode("utf-8")
        if body is not None and not isinstance(body, (bytes, bytearray)):
            body, captured = None, False
        entry: dict[str, Any] = {
            "client": client,
            "method": str(method).upper(),
            "url": _redact_url(str(url)),
            "headers": {str(k): _redact_header(str(k), str(v)) for k, v in headers.items()},
            "body_b64": base64.b64encode(bytes(body)).decode("ascii") if body else None,
            "body_captured": captured,
            "frames": _frames(),
        }
        _write(entry)
    except Exception as exc:  # recording must never break the consumer's request
        with contextlib.suppress(OSError):
            _write({"error": type(exc).__name__})


def _httpx_body(request: Any) -> tuple[bytes | None, bool]:
    try:
        return request.content, True
    except Exception:  # httpx.RequestNotRead: a streaming body we must not consume
        return None, False


def _wrap_requests(original: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(original)
    def send(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        _record("requests", request.method, request.url, request.headers, request.body, True)
        return original(self, request, *args, **kwargs)

    return send


def _wrap_httpx(original: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(original)
    def send(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        body, captured = _httpx_body(request)
        _record("httpx", request.method, request.url, request.headers, body, captured)
        return original(self, request, *args, **kwargs)

    return send


def _wrap_httpx_async(original: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(original)
    async def send(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        body, captured = _httpx_body(request)
        _record("httpx", request.method, request.url, request.headers, body, captured)
        return await original(self, request, *args, **kwargs)

    return send


def _patch(owner: Any, wrap: Callable[[Callable[..., Any]], Callable[..., Any]]) -> None:
    original = owner.send
    _originals.append((owner, "send", original))
    owner.send = wrap(original)


def pytest_configure(config: Any) -> None:
    if not os.environ.get(LOG_ENV):
        return
    try:
        import requests

        _patch(requests.Session, _wrap_requests)
    except ImportError:
        pass
    try:
        import httpx

        _patch(httpx.Client, _wrap_httpx)
        _patch(httpx.AsyncClient, _wrap_httpx_async)
    except ImportError:
        pass


def pytest_unconfigure(config: Any) -> None:
    while _originals:
        owner, name, original = _originals.pop()
        setattr(owner, name, original)
