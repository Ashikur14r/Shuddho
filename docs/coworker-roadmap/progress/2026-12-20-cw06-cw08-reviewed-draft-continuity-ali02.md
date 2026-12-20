# CW-06/CW-08 / EV-01–02 — reviewed multilingual draft continuity and source fences

- Objective: one owner-reviewed Bangla/Spanish request admits one private draft run, recovery reuses it, a requested tone revision is independently admitted with the selected original artifact, and stale context cannot authorize new tool or child-task publication.
- Dependencies: #731/#732, merged #1092/#1101/#1111/#1109; preserve existing deterministic routing, Temporal, review digest, outbox, private storage, writer and memory/version repositories.
- Base: `dd39343f23a457dd81e10b1b2b6130f92ff77ac6`; branch: `fix/core-reviewed-draft-continuity-20261220`.
- Files: `services/coworker/{agent_router,agent_repository,agent_runtime,context,repository,runner}.py`, `tests/{test_core_agent_router,test_conversation_reviewed_briefs,test_day5_inflight_memory,test_rukh_reviewed_journey}.py`, this note.
- No new schema, API endpoint, provider, workflow orchestrator, approval or capability flag.
- Reproduced boundaries: the exact unsent Bangla reminder draft was misrouted to Automation, equivalent English/Spanish drafts unsupported; selected previous artifact was absent from the draft-model payload; legacy source pins were skipped on new child publication; selected-memory correction after planner result could allow new tool claim, child admission, receipt or run completion; revoked source could stop failure cleanup.
- Solutions: narrowly identify explicit unsent reminder-draft purpose, preserve actual scheduling/send/transaction routes, reuse existing document tool; pass only verified, bounded selected artifact source text and provenance to writer; use existing conversation/memory authorization checks before fresh task/invocation admission, receipt and terminal publication. Keep committed historical replay and independently authorized actual provider receipts recordable. Failure cleanup reads trusted owner identity without reloading revoked context.
- Acceptance: synthetic Maya/BDT 300/31 Dec 2026 BN→EN and ES→AR (RTL DOCX) real API/repository/worker export; cancellation after committed model draft and replacement worker object; same logical run on replay, distinct tone revision, byte/SHA verified TXT/DOCX/PDF via owned content route, 404 foreign owner, no ExternalAction. Deterministic fake inference only.
- Memory: same synthetic conversation/request with unselected, v1 and corrected v2 pins gives separate review digests and observed synthetic planner claims. Reject stale fresh effect; preserve already completed historical receipt/outbox replay; reciprocal synthetic A/B private output/download checks.
- Focused evidence: router 61 passed; admission/source checks 3 passed; two exact synthetic multilingual recovery journeys passed; earlier baseline 110 passed; memory baseline 80 passed; broad runtime/memory suite 90 passed before final narrow checks; full Day 5 file 14 passed before final legacy regression, final legacy regression passed; dedicated PostgreSQL-only lock tests skipped (no disposable DB).
- Review: independent reviewer identified failure-settlement and child-admission race; reproduced and fixed. New checks share known lock ordering; PostgreSQL concurrency and lock contention must still be tested. Corrected source cannot retroactively retract already completed authorized effects; fresh search reservation now rejects a prior correction (2 positive/negative regression cases passed); an operation already legitimately reserved or in flight must still settle honestly, and actual dispatch timing remains unqualified. Do not claim live provider cancellation.
- Rollback: revert bounded code patch. Preserve all existing source readers/history and human approval protections; legacy deterministic plan path is unchanged.
- External prerequisites: matched staging release + active worker, database, identity/private storage, reviewed provider access. Model and browser quality, actual process-kill recovery, four golden runs and 40 first attempts remain operated evidence, not proved by simulations.
- Out of scope: scheduling, holdout evaluation, deployment, paid infrastructure, send/transaction, activation.

| Level | Status | Evidence |
| --- | --- | --- |
| Implemented | Yes | Bounded reviewed-journey and source-fence regressions |
| Repository-verified | Focused local | See test commands/counts and exact-head PR CI |
| Staging-verified | Blocked | No matched staging identity/operated receipts |
| Production-qualified | No | No independent live acceptance |
| Activated | No | No hosted writes |

Next: review final-head CI, run disposable PostgreSQL concurrency and actual worker replacement under frozen staging; collect per-run private evidence without sending any message.
