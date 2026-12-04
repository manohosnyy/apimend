"""Webhook fixture payloads built from the spec, for the `webhooks` check.

A payload with every declared property, overlaid with the media type's example. The
generated payload names its event in a top-level string `type`/`event_type`, so a
branch handler's body runs on it. The first candidate that openapi-core's
`validate_webhook_request` accepts wins. Only the body is validated: the webhook's
security and parameters (a signature header, say) are the receiver's to check, not
part of the payload, so they are dropped from the copy the validator sees.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

from openapi_core.datatypes import RequestParameters
from werkzeug.datastructures import Headers, ImmutableMultiDict

from apimend.errors import ToolError
from apimend.tools.contract_check import check_spec, error_message
from apimend.tools.openapi_spec import HTTP_METHODS, resolve_ref, webhook_operation

_MAX_DEPTH = 8
_MAX_NODES = 2_000
_CUT = object()  # a schema cut by the depth, node or cycle limit
_EVENT_KEYS = ("type", "event_type")  # the resolver's type keys


@dataclass
class _WebhookRequest:
    """Satisfies `openapi_core.protocols.WebhookRequest`."""

    name: str
    method: str
    body: bytes | None
    content_type: str
    parameters: RequestParameters


def _json_media(document: Mapping[str, Any], event: str) -> Mapping[str, Any]:
    op = webhook_operation(document, event)
    if op is None:
        raise ToolError(f"the spec has no webhook {event}")
    body = resolve_ref(op.get("requestBody"), document)
    content = cast(Mapping[str, Any], body).get("content") if isinstance(body, Mapping) else None
    if isinstance(content, Mapping):
        for media_type, media in cast(Mapping[str, Any], content).items():
            if "json" in str(media_type).lower() and isinstance(media, Mapping):
                return cast(Mapping[str, Any], media)
    raise ToolError(f"webhook {event} has no JSON request body")


def _merge(parts: list[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for part in parts:
        for key, value in part.items():
            if key == "properties" and isinstance(value, Mapping):
                merged = cast(dict[str, Any], out.setdefault("properties", {}))
                merged.update(cast(Mapping[str, Any], value))
            elif key == "required" and isinstance(value, list):
                req = cast(list[Any], out.setdefault("required", []))
                req.extend(cast(list[Any], value))
            elif key != "allOf":
                out[key] = value
    return out


class _Generator:
    def __init__(self, document: Mapping[str, Any]) -> None:
        self._document = document
        self._nodes = 0

    def generate(self, schema: object, depth: int = 0, refs: frozenset[str] = frozenset()) -> Any:
        self._nodes += 1
        if depth > _MAX_DEPTH or self._nodes > _MAX_NODES or not isinstance(schema, Mapping):
            return _CUT
        node = cast(Mapping[str, Any], schema)
        ref = node.get("$ref")
        if isinstance(ref, str):
            if ref in refs:
                return _CUT
            target = resolve_ref(node, self._document)
            return self.generate(target, depth + 1, refs | {ref})
        node = self._flatten(node, refs)
        if "const" in node:
            return copy.deepcopy(node["const"])
        enum = node.get("enum")
        if isinstance(enum, list) and enum:
            return cast(list[Any], enum)[0]
        for key in ("example", "default"):
            if key in node:
                return copy.deepcopy(node[key])
        return self._typed(node, depth, refs)

    def _flatten(self, node: Mapping[str, Any], refs: frozenset[str]) -> Mapping[str, Any]:
        """Merge `allOf` (all) and `oneOf`/`anyOf` (first) options into `node`.

        Each hop is counted against the node budget and a ref already on the path is
        dropped, so composition cycles and diamond chains terminate.
        """
        self._nodes += 1
        if self._nodes > _MAX_NODES:
            raise ToolError("cannot build a webhook payload: schema is too large or cyclic")
        parts: list[Mapping[str, Any]] = [node]
        for key in ("allOf", "oneOf", "anyOf"):
            options = node.get(key)
            if not isinstance(options, list) or not options:
                continue
            chosen = cast(list[Any], options) if key == "allOf" else [cast(list[Any], options)[0]]
            for option in chosen:
                inner = refs
                if isinstance(option, Mapping):
                    ref = cast(Mapping[str, Any], option).get("$ref")
                    if isinstance(ref, str):
                        if ref in refs or len(refs) > _MAX_DEPTH * 4:
                            continue  # a cyclic or too deep option is dropped
                        inner = refs | {ref}
                resolved = resolve_ref(cast(Mapping[str, Any], option), self._document)
                if isinstance(resolved, Mapping):
                    parts.append(self._flatten(cast(Mapping[str, Any], resolved), inner))
        return _merge(parts) if len(parts) > 1 else node

    def _typed(self, node: Mapping[str, Any], depth: int, refs: frozenset[str]) -> Any:
        declared = node.get("type")
        kinds = [declared] if isinstance(declared, str) else cast(list[Any], declared or [])
        kind = next((k for k in kinds if k != "null"), "null" if kinds else None)
        if kind is None:
            kind = "object" if "properties" in node else "string"
        if kind == "object":
            props = node.get("properties")
            out: dict[str, Any] = {}
            if isinstance(props, Mapping):
                for name, sub in cast(Mapping[str, Any], props).items():
                    value = self.generate(sub, depth + 1, refs)
                    if value is not _CUT:
                        out[str(name)] = value
            return out
        if kind == "array":
            item = self.generate(node.get("items"), depth + 1, refs)
            return [] if item is _CUT else [item]
        if kind == "string":
            return _string(node.get("format"))
        if kind in ("integer", "number"):
            minimum = node.get("minimum")
            return minimum if isinstance(minimum, int | float) else 0
        if kind == "boolean":
            return False
        return None


def _string(fmt: object) -> str:
    return {
        "date-time": "2026-01-01T00:00:00Z",
        "date": "2026-01-01",
        "email": "user@example.com",
        "uri": "https://example.com",
        "uuid": "00000000-0000-0000-0000-000000000000",
    }.get(str(fmt), "string")


def _overlay(base: object, example: object) -> object:
    """`example` over `base`: generated keys the example omits are kept."""
    if isinstance(base, dict) and isinstance(example, dict):
        merged = dict(cast(dict[str, Any], base))
        for key, value in cast(dict[str, Any], example).items():
            merged[key] = _overlay(merged.get(key), value) if key in merged else value
        return merged
    return example


def _example(media: Mapping[str, Any]) -> object:
    if "example" in media:
        return media["example"]
    examples = media.get("examples")
    if isinstance(examples, Mapping):
        for entry in cast(Mapping[str, Any], examples).values():
            if isinstance(entry, Mapping) and "value" in entry:
                return cast(Mapping[str, Any], entry)["value"]
    return None


def _named(generated: object, event: str) -> object:
    """`generated` with its top-level string `type`/`event_type` set to `event`."""
    if not isinstance(generated, dict):
        return generated
    named = dict(cast(dict[str, Any], generated))
    for key in _EVENT_KEYS:
        if isinstance(named.get(key), str):
            named[key] = event
    return named


def _body_only(document: Mapping[str, Any], event: str) -> dict[str, Any]:
    """A shallow copy of `document` in which webhook `event` (its path item inlined)
    has no parameters and every operation `security: []`, so validating a request to
    it checks the body alone. `document` itself is not changed."""
    doc = dict(document)
    raw_hooks = doc.get("webhooks")
    if not isinstance(raw_hooks, Mapping):
        return doc
    hooks = cast(Mapping[str, Any], raw_hooks)
    item = resolve_ref(hooks.get(event), document)
    if not isinstance(item, Mapping):
        return doc
    inlined: dict[Any, Any] = {}
    for key, value in cast(Mapping[Any, Any], item).items():
        if key == "parameters":
            continue
        if isinstance(key, str) and key.lower() in HTTP_METHODS and isinstance(value, Mapping):
            operation: dict[str, Any] = dict(cast(Mapping[str, Any], value))
            operation.pop("parameters", None)
            operation["security"] = []
            value = operation
        inlined[key] = value
    doc["webhooks"] = {**hooks, event: inlined}
    return doc


def webhook_fixture(document: Mapping[str, Any], event: str) -> dict[str, Any]:
    """A payload for webhook `event` that the spec's own schema accepts."""
    media = _json_media(document, event)
    raw: object = _Generator(document).generate(media.get("schema"))
    generated: object = {} if raw is _CUT else raw
    example = _example(media)
    candidates: list[object] = []
    if example is not None:
        candidates.append(_overlay(generated, example))
        candidates.append(example)
    named = _named(generated, event)
    candidates.append(named)
    if named != generated:  # a spec that refuses the event name as its type
        candidates.append(generated)

    try:
        api = check_spec(_body_only(document, event))
    except RecursionError as exc:  # a cyclic composition the spec validator cannot walk
        raise ToolError(f"cannot build a {event} payload: the schema is cyclic") from exc
    last = ""
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        request = _WebhookRequest(
            name=event,
            method="post",
            body=json.dumps(candidate).encode("utf-8"),
            content_type="application/json",
            parameters=RequestParameters(
                query=ImmutableMultiDict(),
                header=Headers(),
                cookie=ImmutableMultiDict(),
                path={},
            ),
        )
        try:
            api.validate_webhook_request(request)
        except Exception as exc:
            last = error_message(exc)
            continue
        return cast(dict[str, Any], candidate)
    raise ToolError(f"cannot build a {event} payload that matches the spec: {last}")
