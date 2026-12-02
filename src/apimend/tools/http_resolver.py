"""Resolve a call's URL argument to an OpenAPI operation.

Only literal URLs and f-strings with a literal scheme and host are resolved. Anything
built at runtime (`BASE + "/v1"`, `f"{settings.API}/v1"`) returns `None` here; the
LLM Analyst handles those from S4.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Sequence

from pydantic import BaseModel, ConfigDict

from apimend.models import OperationRef
from apimend.tools.code_search import HttpCall
from apimend.tools.openapi_spec import SpecIndex

PLACEHOLDER = "{}"
# No real URL argument is this long; longer text is not parsed at all.
MAX_URL_SOURCE_CHARS = 4096


class ResolvedCall(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    call: HttpCall
    operation: OperationRef
    url: str


def url_template(url_source: str) -> str | None:
    """Literal string -> itself; f-string -> literal parts with `{}` per interpolation."""
    if len(url_source) > MAX_URL_SOURCE_CHARS:
        return None
    try:
        expr = ast.parse(url_source.strip(), mode="eval").body
    # Hostile sources (deep operator chains) exhaust the parser rather than fail to parse.
    except (SyntaxError, RecursionError, MemoryError):
        return None
    if isinstance(expr, ast.Constant):
        return expr.value if isinstance(expr.value, str) else None
    if isinstance(expr, ast.JoinedStr):
        parts: list[str] = []
        for value in expr.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            else:
                parts.append(PLACEHOLDER)
        return "".join(parts)
    return None


def _split_origin(url: str) -> tuple[str, str] | None:
    """`https://Host.x/a?b` -> (`https://host.x`, `/a?b`); None without a scheme."""
    scheme_end = url.find("://")
    if scheme_end <= 0:
        return None
    rest_start = scheme_end + 3
    ends = [i for i in (url.find(c, rest_start) for c in "/?#") if i != -1]
    host_end = min(ends) if ends else len(url)
    return url[:host_end].lower(), url[host_end:]


def strip_server(url: str, servers: Sequence[str]) -> str | None:
    """The request path of `url` if it starts with one of `servers`, else None."""
    split = _split_origin(url)
    if split is None:
        return None
    origin, rest = split
    for server in servers:
        server_split = _split_origin(server)
        if server_split is None or server_split[0] != origin:
            continue
        base = server_split[1].rstrip("/")
        if not rest.startswith(base) or rest[len(base) : len(base) + 1] not in ("", "/", "?", "#"):
            continue
        path = rest[len(base) :]
        for marker in "?#":
            path = path.split(marker, 1)[0]
        return path or "/"
    return None


def _segments(path: str) -> list[str]:
    trimmed = path.rstrip("/") if path != "/" else path
    return trimmed.split("/")[1:]


def _is_param(segment: str) -> bool:
    return segment.startswith("{") and segment.endswith("}") and len(segment) > 2


def _literal_count(path: str, template: str) -> int | None:
    """Number of literal segments if `path` matches `template`, else None."""
    concrete, pattern = _segments(path), _segments(template)
    if len(concrete) != len(pattern):
        return None
    literals = 0
    for seg, pat in zip(concrete, pattern, strict=True):
        if _is_param(pat):
            if not seg:
                return None
        elif PLACEHOLDER in seg or seg != pat:
            return None
        else:
            literals += 1
    return literals


def match_path(path: str, templates: Iterable[str]) -> str | None:
    """The most specific template matching `path`; None if none or a tie."""
    scored = [
        (score, template)
        for template in templates
        if (score := _literal_count(path, template)) is not None
    ]
    if not scored:
        return None
    best = max(score for score, _ in scored)
    winners = [template for score, template in scored if score == best]
    return winners[0] if len(winners) == 1 else None


def resolve_call(call: HttpCall, spec: SpecIndex) -> ResolvedCall | None:
    """The spec operation `call` hits, or None if it can't be resolved statically."""
    if call.method is None or call.url_source is None:
        return None
    url = url_template(call.url_source)
    if url is None:
        return None
    path = strip_server(url, spec.servers)
    if path is None:
        return None
    template = match_path(path, spec.paths)
    if template is None:
        return None
    operation = OperationRef(method=call.method, path=template)
    if operation not in spec.operations:
        return None
    return ResolvedCall(call=call, operation=operation, url=url)
