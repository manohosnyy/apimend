"""Nested form fields and query parameters (`a[b][0]=c`), as Stripe's API takes them.

Stripe's OpenAPI spec describes them with `style: deepObject` on objects, arrays and
`anyOf`s. OpenAPI only defines that style for flat objects, so `openapi-core` refuses the
rest: an optional `expand` array made every request to the operation fail, sent or not. It
also drops form fields the schema doesn't name, so a misspelled one passed.

So the contract check decodes these itself (`request_as_json`) into the JSON value the
schema describes, and validates it against a spec that asks for JSON in the same places
(`spec_for_json`). Schemas are untouched: what is valid is still `openapi-core`'s call.
Operations that don't use `deepObject` in a form keep their form validation.

Two `[]` forms are read as their servers do: `a[]=1&a[]=2` is a list; `a[][x]=1&a[][y]=2`
is one item. A name that doesn't nest (unbalanced, deeper than `MAX_DEPTH`, or both a value
and a parent) stays a plain field, which a strict schema then refuses.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, TypeAlias, cast
from urllib.parse import parse_qsl

from apimend.tools.openapi_spec import resolve_ref

FORM_TYPE = "application/x-www-form-urlencoded"
# Stands in for FORM_TYPE in the rewritten spec; not `application/json`, so a request that
# really sends JSON to a form endpoint is still refused.
NESTED_FORM_TYPE = "application/vnd.apimend.form+json"
MAX_DEPTH = 20
_MAX_HOPS = 8  # `anyOf` inside `anyOf` at one value: ends a schema that refers to itself
_DEEP = "deepObject"
_NAME = re.compile(r"([^\[\]]+)((?:\[[^\[\]]*\])+)")
_INTEGER = re.compile(r"-?\d{1,100}")
_NUMBER = re.compile(r"-?\d{1,100}(?:\.\d{1,100})?(?:[eE][+-]?\d{1,3})?")
_BOOLEANS = {"true": True, "false": False}

# A parent, or the values sent under one name.
Node: TypeAlias = "dict[str, Node] | list[str]"


def _segments(name: str) -> list[str]:
    match = _NAME.fullmatch(name)
    if match is None:
        return [name]
    segments = [match.group(1), *match.group(2)[1:-1].split("][")]
    return segments if len(segments) <= MAX_DEPTH else [name]


def nest(pairs: Iterable[tuple[str, str]]) -> dict[str, Node]:
    """The tree bracketed names spell. Array indexes stay keys (`{"0": ...}`)."""
    root: dict[str, Node] = {}
    for name, value in pairs:
        *parents, leaf = _segments(name)
        node = root
        for parent in parents:
            child = node.setdefault(parent, {})
            if isinstance(child, list):  # already a value
                node, leaf = root, name
                break
            node = child
        held = node.setdefault(leaf, [])
        if isinstance(held, dict):  # already a parent
            held = root.setdefault(f"{name}[]", [])
        if isinstance(held, list):
            held.append(value)
    return root


def _mapping(value: object) -> Mapping[str, Any]:
    return cast(Mapping[str, Any], value) if isinstance(value, Mapping) else {}


def _list(value: object) -> list[Any]:
    return cast(list[Any], value) if isinstance(value, list) else []


def _untyped(node: Node) -> object:
    if isinstance(node, list):
        return node[0]
    return {key: _untyped(child) for key, child in node.items()}


def _items(node: dict[str, Node]) -> list[Node] | None:
    """The elements of `a[0]`, `a[1]`, ... (in index order) and `a[]`; None for other keys."""
    if not all(key == "" or (key.isascii() and key.isdigit()) for key in node):
        return None
    items = [node[key] for key in sorted((k for k in node if k), key=int)]
    appended = node.get("")
    if isinstance(appended, list):
        items += [[value] for value in appended]
    elif appended is not None:
        items.append(appended)
    return items


def _types(schema: Mapping[str, Any]) -> list[str]:
    declared = schema.get("type")
    if isinstance(declared, str):
        return [declared]
    if declared is None and "properties" in schema:
        return ["object"]
    return [t for t in _list(declared) if isinstance(t, str)]


def _scalar(text: str, types: Sequence[str]) -> object:
    """`text` as the first type it reads as; itself when none (the schema then refuses it)."""
    for declared in types:
        if declared == "string":
            return text
        if declared == "integer" and _INTEGER.fullmatch(text):
            return int(text)
        if declared == "number" and _NUMBER.fullmatch(text):
            return float(text)
        if declared == "boolean" and text.lower() in _BOOLEANS:
            return _BOOLEANS[text.lower()]
    return text


def _fits(value: object, schema: object, doc: Mapping[str, Any], hops: int = 0) -> bool:
    """Whether `value` has the shape of `schema`. Only picks an `anyOf` branch to read the
    text by; the validator decides what is valid."""
    resolved = _mapping(resolve_ref(schema, doc))
    branches = [*_list(resolved.get("anyOf")), *_list(resolved.get("oneOf"))]
    if branches:
        return hops < _MAX_HOPS and any(_fits(value, b, doc, hops + 1) for b in branches)
    enum = resolved.get("enum")
    if isinstance(enum, list) and value not in cast(list[object], enum):
        return False
    types = _types(resolved)
    if isinstance(value, dict):
        fields = cast(dict[str, object], value)
        properties = _mapping(resolved.get("properties"))
        return (
            (not types or "object" in types)
            and all(name in fields for name in _list(resolved.get("required")))
            and (
                not properties
                or "additionalProperties" in resolved
                or set(fields) <= set(properties)
            )
            and all(_fits(v, properties[k], doc) for k, v in fields.items() if k in properties)
        )
    if isinstance(value, list):
        items = resolved.get("items", {})
        return (not types or "array" in types) and all(
            _fits(v, items, doc) for v in cast(list[object], value)
        )
    if not types:
        return True
    if isinstance(value, bool):
        return "boolean" in types
    if isinstance(value, int):
        return "integer" in types or "number" in types
    return ("number" if isinstance(value, float) else "string") in types


def typed(node: Node, schema: object, doc: Mapping[str, Any], hops: int = 0) -> object:
    """`node` as the JSON value `schema` describes. Text that doesn't read as the schema's
    type stays text, so the validator names it."""
    resolved = _mapping(resolve_ref(schema, doc))
    branches = [*_list(resolved.get("anyOf")), *_list(resolved.get("oneOf"))]
    if branches:
        if hops >= _MAX_HOPS:
            return _untyped(node)
        values = [typed(node, branch, doc, hops + 1) for branch in branches]
        fitting = (v for v, b in zip(values, branches, strict=True) if _fits(v, b, doc, hops + 1))
        return next(fitting, _untyped(node))
    types = _types(resolved)
    if isinstance(node, list):
        return _scalar(node[0], types)
    if "array" in types and (items := _items(node)) is not None:
        return [typed(item, resolved.get("items", {}), doc) for item in items]
    properties = _mapping(resolved.get("properties"))
    other = resolved.get("additionalProperties")
    return {
        key: typed(child, properties.get(key, other if isinstance(other, Mapping) else {}), doc)
        for key, child in node.items()
    }


# --- the spec ---------------------------------------------------------------------------


def _is_deep(node: object) -> bool:
    return _mapping(node).get("style") == _DEEP


def _form(body: object) -> Mapping[str, Any] | None:
    """The form media type of a request body that uses `deepObject`."""
    media = _mapping(_mapping(_mapping(body).get("content")).get(FORM_TYPE))
    return media if any(map(_is_deep, _mapping(media.get("encoding")).values())) else None


def _json_parameter(parameter: object) -> object:
    node = _mapping(parameter)
    if node.get("in") != "query" or not _is_deep(node) or "schema" not in node:
        return parameter
    kept = {k: node[k] for k in ("name", "in", "required", "description") if k in node}
    return {**kept, "content": {"application/json": {"schema": node["schema"]}}}


def _json_body(body: object) -> object:
    media = _form(body)
    if media is None:
        return body
    node = _mapping(body)
    content = {k: v for k, v in _mapping(node["content"]).items() if k != FORM_TYPE}
    return {**node, "content": {**content, NESTED_FORM_TYPE: {"schema": media.get("schema", {})}}}


def _json_holder(holder: object) -> object:
    """An operation or a path item, with its own parameters and body rewritten."""
    if not isinstance(holder, Mapping):
        return holder
    node = dict(_mapping(cast(object, holder)))
    if isinstance(node.get("parameters"), list):
        node["parameters"] = [_json_parameter(p) for p in _list(node["parameters"])]
    if "requestBody" in node:
        node["requestBody"] = _json_body(node["requestBody"])
    return node


def spec_for_json(doc: Mapping[str, Any]) -> dict[str, Any]:
    """`doc` asking for JSON wherever `request_as_json` decodes. `doc` is not changed."""
    paths = {
        path: {key: _json_holder(value) for key, value in _mapping(_json_holder(item)).items()}
        for path, item in _mapping(doc.get("paths")).items()
    }
    new = {**doc, "paths": paths}
    components = _mapping(doc.get("components"))
    rewritten = {
        key: {name: rewrite(value) for name, value in _mapping(components[key]).items()}
        for key, rewrite in (("parameters", _json_parameter), ("requestBodies", _json_body))
        if key in components
    }
    if rewritten:
        new["components"] = {**components, **rewritten}
    return new


# --- the request ------------------------------------------------------------------------


def _deep_parameters(
    item: Mapping[str, Any], operation: Mapping[str, Any], doc: Mapping[str, Any]
) -> dict[str, object]:
    """Name -> schema of the operation's nested query parameters."""
    found: dict[str, object] = {}
    for parameter in [*_list(item.get("parameters")), *_list(operation.get("parameters"))]:
        node = _mapping(resolve_ref(parameter, doc))
        name = node.get("name")
        if node.get("in") == "query" and isinstance(name, str):
            found.pop(name, None)  # the operation's parameter replaces the path's
            if _is_deep(node) and "schema" in node:
                found[name] = node["schema"]
    return found


