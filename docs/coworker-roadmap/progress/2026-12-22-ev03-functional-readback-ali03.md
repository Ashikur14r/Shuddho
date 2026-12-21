# EV-03–06 — Require functional reproduction in Fly readback

- Objective and user-visible behavior: a development readback must not report successful failure-to-fix evidence if the baseline produced a test execution error rather than an observed functional mismatch.
- Dependency tasks and current evidence: reuse the existing trusted stdio supervisor receipt, whose counts distinguish nonzero process exits (errors) from successful exits with mismatching output (functional failures). The existing pinned trial validator already refuses any execution errors. The readback adapter did not apply the same boundary.
- Base branch/SHA: main `a55d4f8f746fac0adbc919b78edfe522bdd86632`.
- Work branch: `ali03/evolution-functional-repro-20261222`; exact head and CI in PR.
- Existing interfaces: `scripts.evolution_agent_adapters.fly` and its receipt checker; existing `fly_stdio_profile` and pinned `evolution_fly_trial` remain unchanged.
- Exact files: adapter, its existing test module and this task note. No schema, signature, evaluator suite, worker registration, workflow history or dependency changes.
- Acceptance: a functional mismatch on the baseline followed by a clean candidate with the same protected inventory continues to pass. A baseline consisting solely of execution errors, or errors mixed with genuine mismatches, cannot establish an original functional failure even if the candidate passes.
- Reproduction: both new parametrized regression cases failed on main because the adapter computed `failures + errors` as one failure count. The fix requires zero execution errors and separately checks functional mismatches, matching the pinned trial's error-free evidence requirement.
- Tests: use existing frozen Coworker development dependencies; no network in the adapter tests.
- Safety: do not broaden authorization, change model/skill/evaluator scopes, retry provider effects or perform external writes. No hosted trial or draft publication through Evolution, hosted worker registration, merge or activation.
- Rollback: revert the bounded adapter/test change. No runtime gates or database compatibility changes.
- External prerequisites: a separate authorized pinned unresolved failure in the isolated development execution boundary, true receipt custody, negative control and independent review before declaring a full operated repair cycle.

## Completion evidence

| Level | Status |
| --- | --- |
| Implemented | Yes — bounded development-readback check |
| Repository-verified | Local adapter module passed; exact-head CI pending |
| Staging-verified | Not established |
| Production-qualified | No |
| Activated | No |

- RED: two expected failures (`original_failure` was true for an execution-error baseline). GREEN: 55 adapter tests passed, zero failures or skips.
- Exact-head CI links: pending PR.
- Residual risks: this is adapter contract evidence, not a fresh operated Fly repair or independent CI/review evidence. The evaluator relies on authenticated trusted-host readbacks; it is not itself a provider authenticator.
- Next exact action: review the small diff, publish a draft engineering PR and inspect checks. Keep actual repair-cycle qualification blocked until its separately authorized evidence is available.
