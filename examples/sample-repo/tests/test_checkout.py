from __future__ import annotations

import asyncio

import httpx
import pytest
import respx
from fakes import API, charge_json

from acme_shop import checkout


@respx.mock
def test_checkout_charges_the_cart_total() -> None:
    respx.post(f"{API}/v1/charges").respond(json=charge_json(amount=4599))

    charge_id = checkout.checkout(cart_total_cents=4599, card_token="tok_visa")

    assert charge_id == "ch_123"


@respx.mock
def test_checkout_rejects_a_failed_charge() -> None:
    respx.post(f"{API}/v1/charges").respond(json=charge_json(status="failed"))

    with pytest.raises(checkout.PaymentFailedError, match="ch_123"):
        checkout.checkout(cart_total_cents=4599, card_token="tok_visa")


@respx.mock
def test_charge_async_returns_the_charge() -> None:
    respx.post(f"{API}/v1/charges").respond(json=charge_json())

    charge = asyncio.run(checkout.charge_async(2000, "usd", "tok_visa"))

    assert charge["status"] == "succeeded"


@respx.mock
def test_charge_async_raises_on_http_error() -> None:
    respx.post(f"{API}/v1/charges").respond(status_code=401, json={"error": {}})

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(checkout.charge_async(2000, "usd", "tok_visa"))
