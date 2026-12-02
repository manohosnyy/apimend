"""Subscription renewals: URLs are built from settings in helper functions."""

from __future__ import annotations

import os
from typing import Any

import httpx
import requests

from acme_ops import settings


def _headers() -> dict[str, str]:
    return {"Authorization": f"token {os.environ['ACMEPAY_API_KEY']}"}


def charges_url() -> str:
    return f"{settings.ACMEPAY_BASE_URL}/v1/charges"


def renew(subscription_id: str, amount_cents: int, source: str) -> Any:
    response = httpx.post(
        charges_url(),
        json={"amount": amount_cents, "currency": "usd", "source": source},
        headers={**_headers(), "Idempotency-Key": f"renew-{subscription_id}"},
    )
    response.raise_for_status()
    return response.json()


def refund_renewal(charge_id: str) -> Any:
    response = requests.post(
        settings.ACMEPAY_BASE_URL + "/v1/refunds",
        json={"charge": charge_id},
        headers=_headers(),
        timeout=10,
    )
    response.raise_for_status()
    return response.json()
