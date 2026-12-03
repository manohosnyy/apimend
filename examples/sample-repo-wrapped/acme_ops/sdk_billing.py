"""Invoices, through the official AcmePay SDK (`acmepay`, not vendored here)."""

from __future__ import annotations

from typing import Any

import acmepay
from acmepay import Charge as AcmeCharge


def charge_invoice(amount_cents: int, source: str) -> Any:
    return acmepay.Charge.create(amount=amount_cents, currency="usd", source=source)


def charge_deposit(amount_cents: int, source: str) -> Any:
    return AcmeCharge.create(amount=amount_cents, currency="usd", source=source)


def refund_invoice(charge_id: str) -> Any:
    return acmepay.Refund.create(charge=charge_id)
