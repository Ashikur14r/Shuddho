# CW-02: Count transaction fault effects at the test boundary

Refs #378. Builds on the existing Phase 11 checks; complements #1136 without
changing its runtime, provider receipts, or review state. Base
`f2330b2278b6fa29352fb2c19d77022aa7b6f8ac`.

| Case | Local observation | Limit |
| --- | --- | --- |
| Negotiation model 429 | One model attempt; unavailable; no proposal or ExternalAction; 0 provider dispatches / 0 mutations | Injected model HTTP response and counted loopback provider |
| Negotiation model 500 | One model attempt; unavailable; no proposal or ExternalAction; 0 / 0 | Same controlled boundary |
| Negotiation model read timeout | One model attempt; typed timeout; no proposal or ExternalAction; 0 / 0 | Same controlled boundary |
| Attachment S3 read disconnect | Actual SDK connection closed on the first read; Temporal retried while the action was queued and the provider count was 0 / 0. Then one action identity produced 1 / 1; replay did not increase either counter | Local S3-compatible HTTP fixture; no hosted S3 or provider. Attachment email is separate from the currently registered negotiated-commitment and restaurant operations |

Preserved the local attachment-recovery case and reused the existing
simulated provider transport and Temporal workflow. These tests capture
dispatch and mutation counts separately in JUnit properties. All traffic is
synthetic and local; no live storage, mail, reservation, sandbox or production
operation was performed. No runtime flags, database schema, provider
registrations, CI gates or activation policies changed.

Verification: the affected negotiation and attachment/model Temporal selection
passed 27 tests. The final five focused cases passed with no skips (54 others
were deselected). Both used `uv sync --frozen --group dev --extra coworker`,
`SHUDDHO_TEMPORAL_TESTS=true` and the existing local Temporal test server.
No coverage percentage was measured. The PR records the published SHA and
exact-head Actions state. Repository qualification still requires that run;
staging evidence and approval remain separate.
