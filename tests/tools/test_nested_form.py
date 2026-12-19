"""Requests with nested form fields (`a[b][0]=c`), the way Stripe's spec describes them:
`style: deepObject` on objects, arrays and `anyOf`s, in form bodies and query parameters."""

from __future__ import annotations

import copy
from typing import Any
from urllib.parse import urlencode

import pytest

from apimend.models import OperationRef
from apimend.tools.contract_check import (
    RecordedRequest,
    find_missing_fields,
    find_stale_fields,
    find_stale_values,
    validate_requests,
)
from apimend.tools.nested_form import nest, typed

API = "https://api.pay.example"
FORM = "application/x-www-form-urlencoded"
DEEP = {"style": "deepObject", "explode": True}
EXPAND = {"type": "array", "items": {"type": "string", "maxLength": 20}}
LINE_ITEM = {
    "type": "object",
    "required": ["price"],
    "properties": {
        "price": {"type": "string"},
        "quantity": {"type": "integer"},
        "adjustable": {"type": "object", "properties": {"enabled": {"type": "boolean"}}},
    },
}
SESSION = {
    "type": "object",
    "additionalProperties": False,
    "required": ["mode"],
    "properties": {
        "mode": {"type": "string", "enum": ["payment", "setup"]},
        "amount": {"type": "integer"},
        "expand": EXPAND,
        "line_items": {"type": "array", "items": {"$ref": "#/components/schemas/line_item"}},
        "metadata": {
            "anyOf": [
                {"type": "object", "additionalProperties": {"type": "string"}},
                {"type": "string", "enum": [""]},
            ]
        },
        "trial_end": {
            "anyOf": [{"type": "string", "enum": ["now"]}, {"type": "integer"}],
        },
        "tax": {
            "anyOf": [
                {
                    "type": "object",
                    "required": ["rate"],
                    "properties": {"rate": {"type": "integer"}},
                },
                {
                    "type": "object",
                    "required": ["code"],
                    "properties": {"code": {"type": "string"}},
                },
            ]
        },
    },
}
SPEC: dict[str, Any] = {
    "openapi": "3.0.0",
    "info": {"title": "Pay", "version": "2"},
    "servers": [{"url": API}],
    "paths": {
        "/v1/sessions": {
            "post": {
                "requestBody": {
                    "content": {
                        FORM: {
                            "schema": SESSION,
                            "encoding": {
                                name: DEEP for name in ("expand", "line_items", "metadata", "tax")
                            },
                        }
                    }
                },
                "responses": {"200": {"description": "ok"}},
            },
            "get": {
                "parameters": [
                    {"name": "expand", "in": "query", "schema": EXPAND, **DEEP},
                    {"$ref": "#/components/parameters/created"},
                    {"name": "limit", "in": "query", "schema": {"type": "integer"}},
                ],
                "responses": {"200": {"description": "ok"}},
            },
        }
    },
    "components": {
        "schemas": {"line_item": LINE_ITEM},
        "parameters": {
            "created": {
                "name": "created",
                "in": "query",
                "schema": {
                    "anyOf": [
                        {"type": "object", "properties": {"gte": {"type": "integer"}}},
                        {"type": "integer"},
                    ]
                },
                **DEEP,
            }
        },
    },
}
CREATE = OperationRef(method="POST", path="/v1/sessions")


def _post(
    *pairs: tuple[str, str], content_type: str = FORM, body: bytes | None = None
) -> RecordedRequest:
    return RecordedRequest(
        client="requests",
        method="POST",
        url=f"{API}/v1/sessions",
        headers={"Content-Type": content_type},
        body=urlencode(pairs).encode() if body is None else body,
        body_captured=True,
    )


def _get(*pairs: tuple[str, str]) -> RecordedRequest:
    return RecordedRequest(
        client="requests",
        method="GET",
        url=f"{API}/v1/sessions?{urlencode(pairs)}",
        headers={},
        body=None,
        body_captured=True,
    )


def _messages(request: RecordedRequest, spec: dict[str, Any] = SPEC) -> list[str]:
    return [v.message for v in validate_requests([request], spec).violations]


MODE = ("mode", "payment")


@pytest.mark.parametrize(
    "pairs",
    [
        [MODE],
        [MODE, ("amount", "100"), ("expand[0]", "a"), ("expand[1]", "b")],
        [MODE, ("expand[]", "a"), ("expand[]", "b")],
        [
            MODE,
            ("line_items[0][price]", "p"),
            ("line_items[0][quantity]", "2"),
            ("line_items[1][price]", "q"),
            ("line_items[1][adjustable][enabled]", "true"),
        ],
        [MODE, ("metadata[order]", "42"), ("metadata[a.b-c]", "x")],
        [MODE, ("metadata", "")],
        [MODE, ("trial_end", "now")],
        [MODE, ("trial_end", "1700000000")],
        [MODE, ("tax[rate]", "5")],
        [MODE, ("tax[code]", "5")],
    ],
)
def test_valid_nested_forms_pass(pairs: list[tuple[str, str]]) -> None:
    assert _messages(_post(*pairs)) == []


