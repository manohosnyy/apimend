"""Storefront checkout, made with `httpx` (sync and async clients)."""

from __future__ import annotations

from typing import Any

import httpx

from acme_shop.acmepay import TIMEOUT_SECONDS, auth_headers


class PaymentFailedError(Exception):
    pass


def checkout(cart_total_cents: int, card_token: str) -> str:
    """Charge the cart and return the charge id."""
    with httpx.Client(headers=auth_headers(), timeout=TIMEOUT_SECONDS) as client:
        response = client.post(
            "https://api.acmepay.example/v1/charges",
            json={"amount": cart_total_cents, "currency": "usd", "source": card_token},
        )
    response.raise_for_status()
    charge = response.json()
    if charge["status"] == "failed":
        raise PaymentFailedError(f"charge {charge['id']} failed")
    return charge["id"]


async def charge_async(amount_cents: int, currency: str, source: str) -> dict[str, Any]:
    payload = {"amount": amount_cents, "currency": currency, "source": source}
    async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
        response = await client.post(
            "https://api.acmepay.example/v1/charges", json=payload, headers=auth_headers()
        )
    response.raise_for_status()
    return response.json()
