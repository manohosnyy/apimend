from __future__ import annotations

import json

import respx

from refund_wrapper import refunds
from refund_wrapper.client import API, AcmeClient

REFUND = {"id": "re_1", "object": "refund", "charge": "ch_123", "status": "succeeded"}


@respx.mock
def test_refund_sends_the_charge_and_amount() -> None:
    route = respx.post(f"{API}/v1/refunds").respond(json=REFUND)

    result = refunds.refund(AcmeClient(), "ch_123", 500)

    assert result["status"] == "succeeded"
    body = json.loads(route.calls.last.request.content)
    assert body["charge"] == "ch_123"
    assert body["amount"] == 500