def _form_value(node: Node, schema: object, encoding: object, doc: Mapping[str, Any]) -> object:
    if isinstance(node, list) and not _is_deep(encoding):
        resolved = _mapping(resolve_ref(schema, doc))
        if "array" in _types(resolved):  # `style: form`: `a=1&a=2`, or `a=1,2`
            exploded = _mapping(encoding).get("explode", True)
            values = node if exploded else node[0].split(",")
            return [typed([value], resolved.get("items", {}), doc) for value in values]
    return typed(node, schema, doc)


def request_as_json(
    doc: Mapping[str, Any],
    *,
    method: str,
    template: str | None,
    query: Sequence[tuple[str, str]],
    content_type: str,
    body: bytes | None,
) -> tuple[list[tuple[str, str]], str, bytes | None]:
    """The query pairs, content type and body to validate against `spec_for_json(doc)`.
    `template`: the spec path the request maps to, None when there is none."""
    unchanged = (list(query), content_type, body)
    if template is None:
        return unchanged
    item = _mapping(_mapping(doc.get("paths")).get(template))
    operation = _mapping(item.get(method.lower()))
    pairs = list(query)
    for name, schema in _deep_parameters(item, operation, doc).items():
        own = [(k, v) for k, v in pairs if k == name or k.startswith(f"{name}[")]
        node = nest(own).get(name)
        if node is not None:
            pairs = [p for p in pairs if p not in own]
            pairs.append((name, json.dumps(typed(node, schema, doc))))
    media = _form(resolve_ref(operation.get("requestBody"), doc))
    if media is None or body is None or content_type.split(";")[0].strip().lower() != FORM_TYPE:
        return pairs, content_type, body
    schema = _mapping(resolve_ref(media.get("schema"), doc))
    properties, encoding = _mapping(schema.get("properties")), _mapping(media.get("encoding"))
    form = nest(parse_qsl(body.decode("utf-8", errors="replace"), keep_blank_values=True))
    value = {
        name: _form_value(node, properties.get(name, {}), encoding.get(name), doc)
        for name, node in form.items()
    }
    return pairs, NESTED_FORM_TYPE, json.dumps(value).encode()
