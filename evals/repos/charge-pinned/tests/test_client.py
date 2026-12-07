from __future__ import annotations

import json

import responses

from charge_pinned import client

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


@responses.activate
def test_create_charge_sends_the_amount_and_payment_method() -> None:
    responses.post(f"{API}/v1/charges", json=CHARGE)

    assert client.create_charge(1200, "pm_1")["status"] == "succeeded"

    body = json.loads(responses.calls[0].request.body)
    assert body["amount"] == 1200
    assert body["payment_method"] == "pm_1"


@responses.activate
def test_create_charge_pins_an_api_version() -> None:
    responses.post(f"{API}/v1/charges", json=CHARGE)

    client.create_charge(1200, "pm_1")

    assert responses.calls[0].request.headers["Acme-Version"]
