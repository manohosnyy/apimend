"""A stand-in for stripe-python's `StripeClient`, on the PYTHONPATH of a fix case's tests as an
installed SDK would be: never in the scanned repo. It sends what the real client sends for these
calls: a form-encoded POST with the client's `Stripe-Version`. Written after stripe-python 17.2.0.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, cast

import requests

_API = "https://api.stripe.com"


class StripeObject(dict[str, Any]):
    """A response object: `session["url"]` and `session.url` both work."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _form(value: Any, key: str = "") -> Iterator[tuple[str, str]]:
    """stripe-python's form encoding: `a[b]=1`, `a[0]=1`."""
    items: list[tuple[Any, Any]]
    if isinstance(value, dict):
        items = list(cast("dict[Any, Any]", value).items())
    elif isinstance(value, list):
        items = list(enumerate(cast("list[Any]", value)))
    else:
        yield key, str(value).lower() if isinstance(value, bool) else str(value)
        return
    for name, item in items:
        yield from _form(item, f"{key}[{name}]" if key else str(name))


class _Service:
    def __init__(self, api_key: str, version: str) -> None:
        self._api_key, self._version = api_key, version

    def _post(
        self, path: str, params: dict[str, Any] | None, options: dict[str, Any] | None
    ) -> StripeObject:
        response = requests.post(
            f"{_API}{path}",
            data=list(_form(params or {})),
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Stripe-Version": (options or {}).get("stripe_version", self._version),
            },
            timeout=10,
        )
        response.raise_for_status()
        return StripeObject(response.json())


class _Sessions(_Service):
    def create(
        self, params: dict[str, Any] | None = None, options: dict[str, Any] | None = None
    ) -> StripeObject:
        return self._post("/v1/checkout/sessions", params, options)


class _Checkout:
    def __init__(self, api_key: str, version: str) -> None:
        self.sessions = _Sessions(api_key, version)


class _PaymentIntents(_Service):
    def update(
        self,
        intent: str,
        /,
        params: dict[str, Any] | None = None,
        options: dict[str, Any] | None = None,
    ) -> StripeObject:
        return self._post(f"/v1/payment_intents/{intent}", params, options)


class _V1:
    def __init__(self, api_key: str, version: str) -> None:
        self.checkout = _Checkout(api_key, version)
        self.payment_intents = _PaymentIntents(api_key, version)


class StripeClient:
    def __init__(self, api_key: str, *, stripe_version: str = "2026-12-16.endive") -> None:
        self.v1 = _V1(api_key, stripe_version)
