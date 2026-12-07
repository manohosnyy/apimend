# sdk-billing-signature

apimend eval repo: billing through the AcmePay Python SDK, right after a bump to SDK 3.0 whose
vendored `acmepay/` stub takes `payment_method=` where the code still passes `source=`, so the
tests fail until the call is edited. Used by the `sdk-signature-changed` fix case (a `manual`
transform: the LLM Fixer edits it and the change goes to a draft PR).
