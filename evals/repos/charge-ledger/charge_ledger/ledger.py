"""Charge ledger: charges, refunds and saved cards through AcmePay with `requests`."""

from __future__ import annotations

import os
from typing import Any

import requests

TIMEOUT_SECONDS = 10.0


class ChargeError(Exception):
    """A charge could not be made."""


class CardDeclined(ChargeError):
    """The card was declined; the caller may ask for another card."""


def _headers() -> dict[str, str]:
    return {"Authorization": f"token {os.environ['ACMEPAY_API_KEY']}"}


def list_recent_charges() -> list[dict[str, Any]]:
    """The most recent charges, newest first."""
    response = requests.get(
        "https://api.acmepay.example/v1/charges",
        headers=_headers(),
        timeout=TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()["data"]


def create_charge(amount_cents: int, payment_method: str) -> dict[str, Any]:
    """Charge a saved payment method."""
    response = requests.post(
        "https://api.acmepay.example/v1/charges",
        json={
            "amount": amount_cents,
            "currency": "usd",
            "payment_method": payment_method,
            "statement_descriptor": "LEDGER",
        },
        headers=_headers(),
        timeout=TIMEOUT_SECONDS,
    )
    if response.status_code == 402 and response.json()["error"]["code"] == "card_declined":
        raise CardDeclined(response.json()["error"]["message"])
    response.raise_for_status()
    return response.json()


def refund_charge(charge_id: str) -> dict[str, Any]:
    """Refund the whole charge at the customer's request."""
    response = requests.post(
        "https://api.acmepay.example/v1/refunds",
        json={"charge": charge_id, "reason": "requested_by_customer"},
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


def save_card(token: str, customer_id: str) -> dict[str, Any]:
    """Turn a card token into a payment method for a customer."""
    response = requests.post(
        "https://api.acmepay.example/v1/payment_methods",
        json={"type": "card", "token": token},
        params={"customer": customer_id},
        headers=_headers(),
        timeout=TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()
