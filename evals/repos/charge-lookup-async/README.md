# charge-lookup-async (apimend eval repo)

`charges.get_charge` opens `httpx.AsyncClient(base_url=settings.API)` and awaits
`client.get(f"/v1/charges/{charge_id}")`. AcmePay 2027-03-01 moves the retrieve to
`/v2/charges/{charge_id}` (`acmepay/2027-03-01/charges-retrieve-moved`).
