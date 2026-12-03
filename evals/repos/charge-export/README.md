# charge-export (apimend eval repo)

`export.export_all` reads every charge with one `GET /v1/charges?limit=100`. AcmePay
2027-03-01 lowers the `limit` cap from 100 to 50 and pages with `starting_after`
(`acmepay/2027-03-01/list-charges-paginated`): the fix pages through the list.
