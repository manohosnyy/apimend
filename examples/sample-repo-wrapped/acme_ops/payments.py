"""Payments, through the shared `AcmeClient` wrapper."""

from __future__ import annotations

from typing import Any

from acme_ops.client import AcmeClient

client = AcmeClient()


def create_charge(amount_cents: int, currency: str, source: str) -> Any:
    return client.post(
        "/v1/charges",
        json={"amount": amount_cents, "currency": currency, "source": source},
    )


def charge_saved_card(customer: str, amount_cents: int) -> Any:
    payload = {"amount": amount_cents, "currency": "usd", "source": f"card_of_{customer}"}
    return client.post("/v1/charges", json=payload)


def retrieve_charge(charge_id: str) -> Any:
    return client.get(f"/v1/charges/{charge_id}")


def list_charges() -> Any:
    return client.get("/v1/charges")


def refund(charge_id: str) -> Any:
    return client.post("/v1/refunds", json={"charge": charge_id})
