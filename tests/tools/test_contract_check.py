"""Validation of recorded requests against the AcmePay 2026-11-01 spec."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from apimend.errors import ToolError
from apimend.models import AnyOperation, OperationRef
from apimend.tools.contract_check import (
    RecordedRequest,
    _requests_to,  # pyright: ignore[reportPrivateUsage]
    find_missing_fields,
    find_missing_header,
    find_stale_auth,
    find_stale_fields,
    find_stale_header,
    find_stale_operations,
    find_stale_values,
    read_recordings,
    validate_requests,
)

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


@pytest.mark.parametrize(
    ("schema", "match"),
    [
        # `$id` moves the base URI, so the in-document "#" resolves to the named file.
        ({"$id": "file:///etc/passwd", "properties": {"x": {"$ref": "#"}}}, r"\$id"),
        ({"properties": {"x": {"$id": "other.json"}}}, r"\$id"),
        ({"properties": {"x": {"$dynamicRef": "file:///etc/passwd"}}}, r"external \$dynamicRef"),
        ({"properties": {"x": {"$recursiveRef": "http://example.com/s"}}}, r"\$recursiveRef"),
    ],
)
def test_base_uri_and_dynamic_refs_cannot_reach_outside_the_spec(
    spec: dict[str, Any], schema: dict[str, Any], match: str
) -> None:
    hostile = json.loads(json.dumps(spec))
    hostile["components"]["schemas"]["CreateChargeRequest"] = schema

    with pytest.raises(ToolError, match=match):
        validate_requests([_post({"amount": 1})], hostile)


def _discriminated(target: str) -> dict[str, Any]:
    """A schema whose discriminator maps `kind: "evil"` to `target`, which the validator
    resolves as a `$ref` (openapi-schema-validator's `handle_discriminator`)."""
    return {
        "oneOf": [{"$ref": "#/components/schemas/Charge"}],
        "discriminator": {"propertyName": "kind", "mapping": {"evil": target}},
    }


@pytest.mark.parametrize("target", ["file:///etc/passwd", "http://169.254.169.254/x", "o.json"])
def test_external_discriminator_mappings_are_rejected(spec: dict[str, Any], target: str) -> None:
    hostile = json.loads(json.dumps(spec))
    hostile["components"]["schemas"]["CreateChargeRequest"] = _discriminated(target)

    with pytest.raises(ToolError, match=r"external discriminator mapping"):
        validate_requests([_post({"kind": "evil"})], hostile)


def test_resolver_never_reads_outside_the_spec_even_past_the_denylist(
    spec: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defense in depth: a reference keyword the denylist misses still cannot load a file."""
    leak = tmp_path / "leak.json"
    leak.write_text(json.dumps({"type": "object", "required": ["leaked_marker"]}))
    hostile = json.loads(json.dumps(spec))
    hostile["components"]["schemas"]["CreateChargeRequest"] = _discriminated(leak.as_uri())

    def skip_denylist(doc: object) -> None:
        return None

    monkeypatch.setattr("apimend.tools.contract_check._reject_external_refs", skip_denylist)

    result = validate_requests([_post({"kind": "evil"})], hostile)

    assert result.violations, "an unresolvable reference must not pass"
    assert "leaked_marker" not in _messages(result)


def test_check_spec_turns_an_invalid_spec_into_a_tool_error() -> None:
    from apimend.tools.contract_check import check_spec

    with pytest.raises(ToolError, match="not a valid OpenAPI document"):
        check_spec({"openapi": "3.1.0", "info": {"title": "x"}, "paths": {}})


def _lenient(spec: dict[str, Any]) -> dict[str, Any]:
    schema = spec["components"]["schemas"]["CreateChargeRequest"]
    schema.pop("additionalProperties", None)
    return spec


def test_stale_field_is_reported_even_when_the_spec_allows_it(spec: dict[str, Any]) -> None:
    from apimend.tools.contract_check import find_stale_fields

    both = {"amount": 1, "currency": "usd", "payment_method": "pm_1", "source": "tok_1"}
    lenient = _lenient(spec)
    recordings = [_post(both), _post({"amount": 1, "currency": "usd", "payment_method": "pm"})]

    assert validate_requests(recordings, lenient).violations == []
    stale = find_stale_fields(
        recordings,
        lenient,
        operation=CREATE_CHARGE,
        location="request.body",
        pointer="/source",
        replacement="/payment_method",
    )

    assert [(v.method, v.path, v.operation) for v in stale] == [
        ("POST", "/v1/charges", CREATE_CHARGE)
    ]
    assert "still sends /source" in stale[0].message
    assert "/payment_method" in stale[0].message


def test_stale_query_parameter_is_reported(spec: dict[str, Any]) -> None:
    from apimend.tools.contract_check import find_stale_fields

    listing = OperationRef(method="GET", path="/v1/charges")
    stale = find_stale_fields(
        [_get(f"{API}/v1/charges?limit=3"), _get(f"{API}/v1/charges?count=3")],
        spec,
        operation=listing,
        location="request.query",
        pointer="/count",
        replacement="/limit",
    )

    assert len(stale) == 1


def test_site_reached_matches_frames_inside_the_call_span() -> None:
    from apimend.tools.contract_check import site_reached

    request = _post({"amount": 1}).model_copy(update={"frames": [("app/pay.py", 12)]})

    assert site_reached([request], "app/pay.py", 10, 14)
    assert not site_reached([request], "app/pay.py", 13, 14)
    assert not site_reached([request], "app/other.py", 10, 14)


REFUNDS = OperationRef(method="POST", path="/v1/refunds")
V1 = OperationRef(method="GET", path="/v1/charges/{charge_id}")


@pytest.fixture
def spec_2027(fixtures_dir: Path) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(
        (fixtures_dir / "acmepay" / "openapi-2027-03-01.json").read_text(encoding="utf-8")
    )
    return doc


def test_missing_required_field_is_a_violation(spec_2027: dict[str, Any]) -> None:
    sent = [
        _post({"charge": "ch_1"}, url=f"{API}/v1/refunds"),
        _post({"charge": "ch_1", "reason": "duplicate"}, url=f"{API}/v1/refunds"),
    ]

    [violation] = find_missing_fields(
        sent, spec_2027, operation=REFUNDS, location="request.body", pointer="/reason"
    )

    assert violation.operation == REFUNDS
    assert violation.message == "does not send /reason, which this migration requires"


def test_stale_operation_is_a_violation_even_when_removed_from_to_spec(
    spec: dict[str, Any],
) -> None:
    sent = [_get(f"{API}/v1/charges/ch_1"), _get(f"{API}/v2/charges/ch_1")]

    [violation] = find_stale_operations(
        sent,
        spec,
        from_operation=V1,
        to_operation=OperationRef(method="GET", path="/v2/charges/{charge_id}"),
    )

    assert violation.path == "/v1/charges/ch_1"
    assert "GET /v2/charges/{charge_id}" in violation.message


def test_stale_version_header_is_a_violation(spec: dict[str, Any]) -> None:
    old = _post({"amount": 1, "currency": "usd", "payment_method": "pm_1"})
    old = old.model_copy(update={"headers": {**old.headers, "acme-version": "2026-05-01"}})
    new = old.model_copy(update={"headers": {**old.headers, "acme-version": "2026-11-01"}})

    [violation] = find_stale_header(
        [old, new],
        spec,
        operation=CREATE_CHARGE,
        header="Acme-Version",
        from_values={"2026-05-01"},
    )

    assert "Acme-Version" in violation.message


def test_a_stale_version_header_is_named_by_the_version_sent(spec: dict[str, Any]) -> None:
    sent = [
        _get(f"{API}/v1/charges/ch_1").model_copy(update={"headers": {"Acme-Version": version}})
        for version in ("2026-03-01", "2026-05-01", "2026-11-01")
    ]

    found = find_stale_header(
        sent,
        spec,
        operation=AnyOperation(),
        header="Acme-Version",
        from_values={"2026-05-01", "2026-03-01"},
    )

    assert [v.message for v in found] == [
        f"still sends Acme-Version {version}, which this migration replaces"
        for version in ("2026-03-01", "2026-05-01")
    ]


def test_stale_version_header_for_any_operation_names_each_request(
    spec: dict[str, Any],
) -> None:
    charge = _post({"amount": 1, "currency": "usd", "payment_method": "pm_1"})
    charge = charge.model_copy(update={"headers": {**charge.headers, "Acme-Version": "2026-05-01"}})
    lookup = _get(f"{API}/v1/charges/ch_1")
    lookup = lookup.model_copy(update={"headers": {**lookup.headers, "acme-version": "2026-05-01"}})
    fresh = lookup.model_copy(update={"headers": {**lookup.headers, "acme-version": "2026-11-01"}})
    elsewhere = _get("https://example.com/v1/charges/ch_1").model_copy(
        update={"headers": {"Acme-Version": "2026-05-01"}}
    )

    found = find_stale_header(
        [charge, lookup, fresh, elsewhere],
        spec,
        operation=AnyOperation(),
        header="Acme-Version",
        from_values={"2026-05-01"},
    )

    # Every request to the provider that still sends the old version, each under the
    # operation it maps to; a request to another host is not the provider's.
    assert [(v.method, v.path, v.operation) for v in found] == [
        ("POST", "/v1/charges", CREATE_CHARGE),
        ("GET", "/v1/charges/ch_1", OperationRef(method="GET", path="/v1/charges/{charge_id}")),
    ]


def test_find_stale_values_flags_old_enum_values(spec: dict[str, Any]) -> None:
    old = _post({"amount": 1, "currency": "usd", "capture_method": "manual"})
    new = _post({"amount": 1, "currency": "usd", "capture_method": "deferred"})
    query_old = _get(f"{API}/v1/charges?status=open")
    kwargs: dict[str, Any] = {"operation": CREATE_CHARGE, "mapping": {"manual": "deferred"}}

    body = find_stale_values(
        [old, new], spec, location="request.body", pointer="/capture_method", **kwargs
    )
    assert [v.message for v in body] == [
        "still sends /capture_method='manual', which this migration renames to 'deferred'"
    ]
    assert (
        find_stale_values([new], spec, location="request.body", pointer="/capture_method", **kwargs)
        == []
    )

    query = find_stale_values(
        [query_old],
        spec,
        operation=OperationRef(method="GET", path="/v1/charges"),
        location="request.query",
        pointer="/status",
        mapping={"open": "pending"},
    )
    assert len(query) == 1


def test_find_missing_header_is_case_insensitive(spec: dict[str, Any]) -> None:
    sent = RecordedRequest(
        client="requests",
        method="POST",
        url=f"{API}/v1/charges",
        headers={**AUTH, "x-trace-id": "t"},
        body=b"{}",
        body_captured=True,
    )
    bare = _post({"amount": 1})

    assert find_missing_header([sent], spec, operation=CREATE_CHARGE, header="X-Trace-Id") == []
    [violation] = find_missing_header([bare], spec, operation=CREATE_CHARGE, header="X-Trace-Id")
    assert violation.message == "does not send the X-Trace-Id header, which this change adds"


def test_find_stale_fields_removal_message(spec: dict[str, Any]) -> None:
    [violation] = find_stale_fields(
        [_post({"amount": 1, "source": "t"})],
        spec,
        operation=CREATE_CHARGE,
        location="request.body",
        pointer="/source",
        replacement=None,
    )
    assert violation.message == "still sends /source, which this migration removes"


def test_change_type_before_after_is_caught_by_validate_requests(spec: dict[str, Any]) -> None:
    typed = json.loads(json.dumps(spec))
    charge = typed["paths"]["/v1/charges"]["post"]["requestBody"]["content"]["application/json"]
    schema = charge["schema"]
    if "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[1]
        schema = typed["components"]["schemas"][name]
    schema["properties"]["amount"] = {"type": "string"}
    base = {"currency": "usd", "payment_method": "tok_visa"}

    before = validate_requests([_post({**base, "amount": 1000})], typed)
    after = validate_requests([_post({**base, "amount": "1000"})], typed)

    assert len(before.violations) >= 1
    assert after.violations == []


def test_requests_to_any_operation_yields_every_spec_request(spec: dict[str, Any]) -> None:
    inside = [_post({}), _get(f"{API}/v1/charges")]
    outside = _get(f"{API}/v1/nope")

    yielded = [r for r, _ in _requests_to([*inside, outside], spec, AnyOperation())]

    assert yielded == inside


def _auth(header: str, value: str) -> RecordedRequest:
    return _get(f"{API}/v1/charges/ch_1").model_copy(update={"headers": {header: value}})


def test_find_stale_auth_flags_the_old_scheme_only(spec: dict[str, Any]) -> None:
    old = _auth("Authorization", "token <redacted>")
    shouted = _auth("authorization", "TOKEN <redacted>")
    new = _auth("Authorization", "Bearer <redacted>")

    found = find_stale_auth(
        [old, shouted, new],
        spec,
        operation=AnyOperation(),
        header="Authorization",
        from_scheme="token",
        to_header=None,
    )

    assert [v.message for v in found] == [
        "still sends Authorization: token \u2026, which this migration replaces"
    ] * 2


def test_find_stale_auth_treats_a_fully_redacted_value_as_not_stale(spec: dict[str, Any]) -> None:
    bare = _auth("Authorization", "<redacted>")

    assert not find_stale_auth(
        [bare],
        spec,
        operation=AnyOperation(),
        header="Authorization",
        from_scheme="token",
        to_header=None,
    )


def test_find_stale_auth_with_to_header(spec: dict[str, Any]) -> None:
    old = _auth("Authorization", "token <redacted>")
    moved = _auth("X-Acme-Key", "Bearer <redacted>")

    found = find_stale_auth(
        [old, moved],
        spec,
        operation=OperationRef(method="GET", path="/v1/charges/{charge_id}"),
        header="Authorization",
        from_scheme="token",
        to_header="X-Acme-Key",
    )

    assert sorted(v.message for v in found) == [
        "does not send X-Acme-Key",
        "still sends Authorization: token \u2026, which this migration replaces",
    ]
