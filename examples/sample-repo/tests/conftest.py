"""The app's own tests mock AcmePay at the HTTP layer (`responses` for requests,
`respx` for httpx), so they never reach the network and never see a real key."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACMEPAY_API_KEY", "test-key-not-a-secret")
