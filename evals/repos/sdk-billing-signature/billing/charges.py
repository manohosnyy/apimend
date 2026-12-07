"""Charges through the AcmePay Python SDK."""

from __future__ import annotations

import acmepay


def charge_card(amount_cents: int, payment_method: str) -> str:
    """Charge a saved payment method; returns the charge id."""
    charge = acmepay.Charges.create(amount=amount_cents, currency="usd", source=payment_method)
    return charge.id
