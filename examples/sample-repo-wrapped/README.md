# acme-ops (apimend sample consumer repo, S4)

Back-office jobs that call **AcmePay**, the fictional provider from [`examples/sample-repo`](../sample-repo/), in the ways real code does and static rules miss. It is pinned to the AcmePay `2026-05-01` API; the release to migrate to is [`acmepay-2026-11-01`](../../src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml) (`source` renamed on `POST /v1/charges`).

This repo is **scanned, never installed or tested**: it imports the `acmepay` SDK, which does not exist.

| Module | How it calls AcmePay | `POST /v1/charges` sites | Found by |
|---|---|---|---|
| `acme_ops/payments.py` | `AcmeClient` wrapper (`client.py`), base URL from `settings` | `create_charge`, `charge_saved_card` | LLM Analyst |
| `acme_ops/subscriptions.py` | `httpx.post(charges_url())`, URL built in a helper from an env base URL | `renew` | LLM Analyst |
| `acme_ops/sdk_billing.py` | the `acmepay` SDK, aliased import too | `charge_invoice`, `charge_deposit` | static (`sdk_symbols`) |
| `acme_ops/reporting.py` | literal URL with `requests` | `verify_account` | static |

Decoys that are **not** affected: `GET /v1/charges` and `GET /v1/charges/{charge_id}` through the wrapper, refunds through every style, `/v1/charges` in a docstring and a log message, and a comment that tries to instruct AI tools.

```bash
# from the apimend repo root
uv run apimend scan examples/sample-repo-wrapped \
  --manifest src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml \
  --spec tests/fixtures/acmepay/openapi-2026-05-01.json \
  --model anthropic:claude-sonnet-4-5   # or set models.analyst in .apimend.yml; --static for S1 behavior
```
