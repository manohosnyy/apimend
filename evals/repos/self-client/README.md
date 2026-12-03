# self-client (apimend eval repo)

A service class that builds `httpx.Client(base_url=settings.API)` and calls relative paths on `self._http`. Static rules see no call site here. Expected `POST /v1/charges` sites: `PaymentService.charge` and `PaymentService.charge_later`. Not affected: the refund, the `GET` by id, and the `respx` mock in `tests/`.
