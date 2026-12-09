"""Receives AcmePay webhooks and dispatches them by event type."""

from __future__ import annotations

from typing import Any

from flask import Flask, jsonify, request

app = Flask(__name__)


def on_charge_succeeded(event: dict[str, Any]) -> dict[str, Any]:
    """Summarise a paid charge for the ledger."""
    charge = event["data"]["object"]
    return {
        "charge": charge["id"],
        "amount": charge["amount"],
        "paid_with": charge["payment_method"],
    }


HANDLERS = {"charge.succeeded": on_charge_succeeded}


@app.post("/webhooks/acmepay")
def receive() -> Any:
    event = request.get_json()
    handler = HANDLERS.get(event["type"])
    if handler is None:
        return jsonify({"handled": False}), 200
    return jsonify({"handled": True, "result": handler(event)}), 200
