# CW-09 / Day 6 — source provenance evidence fences

- Objective: reject evidence that could not have supported its recorded research run, and reject structurally nonpublic citation identities.
- Dependency/current evidence: #732; existing Day 6 validator, research URL policy and eight-file/private-artifact contract. The correction is to the evidence validator, not the model or provider.
- Base: `dd39343f23a457dd81e10b1b2b6130f92ff77ac6`; branch: `fix/day6-citation-provenance-20261220`.
- Existing interfaces: `check_day6`, runtime `public_source_url`; keep historical structurally valid public HTTPS unicast literals and explicit port identities.
- Files: `scripts/staging_days3_6_acceptance.py`, `tests/test_staging_days3_6_acceptance.py`, this note. No schema change.
- Acceptance: pre-reviewed sources may predate admission; retrieval must not postdate the owning run. Nonpublic and malformed host/URL evidence fails closed. No DNS request and no provider invocation.
- Reproduction: four post-run retrieval cases (both bn/en) and eight malformed/nonpublic URL cases plus two scoped IPv6 aliases accepted or failed with an unexpected exception before correction.
- Regression: `uv run --frozen --extra coworker pytest -q -rs tests/test_staging_days3_6_acceptance.py`: 599 passed, zero skips/failures in synthetic validator fixtures; mandatory module gate also passed.
- Security: URLs are provenance, not DNS/SSRF attestation or independent factual correctness; retain distinct-source, quote, file-hash, owner-denial and zero-send constraints.
- Rollback: revert this patch; no capability flags changed.
- External prerequisites: frozen matched API/worker/editor/schema, synthetic owners and explicit provider authority. Do not gather real receipts without authorization.
- Out of scope: deployment, holdout evaluation, provider invocation, email send or transaction.

| Level | Status | Evidence |
| --- | --- | --- |
| Implemented | Yes | Validator correction and negative regressions |
| Repository-verified | Focused local | 599 synthetic tests; exact-head CI pending |
| Staging-verified | Blocked | No matching staging identity or authorized provider evidence |
| Production-qualified | No | No operated acceptance |
| Activated | No | No hosted writes |

Next: review exact-head CI and collect the four-case Day 6 matrix through the existing harness on the authorized frozen release. Keep the 40 first attempts and independent holdout separate.
