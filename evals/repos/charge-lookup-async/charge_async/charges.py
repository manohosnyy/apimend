"""Async charge lookups for the webhook worker."""

from __future__ import annotations

import os
from typing import Any

import httpx

from charge_async import settings


async def get_charge(charge_id: str) -> dict[str, Any]:
    async with httpx.AsyncClient(
        base_url=settings.API,
        headers={"Authorization": f"token {os.environ['ACMEPAY_API_KEY']}"},
        timeout=settings.TIMEOUT_SECONDS,
    ) as client:
        response = await client.get(f"/v1/charges/{charge_id}")
        response.raise_for_status()
        return response.json()
