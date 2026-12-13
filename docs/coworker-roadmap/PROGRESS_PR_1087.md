## 13 December 2026 - Isolated Evolution repair trials

`feat/evolution-fly-repair-trials` depends on #1087 at `8f7d19500c0f7b51923feba30d4605202f861dbd`.
The existing fixed image qualification lane runs two five-case Python stdio suites.
Test a real mixed-language normalization defect and unclassified worker failures.
Use two source-pinned deterministic edits at most. Keep expected answers and the
receipt validator outside the child. Reject changed snapshots or inconsistent receipts.
The development output is a reproducible source/test patch requiring separate review.
Local Fly tests passed 229, one AppArmor parser skip. CI must prove image execution.
No production registration, permissions, holdout, release or deployment changes.
Revert this PR to remove the optional development fixtures. Next verify the CI
artifacts and materialize the exact selected patches on separate review branches.

## 13 December 2026 - Evolution development evidence and finite checkpoints

Branch `feat/evolution-development-lifecycle` from `7ea22d9146445ea70fe3dbb3ddb7992354bb3f3d`.
Adapted #1084 at `a9cecc01e685deda40dc4b6014d4de28029b9f56`. Its 0074 application
migration conflicts with multiple 0073 release contracts. Keep the experiment model in
separate development metadata. Provision its table explicitly in a disposable development
database with test accounts, never during application startup. No release changes.
Development-only intake binds approved digest, exact source and structured diagnosis.
Row-locked checkpoints share two patch slots across repairs and CI correction. A disabled
Temporal observer consumes opaque references from a trusted lookup and stops at review.
It does not grant approval. Proactive checks the four-file task summary count.

Initial missing intake and four invalid artifact summaries reproduced. Independent review
found stale candidate, exhausted rejection and stored identity/diagnosis bugs. Regression
tests now cover each. Local focused intake, adapter, workflow, migration and quality checks
passed 162/162. Temporal sandbox import passed. A 40/40 development-only calibration of
reference outputs is not model evaluation. No hosted execution, provider, promotion,
staging or production qualification. Source only, disabled. Next connect approved
snapshots to isolated Fly experiments. Revert source to roll back and retain development
evidence separately. Exact head and checks are recorded on the draft PR.
