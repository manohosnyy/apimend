from __future__ import annotations

import json

import responses

from refund_desk import refunds

API = "https://api.acmepay.example"
REFUND = {"id": "re_1", "object": "refund", "charge": "ch_123", "status": "succeeded"}


@responses.activate
def test_refund_charge_sends_the_charge() -> None:
    responses.post(f"{API}/v1/refunds", json=REFUND)

    assert refunds.refund_charge("ch_123")["status"] == "succeeded"

    assert json.loads(responses.calls[0].request.body) == {"charge": "ch_123"}


@responses.activate
def test_refund_partial_sends_the_amount() -> None:
    responses.post(f"{API}/v1/refunds", json=REFUND)

    refunds.refund_partial("ch_123", 500)

    assert json.loads(responses.calls[0].request.body) == {"charge": "ch_123", "amount": 500}
