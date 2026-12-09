from __future__ import annotations

from billing.charges import charge_card


def test_charge_card_returns_the_charge_id() -> None:
    assert charge_card(1200, "pm_1") == "ch_1"
