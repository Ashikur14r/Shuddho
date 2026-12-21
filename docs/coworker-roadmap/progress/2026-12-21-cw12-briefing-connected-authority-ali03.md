# CW-12 / EV-06–08 — Revalidate connected briefing authority at new effects

- Base: `a55d4f8f746fac0adbc919b78edfe522bdd86632`; preserve atomic weekly admission, immutable occurrence/run pins and replay-safe completion notices.
- Branch: `ali03/weekly-read-authority-20261221`; exact head and checks in PR.
- Root causes: general briefing admission accepted expired subscription rows; admitted briefing validation did not include connected read authority before new planner/task effects. Locking SELECT of previously loaded grant/connection entities could retain stale ORM state after committed revocation. Holding the account lock while waiting for a connector lock could invert audit/FK lock order.
- Solution: require current owner-bound subscription, exact immutable admitted grant selection, existing deterministic permission gateway checks at final admission/new planner/task/publication boundaries. Refresh grant/connection rows under locks; only new briefing guard uses NOWAIT connector locks to roll back and allow bounded existing retry. Optional missing calendar stays empty; future language/scope edit does not alter an admitted run; explicit revocation stops new effects.
- Regression: expired calendar admission and two SQLite / two PostgreSQL stale grant/connection cases reproduced failure. Disposable PostgreSQL 17.12 gateway verification: 5 passed, zero skips or failures, including stale identities, NOWAIT locks and prior snapshot serialization.
- No schema change, new scheduler or provider, hosted mutation or external send. Exact weekly tests and final-head CI in PR. Recheck actual provider timing, claim retries, privacy and full synthetic owner qualification on matching approved staging.

| Level | Status |
| --- | --- |
| Implemented | Yes, bounded connected-read authorization fence |
| Repository-verified | Local focused source/PG checks; exact head CI pending |
| Staging-verified | No |
| Production-qualified | No |
| Activated | No |
