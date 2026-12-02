"""Validation of recorded requests against the AcmePay 2026-11-01 spec."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from apimend.errors import ToolError
from apimend.models import OperationRef
from apimend.tools.contract_check import RecordedRequest, read_recordings, validate_requests

API = "https://api.acmepay.example"
AUTH = {"Authorization": "token <redacted>"}
CREATE_CHARGE = OperationRef(method="POST", path="/v1/charges")


@pytest.fixture
def spec(fixtures_dir: Path) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(
        (fixtures_dir / "acmepay" / "openapi-2026-11-01.json").read_text(encoding="utf-8")
    )
    return doc


def _post(body: dict[str, Any], *, url: str = f"{API}/v1/charges") -> RecordedRequest:
    return RecordedRequest(
        client="requests",
        method="POST",
        url=url,
        headers={**AUTH, "Content-Type": "application/json"},
        body=json.dumps(body).encode(),
        body_captured=True,
    )


def _get(url: str) -> RecordedRequest:
    return RecordedRequest(
        client="httpx", method="GET", url=url, headers=AUTH, body=None, body_captured=True
    )


def _messages(result: Any) -> str:
    return " | ".join(v.message for v in result.violations)


def test_valid_charge_passes(spec: dict[str, Any]) -> None:
    result = validate_requests(
        [_post({"amount": 2000, "currency": "usd", "payment_method": "tok_visa"})], spec
    )

    assert result.violations == []
    assert result.requests_checked == 1
    assert result.operations_seen == frozenset({CREATE_CHARGE})


def test_old_field_fails_against_new_spec(spec: dict[str, Any]) -> None:
    result = validate_requests([_post({"amount": 2000, "currency": "usd", "source": "t"})], spec)

    [violation] = result.violations
    assert (violation.method, violation.path, violation.operation) == (
        "POST",
        "/v1/charges",
        CREATE_CHARGE,
    )
    assert "Additional properties are not allowed ('source' was unexpected)" in violation.message
    assert "'payment_method' is a required property" in violation.message


def test_wrong_rename_fails(spec: dict[str, Any]) -> None:
    result = validate_requests(
        [_post({"amount": 2000, "currency": "usd", "payment_methods": "t"})], spec
    )

    assert "'payment_methods' was unexpected" in _messages(result)


def test_unknown_path_is_a_violation_with_no_operation(spec: dict[str, Any]) -> None:
    result = validate_requests([_get(f"{API}/v1/nope")], spec)

    [violation] = result.violations
    assert violation.operation is None
    assert "Path not found" in violation.message
    assert result.operations_seen == frozenset()


def test_other_hosts_are_ignored(spec: dict[str, Any]) -> None:
    result = validate_requests([_get("https://example.com/x")], spec)

    assert (result.requests_checked, result.violations) == (0, [])


def test_lookalike_host_is_ignored(spec: dict[str, Any]) -> None:
    result = validate_requests([_get("https://api.acmepay.example.evil.test/v1/charges")], spec)

    assert result.requests_checked == 0


def test_uncaptured_body_is_skipped_not_passed(spec: dict[str, Any]) -> None:
    request = _post({}).model_copy(update={"body": None, "body_captured": False})

    result = validate_requests([request], spec)

    assert (result.requests_checked, result.requests_skipped) == (0, 1)
    assert result.operations_seen == frozenset()


def test_get_and_query_params_validate(spec: dict[str, Any]) -> None:
    ok = validate_requests([_get(f"{API}/v1/charges?limit=50")], spec)
    bad = validate_requests([_get(f"{API}/v1/charges?limit=500")], spec)

    assert ok.violations == []
    assert ok.operations_seen == frozenset({OperationRef(method="GET", path="/v1/charges")})
    assert "limit" in _messages(bad)


def test_path_templates_resolve_to_their_operation(spec: dict[str, Any]) -> None:
    result = validate_requests([_get(f"{API}/v1/charges/ch_123")], spec)

    assert result.violations == []
    assert result.operations_seen == frozenset(
        {OperationRef(method="GET", path="/v1/charges/{charge_id}")}
    )


def test_read_recordings_counts_errors_and_tolerates_missing_file(tmp_path: Path) -> None:
    assert read_recordings(tmp_path / "missing.jsonl") == ([], 0)
    log = tmp_path / "requests.jsonl"
    log.write_text(
        json.dumps(
            {
                "client": "httpx",
                "method": "GET",
                "url": f"{API}/v1/charges",
                "headers": {},
                "body_b64": None,
                "body_captured": True,
            }
        )
        + "\n"
        + json.dumps({"error": "TypeError"})
        + "\nnot json\n",
        encoding="utf-8",
    )

    recordings, errors = read_recordings(log)

    assert [r.url for r in recordings] == [f"{API}/v1/charges"]
    assert errors == 2


@pytest.mark.parametrize(
    "ref", ["http://169.254.169.254/latest/meta-data", "file:///etc/passwd", "other.json#/x"]
)
def test_external_refs_are_rejected_before_any_resolution(spec: dict[str, Any], ref: str) -> None:
    hostile = json.loads(json.dumps(spec))
    hostile["components"]["schemas"]["CreateChargeRequest"] = {"$ref": ref}

    with pytest.raises(ToolError, match=r"external \$ref"):
        validate_requests([_post({"amount": 1})], hostile)
