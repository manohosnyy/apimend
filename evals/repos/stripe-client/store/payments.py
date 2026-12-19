"""Payments through Stripe."""

from __future__ import annotations

from stripe import StripeClient

STRIPE_VERSION = "2026-08-26.dahlia"


class Payments:
    def __init__(self, api_key: str) -> None:
        self._stripe = StripeClient(api_key, stripe_version=STRIPE_VERSION)

    def start_checkout(self, price: str, quantity: int, success_url: str) -> str:
        """Start a card-only checkout for one price; returns the page to send the customer to."""
        session = self._stripe.v1.checkout.sessions.create(
            params={
                "mode": "payment",
                "line_items": [{"price": price, "quantity": quantity}],
                "payment_method_types": ["card"],
                "success_url": success_url,
            }
        )
        return session.url

    def start_open_checkout(self, price: str, success_url: str) -> str:
        """Start a checkout that offers every payment method the Dashboard turns on."""
        session = self._stripe.v1.checkout.sessions.create(
            {
                "mode": "payment",
                "line_items": [{"price": price, "quantity": 1}],
                "success_url": success_url,
            }
        )
        return session.url

    def limit_methods(self, payment_intent: str, methods: list[str], order_id: str) -> None:
        """Let an existing payment be paid only with `methods`."""
        params = {
            "payment_method_types": methods,
            "metadata": {"order_id": order_id},
        }
        self._stripe.v1.payment_intents.update(payment_intent, params)
