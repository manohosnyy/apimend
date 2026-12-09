from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from apimend.errors import ToolError
from apimend.models import AnyOperation, Location, OperationRef, SdkRef, WebhookRef
from apimend.tools.openapi_spec import (
    SpecIndex,
    load_spec,
    load_spec_document,
    normalize_pointer,
    operation_excerpt,
    request_fields,
    webhook_operation,
    webhook_payload_fields,
)

DOC: dict[str, Any] = {
    "servers": [{"url": "/api"}, {"url": "https://x.example/"}],
    "paths": {"/a": {"parameters": [], "summary": "A", "get": {}}},
}


def _op(method: str, path: str) -> OperationRef:
    return OperationRef(method=method, path=path)


def test_index_of_the_old_acmepay_spec(fixtures_dir: Path) -> None:
    index = load_spec(fixtures_dir / "acmepay" / "openapi-2026-05-01.json")

    assert index.servers == ("https://api.acmepay.example",)
    assert index.operations == {
        _op("POST", "/v1/charges"),
        _op("GET", "/v1/charges"),
        _op("GET", "/v1/charges/{charge_id}"),
        _op("POST", "/v1/refunds"),
        _op("POST", "/v1/payment_methods"),
    }
    assert index.paths == {
        "/v1/charges",
        "/v1/charges/{charge_id}",
        "/v1/refunds",
        "/v1/payment_methods",
    }


def test_from_document_ignores_non_method_keys_and_relative_servers() -> None:
    index = SpecIndex.from_document(DOC)

    assert index.servers == ("https://x.example",)
    assert index.operations == {_op("GET", "/a")}


@pytest.mark.parametrize("suffix", [".yaml", ".yml"])
def test_load_spec_reads_yaml(tmp_path: Path, suffix: str) -> None:
    path = tmp_path / f"spec{suffix}"
    path.write_text(yaml.safe_dump(DOC), encoding="utf-8")

    assert load_spec(path) == SpecIndex.from_document(DOC)


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("missing.json", None),
        ("broken.json", "{not json"),
        ("nopaths.json", json.dumps({"openapi": "3.1.0"})),
        ("list.yaml", "- a\n- b\n"),
    ],
)
def test_load_spec_errors_name_the_file(tmp_path: Path, name: str, content: str | None) -> None:
    path = tmp_path / name
    if content is not None:
        path.write_text(content, encoding="utf-8")

    with pytest.raises(ToolError, match=name):
        load_spec(path)


def test_server_urls_with_variables_are_dropped() -> None:
    doc: dict[str, Any] = {
        "servers": [{"url": "https://{region}.api.example"}, {"url": "https://api.example"}],
        "paths": {},
    }

    assert SpecIndex.from_document(doc).servers == ("https://api.example",)


def test_load_spec_document_returns_the_mapping(fixtures_dir: Path) -> None:
    from apimend.tools.openapi_spec import load_spec_document

    doc = load_spec_document(fixtures_dir / "acmepay" / "openapi-2026-11-01.json")

    assert doc["info"]["version"] == "2026-11-01"
    assert "/v1/charges" in doc["paths"]


def test_operation_excerpt_inlines_refs_and_truncates(fixtures_dir: Path) -> None:
    doc = load_spec_document(fixtures_dir / "acmepay" / "openapi-2027-03-01.json")
    refunds = OperationRef(method="POST", path="/v1/refunds")

    excerpt = operation_excerpt(doc, refunds)
    short = operation_excerpt(doc, refunds, limit=50)

    assert '"reason"' in excerpt
    assert "$ref" not in excerpt
    assert "Acme-Version" in excerpt
    assert len(short) == 50
    assert short.endswith("…")
    assert operation_excerpt(doc, OperationRef(method="GET", path="/nope")) == ""


def test_operation_excerpt_stops_expanding_fanned_out_refs() -> None:
    fan = 40
    schemas = {
        f"s{d}": {"type": "array", "items": [{"$ref": f"#/components/schemas/s{d + 1}"}] * fan}
        for d in range(4)
    }
    schemas["s4"] = {"type": "string"}
    doc: dict[str, Any] = {
        "paths": {
            "/x": {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {"schema": {"$ref": "#/components/schemas/s0"}}
                        }
                    }
                }
            }
        },
        "components": {"schemas": schemas},
    }

    started = time.perf_counter()
    excerpt = operation_excerpt(doc, OperationRef(method="POST", path="/x"))

    assert time.perf_counter() - started < 1.0
    assert len(excerpt) <= 4000


