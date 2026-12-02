"""Refunds, made with the `httpx` module-level API."""

from __future__ import annotations

from typing import Any

import httpx

from acme_shop.acmepay import TIMEOUT_SECONDS, auth_headers


def refund(charge_id: str, amount_cents: int | None = None) -> dict[str, Any]:
    """Refund a charge in full, or partially when `amount_cents` is given."""
    body: dict[str, Any] = {"charge": charge_id}
    if amount_cents is not None:
        body["amount"] = amount_cents
    response = httpx.post(
        "https://api.acmepay.example/v1/refunds",
        json=body,
        headers=auth_headers(),
        timeout=TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()
