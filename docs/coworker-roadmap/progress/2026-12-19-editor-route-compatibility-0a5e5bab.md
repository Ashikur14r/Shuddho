# CW-03 / CW-04 editor route compatibility

- Objective and user-visible behavior: fail closed for newer editor operations when the serving API has not advertised the required routes, without suppressing unrelated chat, save, existing schedules, or existing run history.
- Dependency tasks and current evidence: Architecture package Step 2. Source comparison at the audited Render production revision `1f6dae72` and staging revision `0e0b662f` found missing document/artifact metadata GETs and atomic weekly briefing creation in both; production additionally lacked conversation reviewed task-brief propose/preview. Main contains all handlers. The Fly test-specific fix is separate (#1123).
- Base branch/SHA: `main` at `85152d7a4840d2adf1ba35b9b8624c8e2328af3a` (rebased after #1121 merged).
- Work branch/PR: `fix/route-remaining-compat-20261219`; final head and CI links belong in the PR.
- Existing interfaces to reuse: authenticated no-store `GET /api/v1/runtime-manifest`, `CoworkerClient`, reviewed Work, weekly briefing atomic create, editor copy persistence and verified metadata reads.
- New interface and compatibility: opt-in `GET /api/v1/runtime-manifest?editor_route_support=true` includes an additive `editor_route_support` mapping in the API v2 response with exact booleans for `conversation_task_briefs`, `weekly_briefing_create`, `document_metadata`, `artifact_metadata`. This describes registered API route support, not owner permission or runtime activation. The default v2 response and canonical v3 worker/release identity remain unchanged.
- Modified files: `services/coworker/api.py`, `tests/test_coworker.py`, `apps/web-editor/src/coworker/{client.ts,client.test.ts,ConversationWorkspace.tsx,conversationUsability.test.tsx,WeeklyBriefing.tsx,WeeklyBriefing.test.tsx}`, `apps/editor/src/{App.tsx,handoff.ts}`, `apps/editor/test/editor-roundtrip.cases.tsx`, `apps/web-editor/test/{writing-roundtrip-browser.test.mjs,coworker-agent-continuity-browser.mjs}`.
- Initial failing regressions: stale broad Agent flags exposed two Turn into work controls; stale schedule capability exposed a new briefing review control; a fresh handoff against an absent document metadata GET uploaded a private copy before verification failed; stale artifact opening attempted the missing GET. Matching current APIs lacked the explicit support map.
- Acceptance: stale or unproven API route support disables only the dependent operation. Matching API permits the established reviewed flows without skipping their owner/version/digest checks. Legacy weekly language revision and independent editor save remain available; rejected stale handoff leaves zero uploads, creates, links, messages and navigation. Artifact origin validation is never bypassed. Missing metadata blocks restored/previous document verification without a duplicate upload. Already-owned listed binary artifact downloads reuse the existing download route; deep links and text opens still require authoritative provenance. A withdrawn weekly-create capability invalidates captured approval callbacks before/after the calendar subscription check. No new API endpoints, schema changes, or fallback mutations.
- Secrets / owner / grant / approval / egress boundaries: existing authentication and owner-scoped reads remain in force; support markers contain only booleans and cannot grant authority. No credentials or hosted writes.
- Default-off gate and rollback: exact affirmative route declaration is required; absent marker conservatively blocks a new-editor operation even if a legacy deployment happens to contain its handlers. Serve the matching API revision before offering the affected operation. Independent save, chat, schedule revisions and history preserve their current checks. Existing old-editor callers can ignore the additive field.
- External prerequisites: a matching deployed editor/API pair and confirmed gateway routing; no actual hosted rollout or synthetic live transaction authorized here.
- Out of scope: Fly compatibility (separate PR), migration, worker, staging infrastructure, feature activation.

## Completion evidence

| Level | Status | Exact revision / evidence |
| --- | --- | --- |
| Implemented | Yes, branch worktree | Four explicit route groups; existing handlers unchanged |
| Repository-verified | Local focused tests and builds; final-head CI pending | Exact PR head and CI links in PR |
| Staging-verified | Open | Serving API revision/identity and effective editor origin must be verified |
| Production-qualified | Open | Requires staging and release qualification |
| Activated | No | No deployment or activation requested |

- Local verification on the task worktree: frozen uv sync, npm ci, shared build, web-editor tests 429 passed, standalone Writing tests 42 passed, both editor builds passed, authenticated opt-in/default manifest and v3 identity tests 7 passed. Broader conversation/automation/API suite 229 passed during implementation before the final reviewed opt-in refinement; final-head CI must verify the complete candidate. Browser fixture syntax checks and git diff --check passed. Exact final SHA and CI results belong in the PR.
- Browser verification: matching and stale HTTP fixtures checked in. Local Chromium wrapper failed to launch (missing /usr/lib/chromium/chromium); browser qualification is pending CI with its installed browser.
- Residual risk: old deployments omit additive markers, so an otherwise usable new-editor operation is conservatively unavailable until the matching API is deployed; a deployment can still change between a preflight and subsequent request. Existing authorization, idempotency and version rechecks remain necessary.
- Next action: independent review, commit the tested patch, draft PR and exact-head CI. Verify candidate staging API and editor together under existing operator authorization.

### Exact-head CI correction — 19 December 2026

- On PR #1126 head `73b0216c91544973292a7c49bb4d263e7493fed4`, [run 50496988775](https://github.com/rumman52/Shuddho/actions/runs/50496988775) failed the same existing `test_api_manifest_source_exact_43_plus_one_derived_ui_field` in core Python and mandatory Day 10. No other failure was observed; PostgreSQL, frontend and real Chromium browser jobs passed.
- Root cause: the opt-in endpoint returned a locally assigned payload for both paths, breaking the canonical source guard requiring the default handler to return the shared projection directly. Restore that exact default return; build only the opt-in response by spreading the same projection. Both paths compute reviewed skills and the projection once. No test, CI workflow, route, authentication, feature flag or schema change.
- Reproduced the original failure locally. After correction 147 release/manifest/build-identity tests passed, and all 812 tests in the mandatory Day 10 suite passed with zero skips/failures/errors (all four module gates). Independent reviewer confirmed the minimal correction. Update the same PR; final exact-head CI remains required.
