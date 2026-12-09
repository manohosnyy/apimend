"""Creates charges through AcmePay with `requests`, pinned to an API version."""

from __future__ import annotations

import os
from typing import Any

import requests

TIMEOUT_SECONDS = 10.0
ACME_VERSION = "2026-11-01"


def _headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {os.environ['ACMEPAY_API_KEY']}",
        "Acme-Version": ACME_VERSION,
    }


def create_charge(amount_cents: int, payment_method: str) -> dict[str, Any]:
    """Charge a saved payment method."""
    response = requests.post(
        "https://api.acmepay.example/v1/charges",
        json={"amount": amount_cents, "currency": "usd", "payment_method": payment_method},
        headers=_headers(),
        timeout=TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()
