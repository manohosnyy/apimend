import os

import stripe

stripe.api_key = os.environ["STRIPE_KEY"]


def checkout(price):
    return stripe.checkout.Session.create(
        mode="payment",
        payment_method_types=["card"],
        line_items=[{"price": price, "quantity": 1}],
        success_url="https://shop.example/thanks",
    )
