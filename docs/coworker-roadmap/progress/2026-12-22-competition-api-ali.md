# Competition connectivity — exact-origin and provider verification

- Objective: allow the verified branded origin without broad CORS, and verify
  the actual frontend rewrite and successful model inference separately.
- Evidence: production Render service deployed November 9, manual deploys; only
  staging Supabase visible; public frontend redirects to rukhai.vercel.app and
  Coworker sign-in reports unconfigured. The alias failed local API preflight.
  Existing smoke incorrectly succeeded after a provider failure returned 200.
- Base: main; remote exact base recorded in PR. Scope is intentionally bounded
  to CORS, smoke diagnostics, server-only environment examples and documentation.
- Existing interfaces: /health, /version, /api/llm/debug, /api/check, /backend rewrite.
  No change to auth, DB schema, credentials, provider adapters or execution authority.
- Acceptance: canonical origin works; attacker origins fail; proxy and direct
  exact revisions match; mismatch prevents POST; explicit opt-in for inference;
  DeepSeek readiness check before POST and actual usable AI diagnostics after it.
- Security: pinned targets, no redirects, no raw payload/keys, no migrations or
  provider calls by default. Preserve existing Gemma rollback and local analysis.
- Test commands: node --test scripts/test-production-api.test.mjs;
  pytest tests/test_api_app.py tests/test_deepseek_provider.py
  tests/test_frontend_backend_only.py tests/test_suggestion_validation.py -q.
- Release blockers: live model secret, production identity/DB/storage/Temporal
  worker, correct Vercel account, exact-head CI, staging verification and approval.
  Full Coworker does not gain authority from a writing-provider smoke.

| Level | Status |
| --- | --- |
| Implemented | Bounded code + regression tests |
| Repository-verified | Exact PR head CI pending |
| Staging-verified | No |
| Production-qualified | No |
| Activated | No |

See PR for fresh test results and exact head. Do not deploy or enable production
features from this note; complete the release checks with matching infrastructure.
