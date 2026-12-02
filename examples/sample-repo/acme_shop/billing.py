"""Back-office billing calls, made with `requests`."""

from __future__ import annotations

from typing import Any

import requests

from acme_shop.acmepay import TIMEOUT_SECONDS, auth_headers


def create_charge(
    amount_cents: int, currency: str, source: str, description: str | None = None
) -> dict[str, Any]:
    response = requests.post(
        "https://api.acmepay.example/v1/charges",
        json={
            "amount": amount_cents,
            "currency": currency,
            "source": source,
            **({"description": description} if description else {}),
        },
        headers=auth_headers(),
        timeout=TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


def retrieve_charge(charge_id: str) -> dict[str, Any]:
    response = requests.get(
        f"https://api.acmepay.example/v1/charges/{charge_id}",
        headers=auth_headers(),
        timeout=TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


def list_charges(customer: str | None = None) -> list[dict[str, Any]]:
    """One page of charges. Relies on AcmePay's default page size."""
    params = {"customer": customer} if customer else {}
    with requests.Session() as session:
        session.headers.update(auth_headers())
        response = session.get(
            "https://api.acmepay.example/v1/charges", params=params, timeout=TIMEOUT_SECONDS
        )
    response.raise_for_status()
    return response.json()["data"]
