# EV-03–05 — Worker integrity diagnosis candidate (review-only engineering draft)

- Base: `bfe42989a274ca798f7cef7df9b45979609a2bab`; exact head and CI in PR.
- Root cause: the existing pinned diagnosis mapping returns None for two genuine sandbox integrity failure codes; these are worker failures, not product/model failures.
- Reuse the existing Evolution pinned proposal, not a new evaluator or agent runtime. The only candidate code/test delta is the two classifications and the new regression test. Preserve all other classifications and unknown error behavior. This note is engineering custody, outside the evaluated candidate patch.
- Evidence: GitHub exact-head CI #1131 run 50683385063, artifact 17388219924; archive digest `173028b49f88e93428ab52c6c6b799ee409315d8e1546e7c72befd143fe463ab`. `worker_integrity_unclassified` current source matches pinned blob; baseline fails two protected cases, first candidate fails one, second passes all five; forged positive control fails. Real isolated image/bubblewrap worker with cleanup verified, controlled replies.
- Existing `verified_proposal` independently validates the exact source, snapshot and receipt digests; patch SHA-256 `671edef2192c9f07f97f28637eba619d6debd296980c1608e0fb688c99ba8e32`.
- Local clean worktree RED: one regression failed on unmodified source. GREEN: five related tests passed; diff check clean. New test: `tests/test_evolution_worker_integrity.py::test_worker_integrity_errors_are_not_product_failures`.
- User-directed review-only engineering delivery, not a claim that Evolution's durable publisher executed, that a reviewer approved its binding, or that a hosted trial occurred. No production registration/config/merge, deployment, external transaction or migration.

| Level | Status |
| --- | --- |
| Implemented | Candidate source and regression |
| Repository-verified | Focused tests pass; exact-head CI pending |
| Staging-verified | No |
| Production-qualified | No |
| Activated | No |

Next: exact-head CI, independent human review of candidate and separate durable Evolution publisher evidence if authorized. Keep all privilege boundaries unchanged.
