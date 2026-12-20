# PA-10 / CW-12 — Daily natural-schedule receipt custody

- Objective: verify two distinct natural daily briefing outcomes against authenticated owner-scoped records before a pause; keep earlier private output immutable and preserve original receipts.
- Base: `bfe42989a274ca798f7cef7df9b45979609a2bab` (main; CI 50658023359 passed).
- Branch: `codex/pa10-daily-receipt-custody-20261221`; final SHA and CI in PR.
- Reuse existing scheduled-profile probe, two-day gate, paused-opportunity collector and owner-scoped API. No new scheduler, database migration, or evidence ledger.
- Root causes: offline self-consistent but mismatched receipt IDs/pins could pass before POST; no prior artifact byte readback; derived output could alias input; claimed verified_at not bound to persisted completion time.
- Changes: pre-pause exact occurrence/run/notice identity, revision, due time, run-completion time and document/version map readback; fresh destination recheck immediately before POST; private canonical artifact bytes checked against metadata hashes, exact task/language/manifest/output cardinality; second day re-reads the first run and compares artifact IDs/hashes. Gate flags missing legacy artifact evidence instead of falsely certifying it. Reports cannot replace input receipts; pending observer gives UTC/Dhaka next check and resume guidance.
- Local tests: `uv run --frozen --extra coworker pytest -q --tb=short tests/test_staging_day7_two_day_gate.py tests/test_staging_pa10_scheduled_profile.py tests/test_pa10_staging_evidence.py`: 441 passed, 0 skipped/failures. `git diff --check` clean; independent review.
- Safety: no host mutation executed. A file can still race the final destination stat and network POST; exclusive publication prevents overwriting competing evidence, so operator must maintain exclusive custody of receipt paths. Legacy v4 may validate structure but cannot claim artifact proof. Human review of edited-source meaning and independent natural Temporal origin remain separate.

| Level | Status |
| --- | --- |
| Implemented | Yes, bounded collector/gate improvements |
| Repository-verified | Local focused checks passed; exact-head CI pending |
| Staging-verified | No new hosted evidence |
| Production-qualified | No |
| Activated | No |

Prerequisites: package 01 exact staging candidate, reviewed backup/migration plan, matching worker and API, authorized synthetic owner and selected source/edit, two actual consecutive natural daily firings and next paused due plus full catch-up (3,600 s). No actual time can be inferred absent approved prepared schedule/receipts. Never use manual triggers or mocked clocks as operated proof.
