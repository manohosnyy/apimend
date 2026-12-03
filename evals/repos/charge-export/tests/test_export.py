from __future__ import annotations

import responses

from charge_export import export

API = "https://api.acmepay.example"


def _charge(charge_id: str) -> dict[str, object]:
    return {
        "id": charge_id,
        "object": "charge",
        "amount": 2000,
        "currency": "usd",
        "status": "succeeded",
        "payment_source": "tok_visa",
        "customer": None,
        "description": None,
        "created": 1767225600,
    }


@responses.activate
def test_export_all_returns_every_charge() -> None:
    page = {"object": "list", "data": [_charge("ch_1"), _charge("ch_2")], "has_more": False}
    responses.get(f"{API}/v1/charges", json=page)

    assert [c["id"] for c in export.export_all()] == ["ch_1", "ch_2"]
