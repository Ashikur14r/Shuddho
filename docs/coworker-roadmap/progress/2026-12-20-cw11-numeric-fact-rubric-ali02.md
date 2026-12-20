# CW-11 / Day 6 — Numeric fact-preservation rubric

- Objective: reject incorrectly authored numeric facts that merely contain a required literal, without changing runtime authority, the evidence ledger or the sealed holdout.
- Dependency/current evidence: existing quality evaluator and Day 6 research/source checks; PR #1127 merged, PRs #1128/#1129 separately open with passing applicable CI. This change is independent of their files.
- Base: main `5600132fa6f3c858da07f6cf8ab4ce07a033063a`.
- Work branch: `fix/core-quality-numeric-boundaries-20261220`.
- Reuse: `scripts/coworker_quality_eval.py::score`, existing parsed draft schema, authored-content extraction, NFKC normalization and source validation. No new schema, API, provider, feature flag or infrastructure.
- Root cause: required-term substring matching accepted larger/signed/decimal quantities, dates and exponent fragments; generic six-significant-digit formatting could round a wrong numeric cell into the expected fact. Source quote could be accurate even while the authored assertion was wrong.
- Acceptance: numeric-edge guards use Unicode decimal digits, common decimal/grouping separators (including normalized spaces), negative signs and exponent notation; exact structured values retain precision and integral float compatibility. Forbidden-term substring checks remain conservative. Punctuation that is not part of a numeric continuation remains allowed. This is a lexical rubric, not a locale parser or proof of semantic correctness.
- Files: `scripts/coworker_quality_eval.py`, `tests/test_coworker_quality_eval.py`, this note.
- Reproduction: ten initial regressions failed as expected; leading decimal and four additional independent-review edge cases reproduced red; two further space grouping variants independently reproduced. No fixture weakening.
- Local focused verification: 46 tests passed, zero skips/failures; all 14 curated offline multilingual fixture cases passed with exact required-fact recall. No paid/live model call.
- Review: independent reviewer identified Unicode-space grouping and exponent false accepts; corrected with additional red/green checks; final review found no critical defect.
- Broader checks: CI already exercises this module in the required Day 6 provenance and workflow gates; record final head and Actions link in PR.
- Safety: no secrets, owner data, provider sends, budget permission, holdout access or deployment. Existing runtime authority unchanged.
- Remaining external prerequisites: verified matched staging release, independent provider evidence, real 40 first attempts and sealed holdout review. No production activation.

## Completion evidence

| Level | Status | Evidence |
| --- | --- | --- |
| Implemented | Yes | Code and regression tests |
| Repository-verified | Pending exact-head CI | Focused local tests and offline fixture gate passed |
| Staging-verified | No | Hosted evidence not collected |
| Production-qualified | No | Independent release gates pending |
| Activated | No | Not authorized |
