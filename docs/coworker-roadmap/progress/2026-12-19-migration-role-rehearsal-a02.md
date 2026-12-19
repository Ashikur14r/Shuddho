# CW-04: Rehearse clean setup with separate migration/runtime roles

- Objective: independently exercise clean PostgreSQL installation and runtime privileges using the existing Day 2 loopback-only disposable database harness, not a hosted or restored staging database.
- Base: `85152d7a4840d2adf1ba35b9b8624c8e2328af3a` on `main` (rebased after #1121 merged); branch `codex/architecture-migration-roles`.
- Gap: dual-0071 merge/rollback/replay already qualified on PostgreSQL 17/18 with a CI administrator, but did not exercise a restricted migration login and distinct application login from clean setup. Reuse the same migration graph, inventory, old reader, and mandatory PG17/18 JUnit gates. No migration files or runtime grants changed.
- Files: `tests/test_day2_dual_0071_postgres.py`, `docs/DAY2_DUAL_0071_MIGRATION_REHEARSAL.md`, this note. Additive to #1122's earlier direct-worker guard and test selection changes.
- Assertions: new private schema not created by unloaded runtime readiness; restricted migration login is schema owner at current single head; old reader and runtime CRUD work; runtime cannot create schemas/tables, alter tables or write/truncate migration ledger; actual SQL privilege error codes; inventory unchanged after synthetic CRUD cleanup; disposable DB dropped before temporary UUID roles. No real owner or credentials.
- Verification: frozen sync and syntax/diff checks pass. Local focused 100 passed, 29 skipped due to unavailable PostgreSQL services/binaries (22 in dual suite, 7 archive tests); mandatory gate correctly rejects these skips, not qualification evidence. Independent static review found no blocking issue. Temporary-role cleanup assumes the isolated CI administrator can drop the disposable DB; cleanup errors fail the test. Exact-head PG17 and PG18 no-skip CI evidence required before merge. No claim of real hosted grants or restored data.
- Rollback: test-only change; revert if needed without altering existing safety gates. Keep hosted DDL/backup/restore blocked until Founder+C exact authorization and verified source/destination identities, budget and active database. Record final commit and CI on the PR.

| Level | Status |
| --- | --- |
| Implemented | New test and runbook |
| Repository-verified | Pending actual PostgreSQL CI |
| Staging-verified | No |
| Production-qualified | No |
| Activated | No |
