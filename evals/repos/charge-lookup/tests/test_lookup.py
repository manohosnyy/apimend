from __future__ import annotations

import re

import responses

from charge_lookup import lookup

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


@responses.activate
def test_get_charge_returns_the_charge() -> None:
    responses.get(re.compile(r"https://api\.acmepay\.example/v\d/charges/ch_123"), json=CHARGE)

    assert lookup.get_charge("ch_123")["amount"] == 2000
