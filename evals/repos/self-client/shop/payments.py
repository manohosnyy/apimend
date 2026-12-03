"""Charges and refunds through one httpx client built with a base URL."""

from __future__ import annotations

from typing import Any

import httpx

from shop import settings


class PaymentService:
    def __init__(self) -> None:
        self._http = httpx.Client(base_url=settings.API, timeout=10)

    def charge(self, amount: int, token: str) -> Any:
        response = self._http.post(
            "/v1/charges", json={"amount": amount, "currency": "usd", "source": token}
        )
        response.raise_for_status()
        return response.json()

    def charge_later(self, amount: int, token: str, capture_at: int) -> Any:
        body = {"amount": amount, "currency": "usd", "source": token, "capture_at": capture_at}
        return self._http.post("/v1/charges", json=body).json()

    def refund(self, charge_id: str) -> Any:
        return self._http.post("/v1/refunds", json={"charge": charge_id}).json()

    def find(self, charge_id: str) -> Any:
        return self._http.get(f"/v1/charges/{charge_id}").json()