# --- request_fields / normalize_pointer --------------------------------------------


def test_body_fields_follow_the_rename(fixtures_dir: Path) -> None:
    old = load_spec_document(fixtures_dir / "acmepay" / "openapi-2026-05-01.json")
    new = load_spec_document(fixtures_dir / "acmepay" / "openapi-2026-11-01.json")
    create = _op("POST", "/v1/charges")

    old_fields = request_fields(old, create, "request.body")
    new_fields = request_fields(new, create, "request.body")

    assert old_fields is not None
    assert "/source" in old_fields
    assert new_fields is not None
    assert "/payment_method" in new_fields
    assert "/source" not in new_fields


_FORM_DOC: dict[str, Any] = {
    "paths": {
        "/v1/things": {
            "post": {
                "requestBody": {
                    "content": {
                        "application/x-www-form-urlencoded": {
                            "schema": {
                                "allOf": [
                                    {"$ref": "#/components/schemas/Base"},
                                    {"properties": {"extra": {"type": "string"}}},
                                ]
                            }
                        }
                    }
                }
            }
        }
    },
    "components": {
        "schemas": {
            "Base": {
                "type": "object",
                "properties": {
                    "base_field": {"type": "string"},
                    "card": {
                        "type": "object",
                        "properties": {"number": {"type": "string"}},
                    },
                    "items": {
                        "type": "array",
                        "items": {"properties": {"hidden": {"type": "string"}}},
                    },
                },
            }
        }
    },
}


def test_form_body_allof_and_ref() -> None:
    fields = request_fields(_FORM_DOC, _op("POST", "/v1/things"), "request.body")

    assert fields == {"/base_field", "/card", "/card/number", "/items", "/extra"}


_PARAM_DOC: dict[str, Any] = {
    "paths": {
        "/v1/charges/{charge_id}": {
            "parameters": [{"name": "charge_id", "in": "path"}],
            "get": {
                "parameters": [
                    {"name": "limit", "in": "query"},
                    {"$ref": "#/components/parameters/Version"},
                ]
            },
        }
    },
    "components": {"parameters": {"Version": {"name": "Acme-Version", "in": "header"}}},
}


def test_parameters_by_location() -> None:
    op = _op("GET", "/v1/charges/{charge_id}")

    assert request_fields(_PARAM_DOC, op, "request.query") == {"/limit"}
    assert request_fields(_PARAM_DOC, op, "request.header") == {"/acme-version"}
    assert request_fields(_PARAM_DOC, op, "request.path") == {"/charge_id"}
    assert request_fields(_PARAM_DOC, op, "response.body") == frozenset()


def test_missing_operation_is_none() -> None:
    assert request_fields(_PARAM_DOC, _op("POST", "/nope"), "request.body") is None
    assert (
        request_fields(_PARAM_DOC, _op("POST", "/v1/charges/{charge_id}"), "request.body") is None
    )


def test_ref_cycle_terminates() -> None:
    doc: dict[str, Any] = {
        "paths": {
            "/n": {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {"schema": {"$ref": "#/components/schemas/Node"}}
                        }
                    }
                }
            }
        },
        "components": {
            "schemas": {
                "Node": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "child": {"$ref": "#/components/schemas/Node"},
                    },
                }
            }
        },
    }

    fields = request_fields(doc, _op("POST", "/n"), "request.body")

    assert fields == {"/name", "/child"}


@pytest.mark.parametrize(
    ("pointer", "location", "expected"),
    [
        ("limit", "request.query", "/limit"),
        ("/limit", "request.query", "/limit"),
        ("Idempotency-Key", "request.header", "/idempotency-key"),
        ("/Source", "request.body", "/Source"),
        ("", "request.path", ""),
    ],
)
def test_normalize_pointer(pointer: str, location: Location, expected: str) -> None:
    assert normalize_pointer(pointer, location) == expected


