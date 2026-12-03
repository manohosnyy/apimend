"""Load an OpenAPI document into an index of its servers and operations."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import yaml
from pydantic import BaseModel, ConfigDict

from apimend.errors import ToolError
from apimend.models import OperationRef

HTTP_METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch", "trace"})


class SpecIndex(BaseModel):
    """What the resolver needs from a spec: absolute server URLs and operations."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    servers: tuple[str, ...]
    operations: frozenset[OperationRef]

    @property
    def paths(self) -> frozenset[str]:
        return frozenset(op.path for op in self.operations)

    @classmethod
    def from_document(cls, doc: Mapping[str, Any]) -> SpecIndex:
        servers: list[str] = []
        for server in _as_list(doc.get("servers")):
            url = (
                cast(Mapping[Any, Any], server).get("url") if isinstance(server, Mapping) else None
            )
            # Server variables (`https://{region}.x`) can never match a literal URL.
            if isinstance(url, str) and url.startswith(("http://", "https://")) and "{" not in url:
                servers.append(url.rstrip("/"))

        operations: set[OperationRef] = set()
        paths = doc.get("paths")
        if isinstance(paths, Mapping):
            for path, item in cast(Mapping[Any, Any], paths).items():
                if not isinstance(path, str) or not isinstance(item, Mapping):
                    continue
                for key in cast(Mapping[Any, Any], item):
                    if isinstance(key, str) and key.lower() in HTTP_METHODS:
                        operations.add(OperationRef(method=key, path=path))
        return cls(servers=tuple(servers), operations=frozenset(operations))


def _as_list(value: object) -> list[Any]:
    return cast(list[Any], value) if isinstance(value, list) else []


def load_spec_document(path: Path) -> dict[str, Any]:
    """Read a JSON or YAML OpenAPI document. Raises `ToolError` naming the file."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ToolError(f"cannot read OpenAPI spec {path}: {exc}") from exc
    try:
        doc: object = (
            yaml.safe_load(text) if path.suffix.lower() in {".yaml", ".yml"} else json.loads(text)
        )
    except (json.JSONDecodeError, yaml.YAMLError) as exc:
        raise ToolError(f"cannot parse OpenAPI spec {path}: {exc}") from exc
    if not isinstance(doc, Mapping) or not isinstance(
        cast(Mapping[Any, Any], doc).get("paths"), Mapping
    ):
        raise ToolError(f"OpenAPI spec {path} has no `paths` object")
    return dict(cast(Mapping[str, Any], doc))


def load_spec(path: Path) -> SpecIndex:
    """Read a JSON or YAML OpenAPI document into a `SpecIndex`."""
    return SpecIndex.from_document(load_spec_document(path))


_MAX_REF_DEPTH = 4
_MAX_NODES = 5_000  # a spec whose refs fan out must not expand without bound


def _pointer(document: Mapping[str, Any], ref: str) -> object:
    node: object = document
    for raw in ref[2:].split("/"):
        key = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, Mapping) and key in node:
            node = cast(Mapping[str, object], node)[key]
        elif isinstance(node, list) and key.isdigit() and int(key) < len(cast(list[Any], node)):
            node = cast(list[Any], node)[int(key)]
        else:
            return "<unresolved $ref>"
    return node


def _inline(node: object, document: Mapping[str, Any], depth: int, budget: list[int]) -> object:
    budget[0] -= 1
    if budget[0] < 0:
        return "…"
    if isinstance(node, Mapping):
        mapping = cast(Mapping[str, Any], node)
        ref = mapping.get("$ref")
        if isinstance(ref, str):
            if not ref.startswith("#/"):
                return "<external $ref>"
            if depth >= _MAX_REF_DEPTH:
                return "…"
            return _inline(_pointer(document, ref), document, depth + 1, budget)
        return {k: _inline(v, document, depth, budget) for k, v in mapping.items()}
    if isinstance(node, list):
        return [_inline(v, document, depth, budget) for v in cast(list[Any], node)]
    return node


def operation_excerpt(
    document: Mapping[str, Any], operation: OperationRef, *, limit: int = 4000
) -> str:
    """The operation's parameters and request body, in-document `$ref`s inlined (depth
    at most 4), as compact JSON cut to `limit` characters. "" if the spec lacks it."""
    paths = document.get("paths")
    item = (
        cast(Mapping[str, Any], paths).get(operation.path) if isinstance(paths, Mapping) else None
    )
    if not isinstance(item, Mapping):
        return ""
    path_item = cast(Mapping[str, Any], item)
    op = path_item.get(operation.method.lower())
    if not isinstance(op, Mapping):
        return ""
    body = cast(Mapping[str, Any], op)
    excerpt: dict[str, object] = {
        "parameters": [*_as_list(path_item.get("parameters")), *_as_list(body.get("parameters"))]
    }
    if body.get("requestBody") is not None:
        excerpt["requestBody"] = body["requestBody"]
    inlined = _inline(excerpt, document, 0, [_MAX_NODES])
    text = json.dumps(inlined, separators=(",", ":"), ensure_ascii=False)
    return text if len(text) <= limit else text[: limit - 1] + "…"
