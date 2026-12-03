from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from apimend.errors import ToolError
from apimend.models import OperationRef
from apimend.tools.openapi_spec import SpecIndex, load_spec, load_spec_document, operation_excerpt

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
