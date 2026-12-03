# refund-wrapper (apimend eval repo)

An `AcmeClient` wrapper around `httpx.Client(base_url=...)`; `refunds.refund` calls
`client.post("/v1/refunds", json=build_refund(...))` with the body built in a helper.
Static rules see no call site (the LLM Analyst must find it). AcmePay 2027-03-01 makes
`reason` required (`acmepay/2027-03-01/refunds-reason-required`).
