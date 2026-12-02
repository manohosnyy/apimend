"""Canned AcmePay responses in the 2026-05-01 shape."""

from __future__ import annotations

from typing import Any

API = "https://api.acmepay.example"


def charge_json(**overrides: Any) -> dict[str, Any]:
    """A charge as AcmePay 2026-05-01 returns it."""
    charge: dict[str, Any] = {
        "id": "ch_123",
        "object": "charge",
        "amount": 2000,
        "currency": "usd",
        "status": "succeeded",
        "source": "tok_visa",
        "customer": None,
        "description": None,
        "created": 1767225600,
    }
    charge.update(overrides)
    return charge
