# CW-03 — Preserve Fly patch workflows on older API revisions

- Objective: on a mixed editor/backend rollout, older APIs that do not expose repository test routes must not break otherwise compatible Fly workspace/patch flows; unsupported test operations stay unavailable.
- Base: refreshed main `0a5e5bab2684884effd10b22d74194eb2f1b2247`; [base CI](https://github.com/rumman52/Shuddho/actions/runs/50403798166) successful.
- Branch: `fix/fly-stale-api-compatibility-20261219`; final exact-head checks tracked in draft PR.
- Source comparison: production API revision `1f6dae72e1de6f38ec4d9cf60180d856dbecb403` and staging API `0e0b662fad0a02817a79a4514abba8f94e0ad022` both omit the status response's `supported_test_profiles` advertisement and five Fly test routes. Latest editor unconditionally called the absent list route in its initial Promise.all, losing valid workspace/patch data. This is source-level reproduction, not an observed runtime HTTP failure.
- Reuse current API status/authoritative server feature flags. Treat absent or malformed profile list as unsupported; suppress list, poll, start, cancel and repair calls, including callbacks captured before downgrade. Keep patch proposal/review/sync and compatible history intact. No new endpoints, schemas or privileges.
- Regressions: stale API list call and stale captured cancel reproduced failures before fix. Matching API with execution disabled retains read history. Focused Fly 72 passed; full web-editor 425 passed, 0 skipped; `npm ci`, shared build, editor test, editor TypeScript/Vite build all passed. Independent review found no blocker.
- Source-only route audit: 184 normalized concrete method/path pairs from current editor client, all on main. Production source 174/184; staging 176/184. Count expands finite dynamic action unions; earlier baseline counted 182. Both stale API sources also lack staging-only `GET /api/v1/runtime-manifest/v3`.
- Additional mismatches still requiring matching deployed revisions: both stale APIs lack document/artifact metadata GETs and atomic weekly briefing POST; production also lacks conversation task-brief propose/preview. Metadata helpers not called by production TSX; broad goals/automations and runtime flags alone do not qualify those new routes. Do not enable/qualify weekly-create or reviewed Work launch on stale source. Both Vercel configs default /backend to production Render; actual VITE_COWORKER_API_BASE_URL override unobserved.
- No hosted changes: staging Supabase INACTIVE and migration connection failure, worker not verified. Deployed revision metadata is not readiness; no live route or production activation claim.

| Level | Status |
| --- | --- |
| Implemented | Fly fallback fixed |
| Repository-verified | Local focused and full editor tests/build pass; exact-head CI pending |
| Staging-verified | No |
| Production-qualified | No |
| Activated | No |

- Rollback: retain server flags and review/approval checks; if compatibility regresses revert this bounded frontend change only under reviewed rollout authority. Next: verify actual editor origin and matching API/worker revision before broader capability qualification.
