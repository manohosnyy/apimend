"""Webhook fixture payloads built from the spec (decision 6)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from apimend.errors import ToolError
from apimend.tools.webhook_fixtures import webhook_fixture


def _doc(
    schema: dict[str, Any], *, example: Any = None, components: dict[str, Any] | None = None
) -> dict[str, Any]:
    media: dict[str, Any] = {"schema": schema}
    if example is not None:
        media["example"] = example
    return {
        "openapi": "3.1.0",
        "info": {"title": "T", "version": "1"},
        "webhooks": {
            "charge.x": {
                "post": {
                    "requestBody": {"content": {"application/json": media}},
                    "responses": {"200": {"description": "ok"}},
                }
            }
        },
        "components": {"schemas": components or {}},
    }


@pytest.fixture
def acmepay(fixtures_dir: Path) -> dict[str, Any]:
    text = (fixtures_dir / "acmepay" / "openapi-2026-11-01.json").read_text(encoding="utf-8")
    return json.loads(text)


def test_fixture_from_the_acmepay_example(acmepay: dict[str, Any]) -> None:
    fixture = webhook_fixture(acmepay, "charge.succeeded")
    assert fixture["data"]["object"]["payment_method"] == "pm_card_visa"
    assert "source" not in fixture["data"]["object"]


def test_fixture_fills_properties_the_example_omits() -> None:
    schema = {
        "type": "object",
        "required": ["a"],
        "properties": {"a": {"type": "string"}, "description": {"type": "string"}},
    }
    fixture = webhook_fixture(_doc(schema, example={"a": "x"}), "charge.x")
    assert fixture["a"] == "x"
    assert "description" in fixture


def test_fixture_from_schema_only() -> None:
    schema = {
        "type": "object",
        "required": ["kind", "at", "note", "n"],
        "properties": {
            "kind": {"type": "string", "enum": ["one", "two"]},
            "at": {"type": "string", "format": "date-time"},
            "note": {"type": ["string", "null"]},
            "n": {"allOf": [{"type": "integer"}, {"minimum": 0}]},
        },
    }
    fixture = webhook_fixture(_doc(schema), "charge.x")
    assert fixture["kind"] == "one"
    assert isinstance(fixture["at"], str)
    assert "T" in fixture["at"]
    assert fixture["note"] is None or isinstance(fixture["note"], str)
    assert isinstance(fixture["n"], int)


def test_cyclic_schema_terminates() -> None:
    node = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "children": {"type": "array", "items": {"$ref": "#/components/schemas/Node"}},
            "parent": {"$ref": "#/components/schemas/Node"},
        },
    }
    doc = _doc({"$ref": "#/components/schemas/Node"}, components={"Node": node})
    fixture = webhook_fixture(doc, "charge.x")  # the cycle is cut, not followed
    assert fixture["name"] == "string"
    assert isinstance(fixture["children"], list)


def test_unsatisfiable_pattern_without_example_raises() -> None:
    schema = {
        "type": "object",
        "required": ["id"],
        "properties": {"id": {"type": "string", "pattern": "^evt_"}},
    }
    with pytest.raises(ToolError, match=r"cannot build a charge\.x payload that matches the spec"):
        webhook_fixture(_doc(schema), "charge.x")


def test_unknown_event_raises(acmepay: dict[str, Any]) -> None:
    with pytest.raises(ToolError, match=r"the spec has no webhook charge\.nope"):
        webhook_fixture(acmepay, "charge.nope")


def test_event_without_json_body_raises() -> None:
    doc = _doc({"type": "object"})
    post: dict[str, Any] = doc["webhooks"]["charge.x"]["post"]
    post["requestBody"]["content"] = {"text/plain": {}}
    with pytest.raises(ToolError, match=r"webhook charge\.x has no JSON request body"):
        webhook_fixture(doc, "charge.x")


def test_self_referential_allof_terminates() -> None:
    components = {"Node": {"allOf": [{"$ref": "#/components/schemas/Node"}]}}
    doc = _doc({"$ref": "#/components/schemas/Node"}, components=components)
    # generation drops the cyclic option; the spec itself cannot validate, so it fails closed
    with pytest.raises(ToolError):
        webhook_fixture(doc, "charge.x")


def test_mutual_composition_cycle_terminates() -> None:
    components = {
        "Node": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "oneOf": [{"$ref": "#/components/schemas/B"}],
        },
        "B": {"anyOf": [{"$ref": "#/components/schemas/Node"}]},
    }
    doc = _doc({"$ref": "#/components/schemas/Node"}, components=components)
    with pytest.raises(ToolError):
        webhook_fixture(doc, "charge.x")


def test_diamond_allof_chain_is_bounded() -> None:
    levels = 40
    components: dict[str, Any] = {
        f"A{i}": {
            "allOf": [
                {"$ref": f"#/components/schemas/A{i + 1}"},
                {"$ref": f"#/components/schemas/A{i + 1}"},
            ]
        }
        for i in range(levels)
    }
    components[f"A{levels}"] = {"type": "object", "properties": {"id": {"type": "string"}}}
    doc = _doc({"$ref": "#/components/schemas/A0"}, components=components)
    try:
        fixture = webhook_fixture(doc, "charge.x")
    except ToolError:
        return
    assert isinstance(fixture, dict)
