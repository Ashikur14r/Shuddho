# V-01 / Pass A: Required Evolution and operator owner-binding CI

- Baseline: main `e9f121eb448ce915024399b65f8747250eb096a5`; branch
  `work/rukh05-required-evolution-coverage`. No competing open PR was found.
- Reproduction: the [audited lightweight job](https://github.com/rumman52/Shuddho/actions/runs/50403798166/job/155512706550)
  omitted three modules and skipped two owner-binding cases without Temporal.
  The audited heavy job and current Coworker workflow did not name any of the
  four modules. The new CI contract test failed on the missing step.
- Change: the existing full Coworker job now runs all four explicit paths with
  its locked runtime, Temporal opt-in and disposable service configuration.
  One fresh JUnit report is checked for each module and kept even on failure.
  No existing test, native ruleset, credential, required check or release gate changed.
- Verification: the focused governance, release and validator sweep passed
  1,152 local tests with zero skips. The local Temporal-enabled run passed
  34/34 cases: weekly readback 1, Evolution recovery 3, workflow 10, and
  operator owner binding 20 (including both backup/recovery checks). All four
  module checks passed against the same fresh report. See the PR for exact-head
  hosted CI. Local tests are not release proof.

## Separate decisions

**CI coverage:** implementation present on this branch; the four module gates
must all pass on the exact PR head before calling it repository-verified.

**Private pilot: NO-GO.** This is an evidence-based hold, not a signed Day 10
decision, a deployment authorization or a change to current authority.

| Gate | Required | Observed / missing | Next owner and action |
| --- | --- | --- | --- |
| V-01 native policy | Three strict Actions checks, no bypass, current-head review, resolved conversations, independent controls | 1/3 required checks publicly observed: `test-and-build`. Exact-main audit in ordinary CI is a different policy. No fresh complete release-policy attestation here. #1120 closed unmerged. | Repo administrator: keep the existing check, add `coworker` and `ci-merge-gate`, verify review and bypass settings, then run authorized release audit and non-mutating controls. |
| Evaluation custody | 40 frozen development IDs and 40 unseen evaluation IDs, with exposed cases replaced | Independent private custody not verified; no holdout opened or copied. See #665. | Owner D: replace exposed cases, freeze the sets in separate custody, and attest allocation. |
| Day 8 economics | Two approved profiles, 80 original attempts across the same 40 cases, priced usage and bounded latency/quality | No admissible fresh runs established for this candidate; cost and latency denominators unknown. | Evaluation owner: approve policy, identities, budget and provider access before running. |
| Exact release identity | Same API, worker, editor, schema, images, queue, model, 43 frozen flags plus canonical-only relevance off | No qualifying integrated identity. Staging Render is `0e0b662f`; staging schema is `0070`; Vercel revision was not verified through the connected account. | Staging operator: verify protected backup/restore and read back the matched release without enabling excluded capabilities. |
| Planner and quality | Canonical thresholds, including 100% checks where configured | Current frozen-release live results unavailable; no provider calls were made. | Evaluation owner: run the established harness only after authority and release binding. |
| Day 9 independent holdout | 40 unique first attempts, 80 blinded ratings, at least 36/40 overall and 9/10 per cell, all security verdicts true | No verifiable candidate-bound denominator; independent competitor access unconfirmed. | Owner D and two independent judges: run blinded scoring and adjudicate, preserving failures. |
| Operated recovery and capacity | 20/20 independent recovery/security cases, final golden rerun, rollback proof and measured service windows | No operated candidate-bound suite established. Transaction and CI evidence are separate; no availability claim. | Staging operator and reviewer: operate recovery and measure availability, completion and scheduled timeliness independently. |
| Day 10 approvals | Unexpired release-bound Founder and Owner C approvals and separate pilot authority | Not verified for a frozen release. | Founder and Owner C: review authentic inputs and issue independent exact-release approvals or leave the hold. |

Stop or roll back under the release operator's existing authority if the
candidate identity drifts, an isolation/security case fails, or the agreed
service thresholds fail. No pilot enrollment, deployment, telemetry activation,
credential change or merge was performed by this task.
