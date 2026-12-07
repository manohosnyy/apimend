"""A stub of the AcmePay Python SDK 3.0, vendored so the repo's tests run offline.

In 3.0 `Charge.create` is gone: charges are created with `Charges.create`.
"""

from __future__ import annotations

from typing import Any


class Charge:
    """A charge object. It no longer creates itself."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data

    @property
    def id(self) -> str:
        return str(self.data["id"])


class Charges:
    """The charges resource."""

    @staticmethod
    def create(*, amount: int, currency: str, payment_method: str) -> Charge:
        return Charge(
            {
                "id": "ch_1",
                "amount": amount,
                "currency": currency,
                "payment_method": payment_method,
                "status": "succeeded",
            }
        )
