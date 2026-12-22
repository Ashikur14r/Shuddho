# Competition demonstration: staging-only colocated Python processes

- Objective: prepare a zero-additional-hosting-cost, attended demonstration of the existing API and Temporal worker on the existing Free Render web service, with the existing Supabase staging database, Auth and private storage. This is **not** a replacement for the persistent PA-10 worker or a production qualification.
- Dependency evidence: existing staging service only; no hosted worker. Existing stage database is 0070 and exact candidate expects 0073. A verified original backup, migration approval, matched runtime and protected credentials are still prerequisites.
- Base: reviewed main observation 19087b91d8337dd399d24d5df2081eb873d5ef54.
- Existing interfaces: `staging_prerequisite_preflight.validate(..., credential_scope="hosted")`, `services.coworker.migrate --check`, `services.coworker.worker`, Uvicorn and authenticated v3 manifest. No new orchestration, queue, ledger, scheduler, auth provider, or migration.
- Files: new opt-in script and isolated process tests only; regular API/worker start commands and production configuration unchanged.
- Acceptance: reject non-staging, unpinned credentials, missing model, disabled cohort, oversized concurrency or consequential execution flags; do not launch after failed migration check; stop the pair on either unexpected exit; forward operator shutdown and bound drain. The processes use the same locked installation.
- Scope: one or two approved synthetic owners, at most one active task/run per owner and one concurrent provider call across workspaces. No real external actions, Fly isolated repository execution, sandbox execution or automated repair on this constrained instance. These require separately qualified infrastructure. No app/provisioning/provider side effects in tests.
- Rollback: remove the demo opt-in and restore the preexisting API-only start command with a compatible schema/source and explicit activation settings. Rolling back Render does not reverse the database migration.

## Operator steps (not applied by this task)

1. Keep `shuddho-api-staging` on Free and automatic deploy off. Complete original-state backup and migration separately per [controlled staging backup and restore](../../CONTROLLED_STAGING_BACKUP_RESTORE.md). The existing Supabase project is the source; the private PostgreSQL archive helper restores in a disposable local PostgreSQL cluster with no TCP listener. No new paid database is required. Do not attest or seed without real backup evidence.
2. After exact candidate code review and CI, validate the hosted staging DSN, Auth issuer, private S3 pair and TLS Temporal endpoint in protected settings. Supply `DEEPSEEK_API_KEY` privately. The checked-in preflight pins Supabase staging destinations. Do not copy provider, storage or DB credentials into source, the frontend, or logs.
3. Use reviewed existing feature gate dependencies for Chat, Coworker, basic Fly proposal generation and review-only automation. Require a synthetic-account cohort. Keep external action and isolated execution flags off; configure real provider/service credentials and authorization separately. The launcher does not relax feature requirements or export a fake worker status.
4. For this demo only, set the following non-secret values on the existing **staging** service (do not deploy until prerequisites pass):
   - `SHUDDHO_COMPETITION_COLOCATED_WORKER=true`
   - `SHUDDHO_COWORKER_ENABLED=true`
   - `SHUDDHO_COWORKER_COHORT_ENFORCED=true`
   - `SHUDDHO_COWORKER_COHORT_ACCOUNT_IDS`: reviewed one or two synthetic account SHA-256 identifiers only
   - `SHUDDHO_COWORKER_ACTIVE_TASKS=1`, `SHUDDHO_COWORKER_ACTIVE_AGENT_RUNS=1`
   - `SHUDDHO_PROVIDER_MAX_CONCURRENT_CALLS=1`, `SHUDDHO_PROVIDER_MAX_CONCURRENT_PER_WORKSPACE=1`
   - `SHUDDHO_LLM_PROVIDER=deepseek`, reviewed `DEEPSEEK_MODEL`; keep normal provider budget settings.
5. Use pinned dependency build `pip install uv==0.7.22 && uv sync --frozen --no-dev --extra coworker`. The Render start command for the exact reviewed candidate is `exec uv run --no-sync --extra coworker python -m scripts.competition_staging_supervisor`. The script only checks the real migration revision; it does not modify the schema. Use the real `/health` endpoint plus authenticated v3 runtime manifest/healthy worker inventory, one synthetic Chat reply, one Coworker artifact, an authorized basic Fly proposal, and one review-only automation occurrence. Monitor actual memory, CPU, worker liveness, restart recovery and model errors. Do not claim success if any fail.

The Free Render service's observed CPU limit is 0.15 and RAM limit is 512 MiB; API-only idle memory samples were about 151–153 MiB. This does **not** establish that the two processes fit under real workload. Free web services may suspend when idle; scheduled jobs cannot be guaranteed to execute unattended. Do not attempt to evade the platform's idle policy. If the demo launch fails due to memory/CPU or sleep, use an approved external always-on Linux host with the same exact runtime build identity and existing private credentials, or a paid persistent worker only after explicit authorization. Supabase Cron/Edge Functions are not a drop-in Temporal Python worker host.

## Completion evidence

| Level | Status | Evidence |
|---|---|---|
| Implemented | source only | opt-in launcher, pinned preflight, real process tests |
| Repository-verified | pending CI | local stdlib process tests passed; full CI required |
| Staging-verified | blocked | verified backup, migration, exact candidate CI, hosted credentials and actual workload required |
| Production-qualified | no | free co-hosting deliberately not qualified |
| Activated | no | no service settings or resources changed |
