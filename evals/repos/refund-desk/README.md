# refund-desk (apimend eval repo)

Two `requests.post` calls to `POST /v1/refunds` with literal URLs; the tests assert the
exact JSON body. AcmePay 2027-03-01 makes `reason` required
(`acmepay/2027-03-01/refunds-reason-required`, assisted): the fix adds a reason to both
calls and updates the tests' expected bodies.
