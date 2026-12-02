"""Shared AcmePay request settings. The API key comes from the environment, never from code."""

from __future__ import annotations

import os

ACME_VERSION = "2026-05-01"
TIMEOUT_SECONDS = 10.0


def auth_headers() -> dict[str, str]:
    return {
        "Authorization": f"token {os.environ['ACMEPAY_API_KEY']}",
        "Acme-Version": ACME_VERSION,
    }
