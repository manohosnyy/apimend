"""Refunds, sent through the shared AcmeClient."""

from __future__ import annotations

from typing import Any

from refund_wrapper.client import AcmeClient


def build_refund(charge_id: str, amount_cents: int | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"charge": charge_id}
    if amount_cents is not None:
        body["amount"] = amount_cents
    return body


def refund(client: AcmeClient, charge_id: str, amount_cents: int | None = None) -> dict[str, Any]:
    return client.post("/v1/refunds", json=build_refund(charge_id, amount_cents))
