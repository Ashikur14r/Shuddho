# Prompt library and runtime provenance

- Objective and user-visible behavior: Introduce a validated versioned prompt
  library, move active user-facing prompts onto it, surface prompt provenance in
  API/health diagnostics, and invalidate provider/job caches when prompt
  provenance changes. The writing review prompt advances to v7 with explicit
  no-op/duplicate, Bangla grapheme-cluster and instruction-disclosure guardrails.
- Dependency tasks and current evidence: No new dependencies. Base `main` HEAD
  `0a5e5bab` (19 Dec 2026). Existing DeepSeek default and explicit Gemma
  rollback remain unchanged.
- Base branch/SHA: `main` / `0a5e5bab`.
- Work branch/PR: `feat/prompt-library-20261219`, PR #1120
  (`https://github.com/rumman52/Shuddho/pull/1120`) via contributor fork
  `Ashikur14r/Shuddho` (environment git credentials have no write access to
  `rumman52/Shuddho`; GitHub CLI is not authenticated).
- Existing interfaces to reuse: `services/api/shuddho_api/ai_review_schema.py`,
  `services/api/shuddho_api/app.py`, `services/coworker/content_generation.py`,
  `services/coworker/conversation_replies.py`, `/api/check` diagnostics,
  `/api/llm/debug`, `/health/deep`, `/version`, async LLM job payloads.
- Exact files to create/modify: `services/prompt_library/{__init__,registry,__main__}.py`,
  `services/prompt_library/evals/ai_review_v7_cases.json`, `docs/PROMPT_LIBRARY.md`,
  `services/api/shuddho_api/{ai_review_schema,app}.py`,
  `services/coworker/{content_generation,conversation_replies}.py`,
  `shared/schemas/python_models.py`, `shared/schemas/contracts.ts`,
  `packages/shared/src/index.ts`, `apps/api/src/services/orchestrator.ts`,
  `apps/web-editor/src/lib/{analysis,analysis.test,api,llmStatus}.ts`,
  `apps/web-editor/src/App.test.tsx` (Windows CRLF regex portability),
  `pyproject.toml`, `tests/test_prompt_library.py`, and updated prompt-version
  assertions in `tests/test_llm_pipeline.py` and
  `tests/test_deepseek_provider.py`.
- New interface signatures / schema and compatibility: New additive
  `llm_prompt_id`, `llm_prompt_version`, `llm_prompt_sha256` response fields and
  `prompt` metadata objects. `PROMPT_SCHEMA_VERSION` becomes
  `ai-review-v7-rukh-content-quality`; server-owned output schema is unchanged.
  Existing diagnostics fields and provider behavior are preserved.
- Acceptance scenarios and assertions: Library validates with one active version
  per prompt and matching runtime constants; provider messages include prompt
  ID/version/SHA; `/api/check`, `/api/ai/check`, `/version`, `/health/deep` and
  `/api/llm/debug` expose safe provenance; provider/job cache keys change when
  prompt hash/assembled hash/version changes; eval fixture version stays aligned.
- Reproduction / initial failure: Prompts were inline with no catalog, owner,
  changelog, eval metadata, or API provenance; the provider cache key contained
  only the prompt version string.
- Expected failure outcomes: Tests catch missing/invalid library metadata,
  runtime/library drift, missing diagnostics provenance, stale cache keys after
  prompt changes, and eval fixture version drift.
- Tests and required CI commands: `python -m pytest tests/test_prompt_library.py
  tests/test_api_app.py tests/test_llm_pipeline.py tests/test_deepseek_provider.py
  tests/test_content_generation.py tests/test_conversation_replies.py -q`.
- Secrets / owner / grant / approval / egress boundaries: No secrets in prompt
  metadata or catalog; provider keys remain backend environment variables only.
  No new egress or external actions.
- Budget / timeout / cancellation / revocation behavior: Unchanged; cache
  invalidation is deterministic via prompt provenance.
- Default-off gate and rollback: No activation gate needed beyond existing LLM
  enable/provider flags. Roll back by reverting the prompt/registry changes
  together; prompt version history retains deprecated releases.
- External prerequisites: None.
- Out of scope: Live provider quality benchmarking, remaining coworker planner
  prompt extraction, data-lifecycle/privacy workstream, production activation.

## Completion evidence

| Level | Status | Exact revision / evidence |
| --- | --- | --- |
| Implemented | Done | Branch changes in workspace; committed on `feat/prompt-library-20261219` after verification |
| Repository-verified | Done (local) | Focused backend 200 passed; web-editor 423 passed; gateway API tests passed; web-editor and api builds passed |
| Staging-verified | Not applicable | No staging deployment requested |
| Production-qualified | Not applicable | No production activation |
| Activated | No | Feature remains governed by existing LLM flags |

- Test pass/fail/skip counts (local, 19 Dec 2026):
  - Backend focused suite: `200 passed, 2 warnings` across
    `tests/test_prompt_library.py`, `tests/test_api_app.py`,
    `tests/test_llm_pipeline.py`, `tests/test_deepseek_provider.py`,
    `tests/test_content_generation.py`, `tests/test_part1_contracts.py`,
    `tests/test_frontend_backend_only.py`, `tests/test_suggestion_validation.py`.
  - Web editor: `423 tests, 423 passed, 0 failed` via
    `npm run test --workspace @shuddho/web-editor`.
  - Gateway: `API gateway tests passed` via
    `npm run test --workspace @shuddho/api`.
  - Builds: `npm run build --workspace @shuddho/web-editor`,
    `npm run build --workspace @shuddho/api`, and `py_compile` passed.
  - `tests/test_conversation_replies.py` cannot be collected on Windows because
    its import chain reaches `scripts/fly_stdio_profile.py` (`import resource`);
    the prompt-library conversation consistency test runs via `pytest.importorskip`
    in this environment and passes.
- Exact-head CI links: PR #1120 opened from `Ashikur14r/Shuddho` fork branch;
  check run links pending GitHub CI reporting.
- Self-review findings and resolution:
  1. Frontend normalization did not explicitly copy new prompt provenance fields
     and the gateway fallback response omitted them: propagated through
     `analysis.ts`/`api.ts`/`llmStatus.ts`/orchestrator and added a frontend test.
  2. `library_issues()` could raise `ValueError` while validating a prompt with no
     active version and did not validate key/id mismatch, response modes, or
     blank provider/guardrail entries: validation made total and stricter, with
     regression tests.
  3. Prompt metadata exposure and async job provenance were not covered by tests:
     added no-prompt-text/no-secret metadata test and async job payload test.
  4. Existing `App.test.tsx` regex failed on Windows CRLF line endings: made the
     regex `\r?\n` portable; full web-editor suite is green.
  5. Docs clarified that runtime metadata contains no prompt text or secrets and
     that the catalog shows active prompt text plus version metadata.
- Residual risks: Eval fixture defines acceptance properties, not measured model
  pass rates; live provider quality requires a separate evaluation run. Exact CI
  and staging qualification remain unverified. `docs/ARCHITECTURE.md` contains
  pre-existing user edits and is intentionally left uncommitted and untouched.
- Next exact action: Review committed branch diff and proceed to the Data
  Lifecycle workstream (next separate task/PR).
