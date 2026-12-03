"""A thin AcmePay client. The API key comes from the environment."""

from __future__ import annotations

import os
from typing import Any

import httpx

API = "https://api.acmepay.example"


class AcmeClient:
    def __init__(self, base_url: str = API, timeout: float = 10.0) -> None:
        self._http = httpx.Client(
            base_url=base_url,
            headers={"Authorization": f"token {os.environ['ACMEPAY_API_KEY']}"},
            timeout=timeout,
        )

    def post(self, path: str, *, json: dict[str, Any]) -> dict[str, Any]:
        response = self._http.post(path, json=json)
        response.raise_for_status()
        return response.json()
