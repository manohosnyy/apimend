"""Nightly export of every charge."""

from __future__ import annotations

import os
from typing import Any

import requests

API = "https://api.acmepay.example"


def export_all() -> list[dict[str, Any]]:
    response = requests.get(
        f"{API}/v1/charges",
        params={"limit": 100},
        headers={"Authorization": f"token {os.environ['ACMEPAY_API_KEY']}"},
        timeout=30,
    )
    response.raise_for_status()
    return response.json()["data"]
