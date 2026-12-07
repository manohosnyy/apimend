# sdk-billing

apimend eval repo: billing through the AcmePay Python SDK, as a repo looks right after a
Dependabot bump to SDK 3.0. The vendored `acmepay/` stub is the new version (`Charges.create`
exists, `Charge.create` does not), so the tests fail until the calls are renamed. Used by the
`sdk-symbol-renamed` fix case (`rename_symbol`). The stub itself must never call the old symbol.
