from __future__ import annotations

import asyncio
import re

import respx

from charge_async import charges

CHARGE = {
    "id": "ch_123",
    "object": "charge",
    "amount": 2000,
    "currency": "usd",
    "status": "succeeded",
    "payment_source": "tok_visa",
    "customer": None,
    "description": None,
    "created": 1767225600,
}


@respx.mock
def test_get_charge_returns_the_charge() -> None:
    respx.get(url__regex=re.compile(r"https://api\.acmepay\.example/v\d/charges/ch_123")).respond(
        json=CHARGE
    )

    assert asyncio.run(charges.get_charge("ch_123"))["status"] == "succeeded"
