"""The hand-written AcmePay specs are valid OpenAPI 3.1 and encode the 2026-11-01 release
described in docs/manifest-spec.md §5. Later slices (scan, contract check, webhooks,
auth) depend on these exact differences, so they are pinned here."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from openapi_spec_validator import validate

OLD, NEW = "2026-05-01", "2026-11-01"

Spec = dict[str, Any]


def _load(fixtures_dir: Path, release: str) -> Spec:
    path = fixtures_dir / "acmepay" / f"openapi-{release}.json"
    spec: Spec = json.loads(path.read_text(encoding="utf-8"))
    return spec


@pytest.fixture
def old(fixtures_dir: Path) -> Spec:
    return _load(fixtures_dir, OLD)


@pytest.fixture
def new(fixtures_dir: Path) -> Spec:
    return _load(fixtures_dir, NEW)


def _schema(spec: Spec, name: str) -> Spec:
    schema: Spec = spec["components"]["schemas"][name]
    return schema


def _operations(spec: Spec) -> dict[str, str]:
    """operationId -> 'METHOD /path'."""
    return {
        op["operationId"]: f"{method.upper()} {path}"
        for path, item in spec["paths"].items()
        for method, op in item.items()
        if isinstance(op, dict) and "operationId" in op
    }


def _param(spec: Spec, method: str, path: str, name: str) -> Spec:
    params: list[Spec] = spec["paths"][path][method]["parameters"]
    resolved: list[Spec] = []
    for p in params:
        if "$ref" in p:
            p = spec["components"]["parameters"][p["$ref"].rsplit("/", 1)[-1]]
        resolved.append(p)
    return next(p for p in resolved if p["name"] == name)


@pytest.mark.parametrize("release", [OLD, NEW])
def test_spec_is_valid_openapi_3_1(fixtures_dir: Path, release: str) -> None:
    spec = _load(fixtures_dir, release)
    assert spec["openapi"].startswith("3.1")
    assert spec["info"]["version"] == release
    validate(spec)


def test_both_releases_expose_the_same_operations(old: Spec, new: Spec) -> None:
    assert (
        _operations(old)
        == _operations(new)
        == {
            "CreateCharge": "POST /v1/charges",
            "ListCharges": "GET /v1/charges",
            "RetrieveCharge": "GET /v1/charges/{charge_id}",
            "CreateRefund": "POST /v1/refunds",
            "CreatePaymentMethod": "POST /v1/payment_methods",
        }
    )


def test_charge_creation_renames_source_to_payment_method(old: Spec, new: Spec) -> None:
    before, after = _schema(old, "CreateChargeRequest"), _schema(new, "CreateChargeRequest")
    assert "source" in before["required"]
    assert "payment_method" not in before["properties"]
    assert "payment_method" in after["required"]
    assert "source" not in after["properties"]
    # No id-prefix pattern: a pure rename (still sending a card token) must stay
    # contract-valid so S2's deterministic fix can pass; the token exchange is guidance.
    assert "pattern" not in after["properties"]["payment_method"]
    # Strict request bodies: a stale or misspelled field fails contract validation.
    assert before["additionalProperties"] is False
    assert after["additionalProperties"] is False


def test_charge_object_and_webhook_payload_rename_source(old: Spec, new: Spec) -> None:
    assert "source" in _schema(old, "Charge")["properties"]
    assert "payment_method" in _schema(new, "Charge")["properties"]
    assert "source" not in _schema(new, "Charge")["properties"]
    for spec in (old, new):
        assert "charge.succeeded" in spec["webhooks"]


def test_list_charges_default_limit_changes_from_10_to_100(old: Spec, new: Spec) -> None:
    assert _param(old, "get", "/v1/charges", "limit")["schema"]["default"] == 10
    assert _param(new, "get", "/v1/charges", "limit")["schema"]["default"] == 100


def test_new_release_adds_card_velocity_exceeded_error_code(old: Spec, new: Spec) -> None:
    code = "card_velocity_exceeded"
    assert code not in _schema(old, "Error")["properties"]["error"]["properties"]["code"]["enum"]
    assert code in _schema(new, "Error")["properties"]["error"]["properties"]["code"]["enum"]


def test_new_release_adds_optional_idempotency_key(old: Spec, new: Spec) -> None:
    with pytest.raises(StopIteration):
        _param(old, "post", "/v1/charges", "Idempotency-Key")
    header = _param(new, "post", "/v1/charges", "Idempotency-Key")
    assert header["in"] == "header"
    assert header.get("required", False) is False


def test_auth_moves_from_token_scheme_to_bearer(old: Spec, new: Spec) -> None:
    assert old["security"] == [{"tokenAuth": []}]
    assert {"bearerAuth": []} in new["security"]
    assert new["components"]["securitySchemes"]["bearerAuth"] == {
        "type": "http",
        "scheme": "bearer",
    }
    assert new["components"]["securitySchemes"]["tokenAuth"]["x-deprecated"] is True


def test_version_header_defaults_to_the_release(old: Spec, new: Spec) -> None:
    for spec, release in ((old, OLD), (new, NEW)):
        header = spec["components"]["parameters"]["AcmeVersion"]
        assert header["name"] == "Acme-Version"
        assert header["schema"]["default"] == release


@pytest.mark.parametrize("release", [OLD, NEW])
def test_webhooks_do_not_inherit_api_key_security(fixtures_dir: Path, release: str) -> None:
    """Providers never send the consumer's API key with a webhook."""
    spec = _load(fixtures_dir, release)
    for item in spec["webhooks"].values():
        for operation in item.values():
            assert operation["security"] == []
