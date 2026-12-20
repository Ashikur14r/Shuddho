# EV-03–08 — Pin failure admission and independent development review

- Objective: one immutable experiment/bounded candidate budget per owner and pinned failure; no identity-alias self-review.
- Base: `bfe42989a274ca798f7cef7df9b45979609a2bab` (main, CI 50658023359 passed).
- Work branch: `codex/ev03-pinned-failure-review-20261221`; exact head and checks in PR.
- Reuse: EvolutionIntake, existing Account lock, experiment contract and draft handoff.
- Root causes: receipt digest included observation timing, permitting multiple experiment/candidate budgets for one pinned failure; generic handoff compared GitHub login casing literally.
- Scope: owner-scoped exact receipt replay, same-case/revision/blob conflict, normalized reviewer separation. No migration, new worker, provider, CI workflow, or production registration.
- Regression: concurrent different receipts yield one experiment; exact replay retains candidate history/budget; another owner or source revision remains independent; case-alias review denied.
- Local verification: `uv sync --frozen --group dev --extra coworker`; focused intake and handoff tests 58 passed, 1 PostgreSQL-only skip; SQL dialect compilation checked. Disposable PostgreSQL server not available locally. Final head CI and independent human review required.
- Safety: development-only state, no external Fly execute, provider transaction, merge, secret/config change, or promotion. No new paid infrastructure.

| Level | Status |
| --- | --- |
| Implemented | Yes, bounded source changes |
| Repository-verified | Local focused checks passed; exact-head hosted CI pending |
| Staging-verified | Not established |
| Production-qualified | No |
| Activated | No |

Remaining: exact-head CI; PostgreSQL race and Temporal process-loss evidence; authorized sanitized unresolved failure, isolated Fly trial and negative control, one draft readback and independent human review. Package 05 owns shared workflow test registration. Preserve existing `DevelopmentResumeWorkflow` opt-in isolation; never register it on production worker.
