from __future__ import annotations

import re
from urllib.parse import parse_qsl

import pytest
import responses

from store.payments import Payments

SESSIONS = "https://api.stripe.com/v1/checkout/sessions"
INTENT = "https://api.stripe.com/v1/payment_intents/pi_1"


@pytest.fixture
def payments() -> Payments:
    return Payments("test-key")


def _sent() -> dict[str, str]:
    """The form fields of the last request."""
    return dict(parse_qsl(str(responses.calls[-1].request.body)))


def _accepted_methods(form: dict[str, str]) -> list[str]:
    """The payment methods the request limits the customer to."""
    return [v for k, v in form.items() if re.fullmatch(r"(allowed_)?payment_method_types\[\d\]", k)]


@responses.activate
def test_checkout_accepts_cards_only(payments: Payments) -> None:
    responses.post(SESSIONS, json={"id": "cs_1", "url": "https://checkout.example/cs_1"})

    url = payments.start_checkout("price_1", 2, "https://shop.example/thanks")

    assert url == "https://checkout.example/cs_1"
    form = _sent()
    assert _accepted_methods(form) == ["card"]
    assert form["line_items[0][quantity]"] == "2"
    assert form["success_url"] == "https://shop.example/thanks"


@responses.activate
def test_open_checkout_does_not_limit_methods(payments: Payments) -> None:
    responses.post(SESSIONS, json={"id": "cs_2", "url": "https://checkout.example/cs_2"})

    payments.start_open_checkout("price_1", "https://shop.example/thanks")

    assert _sent() == {
        "mode": "payment",
        "line_items[0][price]": "price_1",
        "line_items[0][quantity]": "1",
        "success_url": "https://shop.example/thanks",
    }


@responses.activate
def test_limit_methods_keeps_the_order(payments: Payments) -> None:
    responses.post(INTENT, json={"id": "pi_1"})

    payments.limit_methods("pi_1", ["card", "sepa_debit"], "order_7")

    form = _sent()
    assert _accepted_methods(form) == ["card", "sepa_debit"]
    assert form["metadata[order_id]"] == "order_7"
