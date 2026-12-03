"""AcmePay settings, read from the environment."""

from __future__ import annotations

import os

ACMEPAY_BASE_URL = os.environ.get("ACMEPAY_BASE_URL", "https://api.acmepay.example")
ACMEPAY_VERSION = "2026-05-01"