@pytest.mark.parametrize(
    ("pairs", "expected"),
    [
        ([("amount", "1")], "'mode' is a required property"),
        ([MODE, ("amuont", "1")], "('amuont' was unexpected)"),
        ([MODE, ("gone[a]", "1")], "('gone' was unexpected)"),
        ([MODE, ("amount", "ten")], "'ten' is not of type 'integer'"),
        ([("mode", "subscribe")], "'subscribe' is not one of ['payment', 'setup']"),
        ([MODE, ("line_items[0][quantity]", "2")], "'price' is a required property"),
        (
            [MODE, ("line_items[0][price]", "p"), ("line_items[0][quantity]", "x")],
            "'x' is not of type 'integer'",
        ),
        ([MODE, ("expand[0]", "a" * 21)], "is too long"),
        # `requests` sends a plain list this way; the API wants `expand[]`.
        ([MODE, ("expand", "a")], "'a' is not of type 'array'"),
        ([MODE, ("trial_end", "later")], "is not valid under any of the given schemas"),
        # Names that don't nest are no field of the API either.
        ([MODE, ("metadata[a", "1")], "('metadata[a' was unexpected)"),
        ([MODE, ("amount", "1"), ("amount[a]", "1")], "('amount[a]' was unexpected)"),
    ],
)
def test_invalid_nested_forms_fail(pairs: list[tuple[str, str]], expected: str) -> None:
    [message] = _messages(_post(*pairs))
    assert expected in message


def test_an_empty_form_still_needs_the_required_fields() -> None:
    [message] = _messages(_post(body=b""))
    assert "'mode' is a required property" in message


def test_another_content_type_is_still_refused() -> None:
    [message] = _messages(_post(content_type="application/json", body=b'{"mode": "payment"}'))
    assert "application/json" in message
    assert FORM in message
    assert "apimend" not in message


@pytest.mark.parametrize(
    "pairs",
    [
        [("limit", "3")],
        [("expand[0]", "data.customer"), ("limit", "3")],
        [("expand[]", "a"), ("expand[]", "b")],
        [("created", "1700000000")],
        [("created[gte]", "1700000000")],
    ],
)
def test_valid_nested_query_parameters_pass(pairs: list[tuple[str, str]]) -> None:
    assert _messages(_get(*pairs)) == []


@pytest.mark.parametrize(
    "pairs",
    [
        [("limit", "x")],
        [("created[gte]", "yesterday")],
        [("expand", "data")],
        [("expand[0]", "a" * 21)],
    ],
)
def test_invalid_nested_query_parameters_fail(pairs: list[tuple[str, str]]) -> None:
    [message] = _messages(_get(*pairs))
    assert message.startswith("query parameter ")


def test_the_spec_is_not_changed() -> None:
    before = copy.deepcopy(SPEC)
    validate_requests([_post(MODE), _get(("expand[0]", "a"))], SPEC)
    assert before == SPEC


def test_transform_checks_see_nested_form_fields() -> None:
    request = _post(MODE, ("tax[rate]", "5"))
    common: dict[str, Any] = {"operation": CREATE, "location": "request.body"}

    assert find_missing_fields([request], SPEC, pointer="/tax/rate", **common) == []
    assert len(find_missing_fields([request], SPEC, pointer="/tax/code", **common)) == 1
    assert len(find_stale_fields([request], SPEC, pointer="/tax", replacement=None, **common)) == 1
    [stale] = find_stale_values([request], SPEC, pointer="/tax/rate", mapping={"5": "6"}, **common)
    assert "/tax/rate" in stale.message


def test_nest_bounds_hostile_names() -> None:
    deep = "a" + "[b]" * 5000
    assert nest([(deep, "1")]) == {deep: ["1"]}
    assert nest([("a[999999999999]", "1")]) == {"a": {"999999999999": ["1"]}}


def test_a_schema_that_refers_to_itself_ends() -> None:
    spec = copy.deepcopy(SPEC)
    loop = {"anyOf": [{"$ref": "#/components/schemas/loop"}, {"type": "integer"}]}
    spec["components"]["schemas"]["loop"] = loop
    assert typed(["7"], loop, spec) == 7
