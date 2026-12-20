"""A stand-in for stripe-python in the Verifier tests (on PYTHONPATH, never in the scanned
repo): the three places that set the API version, and one call that sends it."""

from __future__ import annotations

import os
from typing import Any

import httpx

api_key = ""
# What the release itself sends; a test names another one to stand in for another release.
_CURRENT = os.environ.get("STAND_IN_API_VERSION", "2026-12-16.endive")
api_version = _CURRENT


def _refund(key: str, version: str, params: dict[str, Any]) -> Any:
    headers = {"Authorization": f"Bearer {key}", "Stripe-Version": version}
    return httpx.post("https://api.stripe.com/v1/refunds", data=params, headers=headers).json()


class Refund:
    @staticmethod
    def create(*, stripe_version: str | None = None, **params: Any) -> Any:
        return _refund(api_key, stripe_version or api_version, params)


class _Refunds:
    def __init__(self, key: str, version: str) -> None:
        self._key, self._version = key, version

    def create(self, params: dict[str, Any], options: dict[str, Any] | None = None) -> Any:
        version = (options or {}).get("stripe_version", self._version)
        return _refund(self._key, version, params)


class StripeClient:
    def __init__(self, api_key: str, *, stripe_version: str | None = None) -> None:
        self.refunds = _Refunds(api_key, stripe_version or _CURRENT)  # as the real one
        self.v1 = self
