import requests

API = "https://api.acmepay.example"


def create_refund(charge_id: str) -> dict:
    response = requests.post(
        f"{API}/v1/refunds",
        json={"charge": charge_id},
        timeout=10,
    )
    response.raise_for_status()
    return response.json()
