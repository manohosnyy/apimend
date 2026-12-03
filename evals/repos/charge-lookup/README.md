# charge-lookup (apimend eval repo)

`lookup.get_charge` calls `requests.get(charge_url(charge_id))`, with `charge_url` in
another module (`urls.py`). AcmePay 2027-03-01 moves the retrieve to
`/v2/charges/{charge_id}` (`acmepay/2027-03-01/charges-retrieve-moved`).
