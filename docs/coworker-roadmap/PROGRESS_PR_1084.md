## Evolution intake and schema isolation

Branch `feat/evolution-approved-evidence-experiments` incorporates main at
`75a19e1b14b693a2bc5a622b87eb8e9f8c9a0dbf`. Preserve the original experiment
model, owner constraint, upgrade and downgrade in an explicit development
module. Provision only in a disposable development database with test accounts.
The application migration head stays at 0073. Reuse the exact four-artifact
check from #1087. The check verifies a reported count only.

Before the fix 8 cases failed and 137 passed. The new isolation test failed
on application metadata. After the fix 183 passed with no skips using
`python -m pytest -q -rs tests/test_evolution*.py tests/test_staging_release_build_identity.py tests/test_staging_migration_alignment.py tests/test_coworker_migration_graph.py tests/test_core_agent_eval_suite.py tests/test_coworker_quality_eval.py --tb=short`.

Review with #1087 for the extended checkpoint schema. No application DDL,
production registration, release changes or activation. Revert the source
to roll back and retain any development evidence. Verify exact-head CI and
PostgreSQL compatibility before integration. Staging and production unqualified.