def test_field_walk_is_capped_by_the_node_budget() -> None:
    wide = {f"f{i}": {"type": "string"} for i in range(6_000)}
    doc: dict[str, Any] = {
        "paths": {
            "/w": {
                "post": {
                    "requestBody": {
                        "content": {"application/json": {"schema": {"properties": wide}}}
                    }
                }
            }
        }
    }

    fields = request_fields(doc, _op("POST", "/w"), "request.body")

    assert fields is not None
    assert len(fields) <= 5_000


def test_spec_index_lists_webhooks(fixtures_dir: Path) -> None:
    doc = json.loads((fixtures_dir / "acmepay" / "openapi-2026-11-01.json").read_text())
    assert SpecIndex.from_document(doc).webhooks == frozenset({"charge.succeeded"})
    assert SpecIndex.from_document({"paths": {}}).webhooks is None


def test_spec_index_lists_only_webhooks_with_an_operation() -> None:
    post = {"post": {"responses": {"200": {"description": "ok"}}}}
    doc = {"paths": {}, "webhooks": {"charge.succeeded": {"summary": "s"}, "charge.failed": post}}

    assert SpecIndex.from_document(doc).webhooks == frozenset({"charge.failed"})
    assert SpecIndex.from_document({"paths": {}, "webhooks": {}}).webhooks == frozenset()


def test_webhook_path_item_with_non_string_keys() -> None:
    # YAML turns `200:` or `on:` style keys into ints and bools.
    post = {"responses": {"200": {"description": "ok"}}}
    doc: dict[str, Any] = {
        "paths": {},
        "webhooks": {"charge.succeeded": {200: "x", True: "y", "post": post}, "x": {1: {}}},
    }

    assert webhook_operation(doc, "charge.succeeded") == post
    assert webhook_operation(doc, "x") is None
    assert SpecIndex.from_document(doc).webhooks == frozenset({"charge.succeeded"})


def test_webhook_payload_fields(fixtures_dir: Path) -> None:
    old = json.loads((fixtures_dir / "acmepay" / "openapi-2026-05-01.json").read_text())
    new = json.loads((fixtures_dir / "acmepay" / "openapi-2026-11-01.json").read_text())
    old_fields = webhook_payload_fields(old, "charge.succeeded")
    new_fields = webhook_payload_fields(new, "charge.succeeded")
    assert old_fields is not None
    assert new_fields is not None
    assert "/data/object/source" in old_fields
    assert "/data/object/payment_method" not in old_fields
    assert "/data/object/payment_method" in new_fields
    assert "/data/object/source" not in new_fields
    assert webhook_payload_fields(new, "nope.never") is None


def test_operation_excerpt_for_a_webhook(fixtures_dir: Path) -> None:
    new = json.loads((fixtures_dir / "acmepay" / "openapi-2026-11-01.json").read_text())
    assert "payment_method" in operation_excerpt(new, WebhookRef(event="charge.succeeded"))
    assert operation_excerpt(new, WebhookRef(event="nope")) == ""


def test_operation_excerpt_for_any_operation_shows_security_schemes() -> None:
    doc: dict[str, Any] = {
        "components": {"securitySchemes": {"key": {"type": "http", "scheme": "bearer"}}},
        "security": [{"key": []}],
        "paths": {"/a": {"get": {}}},
    }

    excerpt = json.loads(operation_excerpt(doc, AnyOperation()))

    assert excerpt == {
        "securitySchemes": {"key": {"type": "http", "scheme": "bearer"}},
        "security": [{"key": []}],
    }
    assert operation_excerpt({"paths": {}}, AnyOperation()) == ""
    assert len(operation_excerpt(doc, AnyOperation(), limit=20)) <= 20


def test_operation_excerpt_for_sdk_ref_is_empty() -> None:
    doc: dict[str, Any] = {
        "components": {"securitySchemes": {"key": {"type": "http", "scheme": "bearer"}}},
        "paths": {"/a": {"get": {}}},
    }

    assert operation_excerpt(doc, SdkRef(symbols=("acmepay.Charge.create",))) == ""
