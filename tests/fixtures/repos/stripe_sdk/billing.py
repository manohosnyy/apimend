"""Refunds, through stripe-python only: no raw HTTP call in this repo."""

import stripe

stripe.api_key = "x"
stripe.api_version = "2026-08-26.dahlia"


def refund(payment_intent):
    return stripe.Refund.create(payment_intent=payment_intent)
