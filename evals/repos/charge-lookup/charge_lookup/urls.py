"""Where AcmePay resources live."""

from __future__ import annotations

API = "https://api.acmepay.example"


def charge_url(charge_id: str) -> str:
    return f"{API}/v1/charges/{charge_id}"
