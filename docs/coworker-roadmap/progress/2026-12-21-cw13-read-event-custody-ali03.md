# CW-13 / PA-10 — Bind proactive read-event evidence to reviewed deployment

- Base: `a55d4f8f746fac0adbc919b78edfe522bdd86632`; preserve deterministic completion identity, existing consent and owner-scoped read APIs.
- Branch: `ali03/read-event-custody-20261221`; exact head and CI in PR.
- Root causes: the collector accepted any syntactically valid runtime SHA and an ambiguously bound or expired subscription; evidence writes could overwrite prior receipts; visible notices did not distinguish push worker claims.
- Changes: exact expected candidate revision (new explicit `SHUDDHO_STAGING_EXPECTED_SOURCE_REVISION` input), strict existing HTTPS origin guard, exact owned subscription grant/connection/generation and live expiry, immutable manifest reads and write-once private evidence. Separate visible inbox count, observed push receipt/claim/accepted counts and unmeasured actual network sends.
- Tests: 39 passed, zero skips/failures (18 new regression cases, existing 21 retained); full mocked prepare/readback is GET-only; CLI help and diff check passed.
- No production or staging mutation and no schema changes. This does not count as a real connected provider event, duplicate or revocation experiment, or real browser push qualification.
- Staging operator: use the exact authorized Package 01 candidate SHA, fresh private state/output paths, approved synthetic owner and connected-read grant; independently exercise duplicate ID, revocation, quiet hours, suppression/opt-out, device switching, expiration and useful outcomes/cost.

| Level | Status |
| --- | --- |
| Implemented | Yes, collector hardening |
| Repository-verified | Local focused pass; exact-head CI pending |
| Staging-verified | Pending |
| Production-qualified | No |
| Activated | No |
