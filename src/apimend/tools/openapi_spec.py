"""Load an OpenAPI document into an index of its servers and operations."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import yaml
from pydantic import BaseModel, ConfigDict

from apimend.errors import ToolError
from apimend.models import AnyOperation, Location, OperationRef, SdkRef, WebhookRef

HTTP_METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch", "trace"})


class SpecIndex(BaseModel):
    """What the resolver needs from a spec: absolute server URLs and operations."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    servers: tuple[str, ...]
    operations: frozenset[OperationRef]
    webhooks: frozenset[str] | None = None  # events with an operation; None: no `webhooks`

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
        raw_hooks = doc.get("webhooks")
        # Only events with an operation (`webhook_operation`): an entry without one has
        # no payload to verify a handler against. None only without a `webhooks` object
        # (the OpenAPI 3.0 fallback, decision 7).
        webhooks = (
            frozenset(
                k
                for k in cast(Mapping[Any, Any], raw_hooks)
                if isinstance(k, str) and webhook_operation(doc, k) is not None
            )
            if isinstance(raw_hooks, Mapping)
            else None
        )
        return cls(servers=tuple(servers), operations=frozenset(operations), webhooks=webhooks)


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
    document: Mapping[str, Any],
    operation: OperationRef | WebhookRef | AnyOperation | SdkRef,
    *,
    limit: int = 4000,
) -> str:
    """The operation's parameters and request body, in-document `$ref`s inlined (depth
    at most 4), as compact JSON cut to `limit` characters. "" if the spec lacks it, and
    for sdk symbols, which are no operation. For `"*"`, which is no one operation, the
    security schemes and top-level `security`."""
    if isinstance(operation, SdkRef):
        return ""
    if isinstance(operation, AnyOperation):
        components = document.get("components")
        schemes = (
            cast(Mapping[str, Any], components).get("securitySchemes")
            if isinstance(components, Mapping)
            else None
        )
        excerpt = {
            k: v
            for k, v in (("securitySchemes", schemes), ("security", document.get("security")))
            if v
        }
        return _compact(_inline(excerpt, document, 0, [_MAX_NODES]), limit) if excerpt else ""
    if isinstance(operation, WebhookRef):
        hook = webhook_operation(document, operation.event)
        if hook is None or hook.get("requestBody") is None:
            return ""
        return _compact(
            _inline({"requestBody": hook["requestBody"]}, document, 0, [_MAX_NODES]), limit
        )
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
    return _compact(_inline(excerpt, document, 0, [_MAX_NODES]), limit)


def _compact(node: object, limit: int) -> str:
    text = json.dumps(node, separators=(",", ":"), ensure_ascii=False)
    return text if len(text) <= limit else text[: limit - 1] + "…"


_MAX_FIELD_DEPTH = 8
_PARAMETER_LOCATIONS: Mapping[str, str] = {
    "request.query": "query",
    "request.path": "path",
    "request.header": "header",
}


def normalize_pointer(pointer: str, location: Location) -> str:
    """A target pointer in the form `request_fields` returns: a leading `/` (manifests
    write query pointers both as `limit` and `/limit`), header names lowercased. The
    empty pointer (the whole operation) stays empty."""
    if not pointer:
        return ""
    out = pointer if pointer.startswith("/") else f"/{pointer}"
    return out.lower() if location == "request.header" else out


def _operation(
    document: Mapping[str, Any], operation: OperationRef
) -> tuple[Mapping[str, Any], Mapping[str, Any]] | None:
    paths = document.get("paths")
    item = (
        cast(Mapping[str, Any], paths).get(operation.path) if isinstance(paths, Mapping) else None
    )
    if not isinstance(item, Mapping):
        return None
    path_item = cast(Mapping[str, Any], item)
    op = path_item.get(operation.method.lower())
    if not isinstance(op, Mapping):
        return None
    return path_item, cast(Mapping[str, Any], op)


def _resolve(node: object, document: Mapping[str, Any], seen: frozenset[str]) -> object:
    """Follow local `$ref`s; a cycle or an external/unresolved ref gives None."""
    while isinstance(node, Mapping):
        mapping = cast(Mapping[str, Any], node)
        ref = mapping.get("$ref")
        if not isinstance(ref, str):
            return mapping
        if not ref.startswith("#/") or ref in seen:
            return None
        seen = seen | {ref}
        node = _pointer(document, ref)
    return node


def resolve_ref(node: object, document: Mapping[str, Any]) -> object:
    """Follow local `$ref`s in `node`; a cycle or an external/unresolved ref gives None."""
    return _resolve(node, document, frozenset())


