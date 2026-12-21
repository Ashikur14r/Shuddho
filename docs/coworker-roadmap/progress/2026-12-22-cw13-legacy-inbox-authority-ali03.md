# CW-13 — Preserve notification visibility across grouped and ungrouped inboxes

- Objective and user-visible behavior: ungrouping a notification digest must not expose content after source revocation, opt-out, expiry or a future visibility time. Reading a known unavailable notice must not resurrect it or alter its outbox.
- Dependency tasks: CW-12/13 completion and notification fences are already in main; #1142 addresses staging read-event evidence, #1144 addresses weekly briefing authority. Neither changes the notification repository. Their test edits are independent.
- Base branch/SHA: main `a55d4f8f746fac0adbc919b78edfe522bdd86632`.
- Work branch: `ali03/proactive-delivery-followup-20261222`; exact head and CI in PR.
- Existing interfaces: `NotificationRepository.notifications`, `mark_read`, and digest read/list; reuse the existing shared source and consent predicates, state and owner checks. No new endpoint, scheduler, table, setting or external delivery route.
- Exact files: `services/coworker/notification_repository.py`, `tests/test_automations.py`, `tests/test_connector_reads.py`, this task note. Existing response fields, inbox limit/order, source-less eligible ordinary notices and private history stay compatible.
- Root cause/reproduction: raw list excluded expired/pending records but omitted visibility, preference and source validation; raw mark-read accepted every owner-known record. An actual revoked connector grant left a notice visible in raw list while digest returned none. A real authenticated opt-out fixture returned two raw notices and both read POSTs returned HTTP 200 instead of 404.
- Acceptance: unavailable raw notices are omitted and read fails without state/timestamp/outbox mutation; matching authorized ordinary and grouped notices remain visible; repeat read preserves the first timestamp; second owner denied; no added push or send.
- Transaction boundaries: reuse account→notice locking from digest read for single read. No schema or runtime feature/worker registration changes. Existing source validation and outbox delivery/claim behavior retained. Existing PostgreSQL contention risks in worker multi-table claims still require real integration evidence; no concurrency qualification inferred from local SQLite.
- External prerequisites: approved synthetic owners, exact matched staging API/worker, migrated DB and separately scoped staged evidence. The raw inbox is a visibility projection, not an independent persisted-notice or transport count.
- Rollback: revert this bounded patch. No deployment, merge, paid provisioning, external sends or activation performed.

## Completion evidence

| Level | Status |
| --- | --- |
| Implemented | Yes — legacy inbox shares digest eligibility |
| Repository-verified | Focused local tests; exact-head CI pending |
| Staging-verified | Pending matched candidate, approved synthetic device and source |
| Production-qualified | No |
| Activated | No |

- Independent review: approved bounded code; no conflicting file hunks with #1144. Residual worker-claim contention, concurrent subscription-only revocation and operated evidence remain separate.
- Exact-head CI and final test counts: PR body.
- Next action: run exact-head checks, retain both existing direct and new eligibility assertions, then perform separately authorized synthetic read/quiet-hours/revocation and natural schedule evidence once Package 01 supplies matched staging prerequisites.
