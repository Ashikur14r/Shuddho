# CW-03 — Check the schema before a worker starts polling

- Objective: direct worker launch and restart fail before constructing services, registering or polling if required migration head cannot be verified.
- Base: GitHub main `0a5e5bab2684884effd10b22d74194eb2f1b2247`, prior successful [CI 50403798166](https://github.com/rumman52/Shuddho/actions/runs/50403798166).
- Work branch: `fix/staging-worker-schema-readiness-20261219`; draft PR. Exact final head and CI belong in its body.
- Reuse: the existing read-only `services.coworker.migrate.check` and sanitized database readiness error. Do not create a new migration path.
- Reproduction: two added startup regressions failed because worker construction occurred before schema verification; Render preDeploy alone does not cover direct launches/restarts/external workers.
- Fix: run the canonical check via `asyncio.to_thread` prior to client construction/Temporal polling, fail closed on incompatible schema, redact unknown connection errors to type only. Keep only actual PostgreSQL rehearsal cases gated by the disposable service requirement; the independent URL/major mismatch tests now run without PostgreSQL.
- Acceptance: stale 0072 schema rejected, byte comparison unchanged; no Temporal connect, no worker registration; database connection failure sanitized; five existing drain/shutdown behaviors preserved.
- Focused local verification: 26 passed, 2 skipped (actual PostgreSQL integration cases unavailable locally). Prior base [PostgreSQL job 155512706756](https://github.com/rumman52/Shuddho/actions/runs/50403798166/job/155512706756) passed PG17/18 both-parent rehearsals, isolated archive and extended PostgreSQL integration tests; not verification of this new head.
- Schema: no migrations, roles, data or flags changed. PostgreSQL 17/18 final-head CI must run; hosted applied revision is unknown.
- Hosted prerequisites: staging database reported INACTIVE, startup logs show sanitized OperationalError; no persistent worker in scoped Render inventory. External worker availability, role grants, storage isolation, runtime identity and real restore/restart remain unverified.

| Level | Status |
| --- | --- |
| Implemented | Source guard and regressions |
| Repository-verified | Focused checks pass; final-head CI pending |
| Staging-verified | No |
| Production-qualified | No |
| Activated | No |

- Rollback: do not stamp or bypass a schema mismatch. Restore the previous compatible candidate only with separately approved rollout authority; keep capabilities disabled.
- Next action: staging owner must authorize recovery of the isolated database, verify observed revision with the runtime role, use existing migration rehearsal and freeze scripts, then confirm an authorized matching worker before Day 2 recovery evidence collection.
