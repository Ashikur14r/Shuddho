# Competition staging Temporal config

- Objective: use the already-existing repository Temporal settings confirmed by operator as staging-only, without exposing secret values or creating a paid worker/service.
- Base: main after #1149 (29fe88f2d15262faccc8c2b1490ea72ec7c2662f).
- Scope: manual protected pa10-staging workflow on current main after source CI. Existing Render free Python staging service only, with exact service/workspace/repo/branch/auto-deploy/plan/runtime validation. Existing Render API token and existing user-confirmed staging Temporal credentials are consumed only by protected step.
- Interface: `scripts.competition_staging_temporal_config.configure` and manual workflow. Verify all secret shapes prior to requests; TLS HTTPS Render API, refuse redirects, no values printed, no response bodies from settings writes.
- Acceptance: only a GET of the exact reviewed service and three individual environment-key PUTs; no deploy/provision/other service mutation. Fail closed on wrong target, missing secret and invalid address.
- Tests: four offline unit tests passing; YAML parsing. Full exact-head CI and live API result pending, Temporal credentials' live validity unverified.
- Deployment remains separate: backup verified, staging schema upgraded, model key, synthetic owner cohort, matching processes and real end-to-end tests.
- No production activation, paid resource, migration or external provider transaction.

| Level | Status |
| --- | --- |
| Implemented | Yes |
| Repository-verified | Pending exact-head CI |
| Staging-verified | Pending protected run |
| Production-qualified | Not claimed |
| Activated | No |
