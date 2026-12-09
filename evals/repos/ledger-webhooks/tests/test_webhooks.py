"""Endpoint tests. They deliberately never build a `charge.succeeded` payload: the payload
shape is what apimend verifies against the spec, not what these tests pin."""

from __future__ import annotations

from ledger_webhooks.webhooks import HANDLERS, app


def test_unknown_event_types_are_acknowledged_and_not_handled() -> None:
    response = app.test_client().post("/webhooks/acmepay", json={"type": "ping.unknown"})

    assert response.status_code == 200
    assert response.get_json() == {"handled": False}


def test_charge_succeeded_has_a_handler() -> None:
    assert "charge.succeeded" in HANDLERS
