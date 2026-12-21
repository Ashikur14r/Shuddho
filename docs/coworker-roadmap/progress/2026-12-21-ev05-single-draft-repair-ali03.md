# EV-03–08 — Preserve a single draft publication per experiment

- Objective: a distinct reviewed correction may be evaluated but may not create a second draft for the same repair.
- Base: `a55d4f8f746fac0adbc919b78edfe522bdd86632`; preserve pinned failure intake, isolated Fly execution, reviewed candidate and durable outbox contracts.
- Branch: `ali03/evolution-single-draft-20261221`; exact head and checks in PR.
- Root cause: provider readback is per candidate branch. After a verified CI failure, a different candidate branch could have an empty inventory while the earlier draft existed, then open a second PR.
- Solution: enforce experiment-wide single draft claim in existing locked row at claim and submission reservation. Preserve same-candidate retries and uncertain-response reconciliation. A distinct correction remains review-only until a separately authorized exact-existing-PR update host is available. No host write capability added.
- Regression: baseline fake host produced a second draft; candidate denies before any new write and preserves first PR. Adjacent publication, draft delivery, and handoff suite: 88 passed; refined exact regression passed. Independent code review found no new duplicate claim race.
- Recovery fixture: local Temporal test originally failed two cases when spawn startup consumed the crash deadline. Bound startup readiness separately (90s) while retaining the original 30s post-dispatch crash deadline, explicit exit(17), persisted checkpoint and history replay. No workflow semantics or production registrations changed.
- No migrations or hosted Fly execution; this is engineering delivery, not an operated Evolution repair trial. Package 05 must explicitly register the Evolution safety/recovery modules in the mandatory Coworker CI suite and collect zero-skip evidence.

| Level | Status |
| --- | --- |
| Implemented | Yes, draft uniqueness and bounded recovery fixture |
| Repository-verified | Focused local pass; final head CI pending |
| Staging-verified | No |
| Production-qualified | No |
| Activated | No |

Next: authorized isolated real unresolved failure, protected baseline/evaluation including negative control, durable process-loss/replay evidence, exact-commit CI and independent human review. No auto-merge or production authority.
