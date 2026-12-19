import httpx
import respx

import billing


@respx.mock
def test_refund():
    route = respx.post("https://api.stripe.com/v1/refunds")
    route.mock(return_value=httpx.Response(200, json={"id": "re_1"}))

    assert billing.refund("pi_1")["id"] == "re_1"
