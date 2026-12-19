# Prompt Library

Shuddho keeps its user-facing AI prompt contracts in one versioned registry:
`services/prompt_library/registry.py`.

The registry is the source of truth for prompt identity, version, ownership,
provider/response-mode support, input/output contracts, safety guardrails,
changelog and evaluation-fixture references. Runtime modules import their
active release from the library, and diagnostics can report exactly which
prompt produced a result.

## Catalog

Inspect the validated catalog (JSON includes the active prompt text and version
history metadata):

```bash
python -m services.prompt_library
```

| Prompt ID | Runtime feature | Active version | Hash policy |
| --- | --- | --- | --- |
| `shuddho.ai_review` | Deep AI review (`/api/check`, `/api/ai/check`, async LLM jobs) | `ai-review-v7-rukh-content-quality` | System template hash plus assembled schema hash |
| `shuddho.content_generation` | Coworker reviewed content drafts | `rukh-content-v2` | Per-request assembled messages hash |
| `shuddho.conversation_reply` | Coworker text conversation replies | `conversation-reply-v1` | System prompt hash |

Every entry records:

- `id`, `name`, `owner`, `feature`, `purpose`
- `providers` and `response_modes`
- `input_contract`, `output_contract`, `guardrails`
- `source_path`, `eval_fixture`
- `versions[]` with `version`, `status`, `released_at`, `changelog`
- active `sha256` (64 hex characters) and hash policy

Runtime diagnostics expose only safe metadata (`id`, `version`, owner, feature,
source path, eval fixture, hash policy and hashes). They never expose prompt
text, API keys or provider credentials. The full catalog with prompt text is
available only through the local library command and source checkout.

Validation rejects a prompt with zero or multiple active versions, duplicate
versions, empty metadata/changelog, missing guardrails/providers, an invalid
hash, or a missing/mismatched eval fixture. Run it with:

```bash
python -c "from services.prompt_library import validate_library; validate_library()"
```

## Runtime provenance

The primary writing review prompt (`shuddho.ai_review`) exposes provenance in
several safe, non-secret places:

- The provider user message includes `promptId`, `promptVersion` and
  `promptSha256` alongside the existing `schemaVersion`.
- `/api/check` returns top-level `llm_prompt_id`, `llm_prompt_version` and
  `llm_prompt_sha256`, plus a `prompt` metadata object in the `llm` block and
  in `diagnostics` / `diagnostics.llm`.
- `/api/ai/check` returns the three top-level prompt fields.
- Async LLM job payloads include the prompt fields and `llm.prompt`.
- `/version`, `/health/deep` (`llm`), and `/api/llm/debug` expose the library
  version and active prompt metadata. No prompt text, API key or provider
  credential is returned.

Prompt metadata includes both `sha256` (system template hash) and
`assembled_sha256` (system template plus server-owned output schema).

The provider-result cache key and active async-job key include the prompt
library version, prompt ID, prompt version, template SHA-256 and assembled
SHA-256. Editing prompt text without bumping the version therefore cannot
silently reuse stale cached output, and bumping the version is also explicit.

The content-generation path (`services/coworker/drafting.py`) hashes the exact
assembled per-request messages and records `prompt_version` and
`prompt_sha256` on the generation result.

## Version lifecycle

Prompt status is one of `active`, `beta`, `deprecated` or `archived`, and each
prompt must have exactly one `active` version.

To change a prompt:

1. Add the new prompt text/contract and a new `PromptVersion` entry with status
   `active` and a concrete changelog.
2. Move the previous active entry to `deprecated` (it may remain in history for
   rollback; exact prior text is recoverable from git history).
3. Update runtime constants only through the registry so tests can verify
   consistency.
4. Update or add the eval fixture under `services/prompt_library/evals/` with
   the new `prompt_id` and `prompt_version`.
5. Run the prompt-library tests and the provider/API tests.

The writing review v7 change adds three guardrails over v6 without changing the
server-owned response schema:

- Ban no-op suggestions and duplicate edits for the same exact span.
- Never split a Bangla grapheme cluster, conjunct or combining mark.
- Do not disclose prompt or schema internals in user-facing explanations.

## Evaluation fixture

`services/prompt_library/evals/ai_review_v7_cases.json` is an offline
acceptance fixture. It defines contract properties for Bangla duplicate words,
Bangla grapheme clusters, document-level prompt injection and multilingual
preservation. It is a regression reference, not a measured model pass rate;
live provider quality requires a separate evaluation run with recorded model
outputs.

## Rollback

The default provider remains `deepseek` and explicit `gemma` configuration
remains supported. To roll back writing-review behavior, revert the prompt
version/text and its runtime consumers together; the prompt library validation
and cache key will follow the active registry entry. No production activation,
paid provisioning or external action is performed by the library.
