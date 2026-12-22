# Competition staging workflow runner-path repair

- Objective: unblock registration of the existing manual staging backup/migration workflow without changing database contents or bypassing release controls.
- Base: main after #1149, merge commit 29fe88f2d15262faccc8c2b1490ea72ec7c2662f.
- Reproduction: Actions run 51037829092 rejected the workflow at line 69: `runner.temp` was used in job-level env, where GitHub does not provide the runner context.
- Change: initialize the runner-local archive root in the first protected job step using RUNNER_TEMP, GITHUB_ENV and a step output. Preserve quiescence, exact-main checks, audit, encryption, verified upload/readback, migration and cleanup. Guard cleanup on successful path initialization. Use the protected environment staging S3 pair when both are present, otherwise the existing explicitly named repository staging pair; all use remains within the protected staging job.
- Acceptance: old workflow fails the new regression assertion; fixed workflow passes. Local YAML and all bash blocks parse; simulated runner initialization emits the expected env and output, used by upload/download. No live secrets or database mutation during tests.
- External prerequisites: exact-head full CI; protected main ruleset; working staged governance credentials, DB runtime/owner and S3 credentials; independently retained backup passphrase; verified writer freeze; real restore verification before migration; separate backend/worker deployment.
- Out of scope: public production activation, paid resources, provider transactions, migration bypass.

| Level | Status |
| --- | --- |
| Implemented | Yes |
| Repository-verified | Pending exact-head CI |
| Staging-verified | Pending real protected workflow |
| Production-qualified | Not claimed |
| Activated | No |

Local tests: 5 passing on corrected workflow; regression reproduces invalid job-level runner context on previous workflow. No full checkout available. Next: merge after exact-head checks pass, prepare protected inputs, then run backup and upgrade only with verified evidence.
