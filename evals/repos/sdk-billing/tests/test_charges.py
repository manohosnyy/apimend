from __future__ import annotations

from billing.charges import charge_card, charge_with_receipt


def test_charge_card_returns_the_charge_id() -> None:
    assert charge_card(1200, "pm_1") == "ch_1"


def test_charge_with_receipt_returns_the_id_and_a_receipt() -> None:
    assert charge_with_receipt(1200, "pm_1") == {"id": "ch_1", "receipt": "Paid 12.00 USD"}
