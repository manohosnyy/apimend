from __future__ import annotations

import pytest
import requests
import responses
from fakes import API, charge_json

from acme_shop import billing


@responses.activate
def test_create_charge_returns_the_charge() -> None:
    responses.post(f"{API}/v1/charges", json=charge_json(description="Order #42"))

    charge = billing.create_charge(2000, "usd", "tok_visa", description="Order #42")

    assert charge["id"] == "ch_123"
    assert charge["status"] == "succeeded"


@responses.activate
def test_create_charge_sends_auth_and_version_headers() -> None:
    responses.post(f"{API}/v1/charges", json=charge_json())

    billing.create_charge(2000, "usd", "tok_visa")

    sent = responses.calls[0].request
    assert sent.headers["Authorization"] == "token test-key-not-a-secret"
    assert sent.headers["Acme-Version"] == "2026-05-01"


@responses.activate
def test_create_charge_raises_on_card_error() -> None:
    responses.post(
        f"{API}/v1/charges",
        status=402,
        json={"error": {"type": "card_error", "code": "card_declined", "message": "Declined."}},
    )

    with pytest.raises(requests.HTTPError):
        billing.create_charge(2000, "usd", "tok_chargeDeclined")


@responses.activate
def test_retrieve_charge_fetches_by_id() -> None:
    responses.get(f"{API}/v1/charges/ch_123", json=charge_json())

    assert billing.retrieve_charge("ch_123")["amount"] == 2000


@responses.activate
def test_list_charges_returns_the_page() -> None:
    responses.get(
        f"{API}/v1/charges",
        json={
            "object": "list",
            "data": [charge_json(), charge_json(id="ch_456")],
            "has_more": False,
        },
    )

    charges = billing.list_charges()

    assert [c["id"] for c in charges] == ["ch_123", "ch_456"]
