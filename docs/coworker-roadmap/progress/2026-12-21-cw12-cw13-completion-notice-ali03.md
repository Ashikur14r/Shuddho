# CW-12/13 / EV-06–08 — Completion and notification replay fences

- Objective: preserve one private completion notice per recurring briefing occurrence even if the Agent worker completes before occurrence linkage or admission acknowledgement is lost. Recheck notification consent and time bounds, and validate actual connected-read notice identities.
- Base: `bfe42989a274ca798f7cef7df9b45979609a2bab`; existing weekly atomic-create #1116, owner adapter #1110, and review-only creation #1113 retained.
- Branch: `codex/cw12-cw13-notice-replay-20261221`; exact head and CI in PR.
- Root causes: Agent create/outbox can commit before occurrence.run_id is linked, so early completion callback cannot find the occurrence. Mutable later automation profile could change the replay identity. In-app delivery did not recheck expiry/deferred visibility, and push delivery only checked generic push consent; connected-read evidence expected a completion occurrence FK that actual non-briefing profiles intentionally omit.
- Changes: reuse existing completion enqueue in four link paths while holding automation→occurrence→run lock order; stable ID from the owner-bound admitted automation revision, compatibility fallback only for same revision; per-kind notification permission rechecks at push claim and delivery; expiry suppression/defer lease release; exact deterministic completion and occurrence-linked start IDs for read-event collector.
- Tests: six new cases reproduced all six old failures; profile change before/after completion and replay tests; focused notification/read-event modules (27 passed). Added a real PostgreSQL interleaving regression to existing Coworker suite; collected locally, not operated without a dedicated test DB. Exact combined test counts and CI in PR.
- Safety: no new scheduler, tables, migration, external action, notification provider, hosted operation, or production registration. Existing output-language/read-scope controls unchanged.
- Residual: task does not atomically combine the initial schedule admission transaction and Agent dispatch; concurrent distinct occurrences / pause or revision between those two commits need separate dependency-bound review. Account erasure lock ordering in pre-existing admission paths requires further PostgreSQL evidence. Do not treat local fixture tests as natural hosted firings, real browser push, or all authorization-race proof.

| Level | Status |
| --- | --- |
| Implemented | Yes, bounded completion/delivery and readback fixes |
| Repository-verified | Focused local tests; exact-head CI pending |
| Staging-verified | Pending matched API/worker, consented synthetic sources/device |
| Production-qualified | No |
| Activated | No |

Next: run PostgreSQL interleaving test on disposable CI DB, exact head checks, controlled and natural staging on the matching authorized candidate. Verify Spanish/Arabic content and confidential bytes, no external sends, owner isolation, privacy-gated usefulness/cost. Leave production off.
