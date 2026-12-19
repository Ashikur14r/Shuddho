# CW-03 — Preserve staging prerequisite receipts

- Objective: retain both passing and blocked staging preflight decisions without replacing prior evidence.
- Dependency and base: refreshed GitHub main `0a5e5bab2684884effd10b22d74194eb2f1b2247`; CW-03/PA-10 deploy prerequisites; baseline CI run [50403798166](https://github.com/rumman52/Shuddho/actions/runs/50403798166) passed.
- Work branch: `fix/staging-preflight-receipts-20261219`; draft PR, final exact-head checks to be recorded there.
- Existing interface: `scripts.staging_prerequisite_preflight.validate` and CLI, including direct-file execution used by PA-10 Actions; reuse `staging_release_evidence.write_private_json`.
- Files: preflight CLI, its regression tests, this task note. No database migration or runtime flags changed.
- Reproduction: four new assertions failed on baseline (successful and blocked decisions overwrote a prior receipt and were created mode 0644). This is not an observed incident involving actual private receipts.
- Solution: publish through the existing exclusive, atomic, mode-0600 private writer; failure to publish returns a blocked JSON result and nonzero exit; prior files remain unchanged.
- Scope: static non-secret prerequisite validation only. Does not prove connectivity, effective credentials, schema, provider/model, polling, or approval. No hosted writes or external transactions.
- Validation: frozen dependency sync; red 4 failures; green `uv run --frozen --extra coworker pytest -q -rs tests/test_staging_prerequisite_preflight.py tests/test_staging_release_evidence.py` = 106 passed, zero skipped; direct script `--help` succeeded (CLI compatibility only).

| Level | Status |
| --- | --- |
| Implemented | Yes, source regression fixed |
| Repository-verified | Focused local tests pass; exact-head CI pending |
| Staging-verified | No, external prerequisites blocked |
| Production-qualified | No |
| Activated | No |

- Rollback: retain receipts, revert only this bounded change if validated incompatibility is found. Never overwrite a receipt on retry; choose a fresh output name in an approved private directory.
- Next action: operator with separate staging authority runs `uv run --frozen --extra coworker python -m scripts.staging_prerequisite_preflight --output /secure/day2/prerequisite.json` (fresh path); follow the existing freeze and Day 2 runbooks only after database, worker, and authorization prerequisites are satisfied.
