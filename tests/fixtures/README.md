# Test fixtures

All files here are fake and were generated for the tests.

| File | What it is |
| --- | --- |
| `bticino-door-entry_v2.1.0_test_key.pem` | A throwaway EC P-256 key, generated on 2026-12-10. It never protected anything. |
| `bticino-door-entry_v2.1.0_csr.der` | The CSR that the original Node.js library `bticino-door-entry` v2.1.0 (`createCSR`) produced for that key, with a fake device id, owner and SIP URI. It is the reference the Python CSR builder is compared with. |
