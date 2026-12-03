"""A thin AcmePay client: every request goes through `AcmeClient._request`."""

from __future__ import annotations

import os
from typing import Any

import requests

from acme_ops import settings


class AcmeClient:
    def __init__(self, base_url: str | None = None) -> None:
        self.base_url = (base_url or settings.ACMEPAY_BASE_URL).rstrip("/")
        self._session = requests.Session()
        self._session.headers["Authorization"] = f"token {os.environ['ACMEPAY_API_KEY']}"
        self._session.headers["Acme-Version"] = settings.ACMEPAY_VERSION

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._session.request(method, self.base_url + path, timeout=10, **kwargs)
        response.raise_for_status()
        return response.json()

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self._request("GET", path, params=params)

    def post(self, path: str, json: dict[str, Any] | None = None) -> Any:
        return self._request("POST", path, json=json)
