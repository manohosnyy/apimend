"""Charges through the AcmePay Python SDK."""

from __future__ import annotations

import acmepay
from acmepay import Charge as AcmeCharge


def charge_card(amount_cents: int, payment_method: str) -> str:
    """Charge a saved payment method; returns the charge id."""
    charge = acmepay.Charge.create(
        amount=amount_cents, currency="usd", payment_method=payment_method
    )
    return charge.id


def charge_with_receipt(amount_cents: int, payment_method: str) -> dict[str, str]:
    """Charge a saved payment method and return the id with a receipt line."""
    charge = AcmeCharge.create(amount=amount_cents, currency="usd", payment_method=payment_method)
    return {"id": charge.id, "receipt": f"Paid {amount_cents / 100:.2f} USD"}
