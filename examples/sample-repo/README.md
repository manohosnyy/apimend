# acme-shop (apimend sample consumer repo)

A tiny storefront that takes payments through **AcmePay**, a fictional provider used to demo apimend. It is pinned to the AcmePay `2026-05-01` API shape on purpose: apimend's job is to migrate it to `2026-11-01`.

The specs for both versions live in [`tests/fixtures/acmepay/`](../../tests/fixtures/acmepay/) at the apimend repo root. The release is described in [`docs/manifest-spec.md` §5](../../docs/manifest-spec.md).

| Module | HTTP client | AcmePay operations |
|---|---|---|
| `acme_shop/billing.py` | `requests` (module API and `Session`) | `POST /v1/charges`, `GET /v1/charges/{charge_id}`, `GET /v1/charges` |
| `acme_shop/checkout.py` | `httpx.Client`, `httpx.AsyncClient` | `POST /v1/charges` |
| `acme_shop/refunds.py` | `httpx` module API | `POST /v1/refunds` |
| `acme_shop/webhooks.py` | Flask endpoint | `charge.succeeded` webhook |

The app's tests mock AcmePay at the HTTP layer (`responses`, `respx`). Like many real test suites, they check what the app does with responses, not whether requests match the provider's contract. That gap is what apimend's contract check closes.

The webhook tests cover the endpoint (unknown events are acknowledged, `HANDLERS` maps `charge.succeeded`) but never build a `charge.succeeded` payload. apimend does not rewrite consumer tests, so a payload literal in the old shape would fail after the fix; the payload shape is checked by running the handler on a fixture generated from the new spec instead.

```bash
uv run pytest        # from this directory
# or, from the apimend repo root:
uv run --directory examples/sample-repo pytest
```
