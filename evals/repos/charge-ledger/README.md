# charge-ledger (apimend eval repo)

Literal-URL `requests` calls with inline payloads, one site per payload transform of the
`ledger-*` fix cases (each case's manifest holds one change):

| Site | Change |
|---|---|
| `list_recent_charges`: `GET /v1/charges` | `limit` default 10 to 100 (`change_default`) |
| `refund_charge`: `POST /v1/refunds` | `reason` enum value renamed (`change_enum`) |
| `create_charge`: `POST /v1/charges` | `statement_descriptor` removed (`remove_field`); optional `Idempotency-Key` (`add_optional_header`); new 402 `card_velocity_exceeded` (`error_contract_change`) |
| `save_card`: `POST /v1/payment_methods` | `customer` moves from query to body (`move_field`) |
| `refund_partial`: `POST /v1/refunds` | `amount` becomes a decimal string (`change_type`) |

The tests assert the sent requests loosely enough that a correct fix passes them unchanged.