def _body_fields(
    schema: object,
    document: Mapping[str, Any],
    prefix: str,
    depth: int,
    seen: frozenset[str],
    budget: list[int],
    out: set[str],
) -> None:
    budget[0] -= 1
    if budget[0] < 0 or depth > _MAX_FIELD_DEPTH:
        return
    if not isinstance(schema, Mapping):
        return
    ref = cast(Mapping[str, Any], schema).get("$ref")
    if isinstance(ref, str):
        if not ref.startswith("#/") or ref in seen:
            return
        seen = seen | {ref}
    node = _resolve(cast(Mapping[str, Any], schema), document, frozenset())
    if not isinstance(node, Mapping):
        return
    mapping = cast(Mapping[str, Any], node)
    for combinator in ("allOf", "anyOf", "oneOf"):
        for part in _as_list(mapping.get(combinator)):
            _body_fields(part, document, prefix, depth, seen, budget, out)
    properties = mapping.get("properties")
    if not isinstance(properties, Mapping):
        return
    for name, child in cast(Mapping[Any, Any], properties).items():
        if budget[0] <= 0:
            return
        if not isinstance(name, str):
            continue
        pointer = f"{prefix}/{name.replace('~', '~0').replace('/', '~1')}"
        out.add(pointer)
        _body_fields(child, document, pointer, depth + 1, seen, budget, out)


def request_fields(
    document: Mapping[str, Any], operation: OperationRef, location: Location
) -> frozenset[str] | None:
    """Pointers of the fields a consumer can send to `operation` at `location`.

    `request.body`: object properties under every media type of the request body,
    through local `$ref`s and `allOf`/`anyOf`/`oneOf`, nested objects to depth 8 (not
    into array `items`). `request.query|path|header`: `/<name>` of the parameters with
    that `in` (header names lowercased). `response.*`: empty. None if the spec has no
    such operation."""
    found = _operation(document, operation)
    if found is None:
        return None
    path_item, op = found
    if location == "request.body":
        out: set[str] = set()
        budget = [_MAX_NODES]
        body = _resolve(op.get("requestBody"), document, frozenset())
        content = (
            cast(Mapping[str, Any], body).get("content") if isinstance(body, Mapping) else None
        )
        if isinstance(content, Mapping):
            for media in cast(Mapping[str, Any], content).values():
                if isinstance(media, Mapping):
                    schema = cast(Mapping[str, Any], media).get("schema")
                    _body_fields(schema, document, "", 0, frozenset(), budget, out)
        return frozenset(out)
    where = _PARAMETER_LOCATIONS.get(location)
    if where is None:
        return frozenset()
    names: set[str] = set()
    for raw in [*_as_list(path_item.get("parameters")), *_as_list(op.get("parameters"))]:
        param = _resolve(raw, document, frozenset())
        if not isinstance(param, Mapping):
            continue
        mapping = cast(Mapping[str, Any], param)
        name = mapping.get("name")
        if mapping.get("in") == where and isinstance(name, str):
            names.add(normalize_pointer(name, location))
    return frozenset(names)


def webhook_operation(document: Mapping[str, Any], event: str) -> Mapping[str, Any] | None:
    """`webhooks[event]`'s `post` operation, else its first HTTP-method operation."""
    hooks = document.get("webhooks")
    if not isinstance(hooks, Mapping):
        return None
    item = _resolve(cast(Mapping[str, Any], hooks).get(event), document, frozenset())
    if not isinstance(item, Mapping):
        return None
    path_item = cast(Mapping[object, Any], item)  # YAML keys can be ints or bools
    keys = ["post", *(k for k in path_item if isinstance(k, str) and k.lower() in HTTP_METHODS)]
    for key in keys:
        op = path_item.get(key)
        if isinstance(op, Mapping):
            return cast(Mapping[str, Any], op)
    return None


def webhook_payload_fields(document: Mapping[str, Any], event: str) -> frozenset[str] | None:
    """Pointers of the properties of the webhook's JSON request body, walked like
    `request_fields`' body branch. None if the event or its body is missing."""
    op = webhook_operation(document, event)
    if op is None:
        return None
    body = _resolve(op.get("requestBody"), document, frozenset())
    content = cast(Mapping[str, Any], body).get("content") if isinstance(body, Mapping) else None
    if not isinstance(content, Mapping):
        return None
    out: set[str] = set()
    budget = [_MAX_NODES]
    found = False
    for media_type, media in cast(Mapping[str, Any], content).items():
        if "json" in str(media_type).lower() and isinstance(media, Mapping):
            found = True
            schema = cast(Mapping[str, Any], media).get("schema")
            _body_fields(schema, document, "", 0, frozenset(), budget, out)
    return frozenset(out) if found else None
