# CW-01 / TX-04: Withdraw a queued transaction before provider dispatch

- Objective: prove a previously approved provider action does not execute after
  the owner cancels the transaction or disconnects its provider before claim.
- Baseline: `88998f7c5c414c5b282f56f4a89ceace4ce7a08f`. The mandatory safety
  suite covered expiry and replays, and the existing transaction cancellation
  regression cancelled before approval. This adds the missing queued-action
  check through the worker and its reconciliation projection.
- Work branch: `work/rukh04-transaction-withdrawal`. Reuse the existing
  transaction, approval, credential, worker and simulated HTTP boundaries.
- Both cases require durable approval and a queued action before withdrawal.
  Repeated worker delivery must leave the linked transaction and action
  cancelled, with zero HTTP provider requests, zero applied sends and no
  receipt. The action must not be claimable again.
- Verification: run the mandatory Transaction safety suite with frozen
  dependencies. See the PR for local results and exact-head CI.
- Scope: test-only, synthetic owner and provider. No provider registration,
  credential, rollout, migration, activation, or production behavior changes.
  The check does not promise cancellation after an actual provider submission.

| Level | Status |
| --- | --- |
| Implemented | Queued withdrawal regressions for both owner choices |
| Repository-verified | See exact-head PR checks |
| Staging-verified | Not tested on hosted infrastructure |
| Production-qualified / activated | No |

Next: qualify each separately approved provider in staging. Keep uncertain
send outcomes unresolved without authoritative evidence, and keep shopping
and travel disabled.
