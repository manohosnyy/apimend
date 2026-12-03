"""Refunds desk: refunds charges through AcmePay with `requests`."""

from __future__ import annotations

import os
from typing import Any

import requests

TIMEOUT_SECONDS = 10.0


def _headers() -> dict[str, str]:
    return {"Authorization": f"token {os.environ['ACMEPAY_API_KEY']}"}


def refund_charge(charge_id: str) -> dict[str, Any]:
    """Refund the whole charge."""
    response = requests.post(
        "https://api.acmepay.example/v1/refunds",
        json={"charge": charge_id},
        headers=_headers(),
        timeout=TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


def refund_partial(charge_id: str, amount_cents: int) -> dict[str, Any]:
    """Refund part of a charge."""
    response = requests.post(
        "https://api.acmepay.example/v1/refunds",
        json={"charge": charge_id, "amount": amount_cents},
        headers=_headers(),
        timeout=TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()
