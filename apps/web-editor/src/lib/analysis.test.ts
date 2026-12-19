import assert from "node:assert/strict";
import test from "node:test";

import { normalizeAnalyzeResponse } from "./analysis";

test("normalizeAnalyzeResponse prevents undefined array length crashes", () => {
  const normalized = normalizeAnalyzeResponse(
    {
      text: "আমি ভাত খাই।",
    },
    "আমি ভাত খাই।",
    "standard",
  );

  assert.equal(normalized.suggestions.length, 0);
  assert.equal(normalized.runtime_warnings.length, 0);
  assert.equal(normalized.sentence_count, 1);
  assert.equal(normalized.backend_warning, null);
});

test("normalizeAnalyzeResponse preserves prompt provenance", () => {
  const normalized = normalizeAnalyzeResponse(
    {
      text: "She go home.",
      llm_prompt_id: "shuddho.ai_review",
      llm_prompt_version: "ai-review-v7-rukh-content-quality",
      llm_prompt_sha256: "a".repeat(64),
    },
    "She go home.",
    "standard",
  );

  assert.equal(normalized.llm_prompt_id, "shuddho.ai_review");
  assert.equal(normalized.llm_prompt_version, "ai-review-v7-rukh-content-quality");
  assert.equal(normalized.llm_prompt_sha256, "a".repeat(64));
});
