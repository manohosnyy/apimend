# stripe-client

apimend eval repo: a small shop that takes payments through stripe-python's `StripeClient`, pinned
to API version `2026-08-26.dahlia`. Used by the `stripe-client-methods` fix case: the next release
removes `payment_method_types` from two of its calls, and the third call needs no change.

The tests run offline on a stand-in for the SDK (`evals/sdk_stubs/stripe`).
