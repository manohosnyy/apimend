from __future__ import annotations

import json

import respx
from fakes import API

from acme_shop import refunds


@respx.mock
def test_refund_full_charge_sends_only_the_charge_id() -> None:
    route = respx.post(f"{API}/v1/refunds").respond(
        json={
            "id": "re_1",
            "object": "refund",
            "charge": "ch_123",
            "amount": 2000,
            "status": "succeeded",
            "created": 1767225700,
        }
    )

    refund = refunds.refund("ch_123")

    assert refund["status"] == "succeeded"
    assert json.loads(route.calls.last.request.content) == {"charge": "ch_123"}


@respx.mock
def test_partial_refund_sends_the_amount() -> None:
    route = respx.post(f"{API}/v1/refunds").respond(
        json={
            "id": "re_2",
            "object": "refund",
            "charge": "ch_123",
            "amount": 500,
            "status": "pending",
            "created": 1767225700,
        }
    )

    refunds.refund("ch_123", amount_cents=500)

    assert json.loads(route.calls.last.request.content) == {"charge": "ch_123", "amount": 500}
