# EV-05 Durable Publication and Feedback Plan

Date: 2026-12-13
Status: in progress
Implementation branch: `feat/evolution-ev05-durable-publisher-20261213`
Base dependency: PR #1087, `feat/evolution-development-lifecycle` at `6b696c3544a5541c7bb07852a80fb0dbc84a0cd7`
Main at start: `7ea22d9146445ea70fe3dbb3ddb7992354bb3f3d`

## Scope

Complete the missing EV-05 publication lifecycle while preserving the existing EV-03 Fly repair evidence, EV-04 comparator and read-only GitHub integration.

### Architecture decisions

1. Reuse the existing development-only `EvolutionExperiment` candidate record as the durable publication claim. Store the claim inside the selected candidate's integrity-sealed JSON; do not create another run/action/notification ledger or a database migration.
2. Do not repurpose `ExternalAction`: it is bound to end-user provider Connections (Google, Microsoft, LinkedIn and OpenTable), while repository publication is a separate, narrow engineering-host capability. The GitHub read integration remains read-only.
3. Add repository name, approved path set and a canonical scope digest to the immutable handoff. Bind the claim to owner, experiment, candidate, repository ID/name, base ref/SHA, head ref/SHA, patch/evaluation digests, reviewer identity/decision/expiry and scope digest.
4. The trusted publisher is injected as a one-operation `create_draft_pull_request` capability outside Fly. It is default-off, cannot merge or release, and receives no candidate-worker credentials. It must re-read the repository, base, branch, diff and all-state PR list immediately before the write.
5. Treat an ambiguous write response or expired publisher lease as reconciliation-required, never as permission to blindly POST again. A matching open draft is adopted; closed, merged, moved-base, moved-head, duplicate or ambiguous PR state blocks publication.
6. Extend the read-only CI observer with exact-head trusted review-comment feedback. Distinguish technical test failure, review feedback/block, stale attempt, pending/inconclusive evidence and unavailable operator credentials. Only eligible current-head feedback can authorize one correction attempt.
7. Reuse the existing two-candidate Evolution budget. Repeated identical feedback is idempotent; a second distinct correction request or exhausted candidate budget is rejected. Any changed candidate must repeat tests, independent evaluation and review before publication.

## Test plan

- Handoff binds repository identity, permitted paths and scope digest; mutation or path expansion invalidates it.
- One publisher wins an atomic claim; a concurrent publisher receives busy and cannot write.
- An accepted PR with a lost response is found by all-state readback and adopted without a second create.
- Process interruption/expired lease requires reconciliation; absence after an uncertain request does not authorize retry.
- Base/head drift, missing branch, closed/merged PR and multiple matching PRs do not publish.
- Re-read immediately before create catches a moved base and prevents the write.
- Review comments are accepted only from trusted reviewers, on the exact current head and within approved paths; stale/out-of-scope/untrusted comments are ignored.
- CI governance failures, stale attempts and unavailable credentials never become product defects.
- Eligible test/review feedback creates one correction checkpoint; identical repeats are idempotent and exhausted retries are rejected.
- Final PR is draft-only; no merge, deployment, live staging, provider experiment or credential expansion.

## Execution notes

- No local clone was available: the container could not resolve GitHub. Use a dedicated GitHub branch and GitHub Actions as the remote test runner; do not provision a paid sandbox.
- No subagent tool is available; execute inline and perform a separate self-review pass. Human review remains pending.
- Keep #1087 as an explicit unmerged dependency at the SHA above. Reuse #1086's read-only observer at its reviewed source SHA and include the exact dependency in the PR description.
- Preserve #1089 as the product-generated Writing patch; do not duplicate its source change.
