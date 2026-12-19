"""Stripe objects changed by setting attributes, then `save()`."""

import stripe

stripe.api_key = "x"
stripe.api_version = "2026-08-26.dahlia"


def refund(payment_intent):
    return stripe.Refund.create(payment_intent=payment_intent)


def card_only(intent_id):
    intent = stripe.PaymentIntent.retrieve(intent_id)
    intent.payment_method_types = ["card"]
    intent.save()
    return intent


def describe(intent_id, text):
    intent = stripe.PaymentIntent.retrieve(intent_id)
    intent.description = text
    intent.metadata["described"] = "yes"
    intent.save()
    return intent


def close(invoice):
    """The project's own database record."""
    invoice.status = "closed"
    invoice.save()
