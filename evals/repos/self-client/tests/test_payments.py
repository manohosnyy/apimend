import respx

from shop.payments import PaymentService


@respx.mock
def test_charge() -> None:
    respx.post("https://api.acmepay.example/v1/charges").respond(200, json={"id": "ch_1"})
    assert PaymentService().charge(100, "tok")["id"] == "ch_1"
