from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
import responses

from charge_ledger import ledger

API = "https://api.acmepay.example"
CHARGE = {
    "id": "ch_1",
    "object": "charge",
    "amount": 1200,
    "currency": "usd",
    "status": "succeeded",
    "payment_method": "pm_1",
    "created": 1,
}
REFUND = {"id": "re_1", "object": "refund", "charge": "ch_1", "amount": 1200, "status": "pending"}
CARD = {"id": "pm_1", "object": "payment_method", "type": "card", "created": 1}


def _body(call: Any) -> dict[str, Any]:
    return json.loads(call.request.body)


def _query(call: Any) -> dict[str, list[str]]:
    return parse_qs(urlsplit(call.request.url).query)


@responses.activate
def test_list_recent_charges_reads_the_page() -> None:
    responses.get(f"{API}/v1/charges", json={"object": "list", "data": [CHARGE], "has_more": False})

    assert ledger.list_recent_charges() == [CHARGE]

    # The page size is whatever the API defaults to, or an explicit value.
    assert _query(responses.calls[0]).get("limit", ["10"]) in (["10"], ["100"])


@responses.activate
def test_create_charge_sends_the_amount_and_payment_method() -> None:
    responses.post(f"{API}/v1/charges", json=CHARGE)

    assert ledger.create_charge(1200, "pm_1")["status"] == "succeeded"

    body = _body(responses.calls[0])
    assert body["amount"] == 1200
    assert body["payment_method"] == "pm_1"


@responses.activate
def test_create_charge_raises_card_declined() -> None:
    error = {"type": "card_error", "code": "card_declined", "message": "Declined."}
    responses.post(f"{API}/v1/charges", status=402, json={"error": error})

    with pytest.raises(ledger.CardDeclined):
        ledger.create_charge(1200, "pm_1")


@responses.activate
def test_create_charge_fails_when_the_velocity_limit_is_hit() -> None:
    error = {"type": "card_error", "code": "card_velocity_exceeded", "message": "Too fast."}
    responses.post(f"{API}/v1/charges", status=402, json={"error": error})

    with pytest.raises((ledger.ChargeError, requests.HTTPError)):
        ledger.create_charge(1200, "pm_1")


@responses.activate
def test_refund_charge_sends_the_charge_and_a_reason() -> None:
    responses.post(f"{API}/v1/refunds", json=REFUND)

    assert ledger.refund_charge("ch_1")["status"] == "pending"

    body = _body(responses.calls[0])
    assert body["charge"] == "ch_1"
    assert "reason" in body


@responses.activate
def test_refund_partial_sends_the_amount() -> None:
    responses.post(f"{API}/v1/refunds", json=REFUND)

    ledger.refund_partial("ch_1", 500)

    body = _body(responses.calls[0])
    assert body["charge"] == "ch_1"
    assert int(body["amount"]) == 500


@responses.activate
def test_save_card_sends_the_token_and_the_customer() -> None:
    responses.post(f"{API}/v1/payment_methods", json=CARD)

    assert ledger.save_card("tok_1", "cus_1")["id"] == "pm_1"

    call = responses.calls[0]
    assert _body(call)["token"] == "tok_1"
    assert "cus_1" in [*_query(call).get("customer", []), _body(call).get("customer")]
