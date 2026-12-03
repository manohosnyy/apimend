"""Look up charges for the support desk."""

from __future__ import annotations

import os
from typing import Any

import requests

from charge_lookup.urls import charge_url


def get_charge(charge_id: str) -> dict[str, Any]:
    response = requests.get(
        charge_url(charge_id),
        headers={"Authorization": f"token {os.environ['ACMEPAY_API_KEY']}"},
        timeout=10,
    )
    response.raise_for_status()
    return response.json()
