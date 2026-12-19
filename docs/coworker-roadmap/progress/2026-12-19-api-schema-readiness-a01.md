# CW-03: Direct API schema readiness

- Objective: enforce the existing private Coworker database revision contract at direct API launch, before constructing storage or mounting authenticated routes. Keep the free-writing API independent when Coworker is disabled.
- Base: `85152d7a4840d2adf1ba35b9b8624c8e2328af3a` on `main` (rebased after #1121 merged); branch `fix/api-schema-readiness-20261219`.
- Evidence: staging's deployment command already calls `services.coworker.migrate --check`, but the direct Uvicorn entry point did not. Synthetic stale SQLite at 0072 and an injected unknown readiness error both initially started the API (2 failed, 2 passed). Reuse `migrate.check`, keep its explicit readiness errors, redact unexpected database errors to their class name, and perform no migration or recovery mutation. No settings/default changes. Separate from worker PR #1122.
- Files: `services/api/shuddho_api/app.py`, `tests/test_coworker_api_startup.py`, existing Day 2 mandatory CI step, this note. No schema migration or new API contract.
- Acceptance: direct stale startup fails before storage or routes; existing database bytes unchanged; matching head mounts; disabled Coworker starts free-writing without a DB; unexpected error message omits synthetic confidential content. Subprocesses use synthetic local settings, no inherited provider credentials or checkout dotenv.
- Verification: initial 2 failed/2 passed; after patch 605 focused tests passed. After test isolation and CI wiring, 24 focused tests passed, mandatory gate zero failures/skips. Existing dependency-light CI shape: 110 passed, one intentional Coworker-extra module skip; the added mandatory Day 2 suite checks that module without skips. Independent review approved source; tightened its credential-isolation observation. No full physical catalog audit implied by revision check.
- Default-off gate: preserve `SHUDDHO_COWORKER_ENABLED`. Revert this focused change only if necessary; never bypass readiness to activate Coworker with unknown or incompatible schema.
- External: staging project inactive; actual PostgreSQL revision, runtime role, worker and restore not qualified. No hosted calls or changes under this patch. Exact-head CI and status are tracked in the PR.

| Level | Status |
| --- | --- |
| Implemented | Yes, local verified source |
| Repository-verified | Pending final-head CI |
| Staging-verified | No, inactive/unverified database |
| Production-qualified | No |
| Activated | No |
