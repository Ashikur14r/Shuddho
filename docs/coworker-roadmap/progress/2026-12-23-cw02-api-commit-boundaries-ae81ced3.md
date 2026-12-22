# CW-02: Prove transaction API recovery on both sides of commit

- Objective: show one inert transaction draft after recovery, whether the API
  exited immediately before the create commit or immediately after it.
- Baseline: `ae81ced3cdacca31b6dc7a3b1bdb4b7da163171b`. The controlled HTTP
  process test on main interrupted only after the create had committed; the
  roadmap also calls for proving recovery of an uncommitted request.
- Work branch: `work/rukh-04-qualification-evidence`. Reuse the disposable API,
  real repository transaction, authenticated public route and loopback observer.
- Contract: before-commit interruption happens after a flush and verification
  of the draft inside the transaction, but before commit. A separate process
  observes zero committed drafts; the first retry creates one. After-commit
  interruption leaves one committed draft; retry returns that same ID. Then
  an exact replay returns the same ID, changed terms conflict and the observer
  stays at zero provider dispatches and mutations throughout either case.
- Evidence: each case emits a `transaction_case` JUnit property with the
  before/after draft and provider counts, database dialect and source revision.
  These are synthetic process cases and do not qualify any operated provider.
- CI: `uv run --frozen --extra coworker pytest tests/test_transaction_chaos_temporal.py
  -q -rs -o junit_family=xunit1` with the existing disposable PostgreSQL and
  Temporal CI configuration. See the draft for exact-head results.
- Safety and rollback: test harness only; no production code, API contract,
  migration, credentials, registration, grants, gate or feature flag changed.
  Shopping and travel remain default-off.

| Level | Status |
| --- | --- |
| Implemented | Controlled before-commit and preserved after-commit coverage |
| Repository-verified | See exact-head CI; SQLite is not PostgreSQL proof |
| Staging-verified | No staging fault or provider call performed |
| Production-qualified | No |
| Activated | No |

Remaining operator work: independently audited staging evidence for the
reviewed release; authoritative Microsoft outcome handling remains separate
from the existing no-blind-resend policy; Gmail and OpenTable need approved
synthetic provider runs; Shopify remains sandbox-code-only and travel remains
unregistered.
