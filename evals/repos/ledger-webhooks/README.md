# ledger-webhooks

apimend eval repo: a Flask receiver for AcmePay `charge.succeeded` webhooks whose handler reads
`data.object.payment_method`. Used by the `hooks-payment-method` fix case (`payload_shape_change`).
