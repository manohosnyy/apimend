from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACMEPAY_API_KEY", "test-key-not-a-secret")
