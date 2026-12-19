from dataclasses import replace
import importlib
import json

from fastapi.testclient import TestClient

import pytest

from services.api.shuddho_api import ai_review_schema
from services.coworker import content_generation
from services.prompt_library import registry as prompt_registry
from services.prompt_library import (
    AI_REVIEW_PROMPT_ID,
    CONTENT_GENERATION_PROMPT_ID,
    CONVERSATION_REPLY_PROMPT_ID,
    PROMPT_LIBRARY_RELEASED,
    PROMPT_LIBRARY_VERSION,
    active_prompt,
    get_prompt,
    library_catalog,
    library_issues,
    prompt_sha256,
    validate_library,
)


app_module = importlib.import_module("services.api.shuddho_api.app")
client = TestClient(app_module.app)


def test_prompt_library_validates_and_has_active_release_per_prompt() -> None:
    assert library_issues() == []
    validate_library()
    catalog = library_catalog()
    assert catalog["library_version"] == PROMPT_LIBRARY_VERSION
    assert catalog["released_at"] == PROMPT_LIBRARY_RELEASED
    assert catalog["prompt_count"] == len(catalog["prompts"])
    for entry in catalog["prompts"]:
        assert entry["id"]
        assert entry["owner"]
        assert entry["feature"]
        assert entry["purpose"]
        assert entry["providers"]
        assert entry["guardrails"]
        assert entry["source_path"]
        assert len(entry["versions"]) >= 1
        active_versions = [item for item in entry["versions"] if item["status"] == "active"]
        assert len(active_versions) == 1
        assert active_versions[0]["version"] == entry["version"]
        assert active_versions[0]["changelog"].strip()
        if not entry["dynamic"]:
            assert len(entry["sha256"]) == 64
            assert entry["sha256"] == prompt_sha256(entry["system_prompt"])
        assert "api_key" not in json.dumps(entry).lower()


def test_library_validation_rejects_invalid_metadata(monkeypatch) -> None:
    spec = active_prompt(AI_REVIEW_PROMPT_ID)

    missing_response_modes = replace(spec, response_modes=())
    monkeypatch.setitem(prompt_registry.PROMPTS, AI_REVIEW_PROMPT_ID, missing_response_modes)
    assert f"missing_response_modes:{spec.id}" in library_issues()

    key_mismatch = replace(spec, id="shuddho.other")
    monkeypatch.setitem(prompt_registry.PROMPTS, AI_REVIEW_PROMPT_ID, key_mismatch)
    assert f"prompt_key_mismatch:{AI_REVIEW_PROMPT_ID}:shuddho.other" in library_issues()

    no_active = replace(
        spec,
        versions=tuple(
            replace(item, status="deprecated") for item in spec.versions
        ),
    )
    monkeypatch.setitem(prompt_registry.PROMPTS, AI_REVIEW_PROMPT_ID, no_active)
    assert f"active_version_count:{spec.id}:0" in library_issues()


def test_runtime_prompt_metadata_contains_no_prompt_text_or_secrets() -> None:
    metadata = ai_review_schema.ai_review_prompt_metadata()
    serialized = json.dumps(metadata, ensure_ascii=False)
    assert "system_prompt" not in metadata
    assert "You are Rukh AI" not in serialized
    assert "api_key" not in serialized.lower()
    assert metadata["source_path"] == "services/api/shuddho_api/ai_review_schema.py"


def test_async_job_payload_carries_prompt_provenance(monkeypatch) -> None:
    monkeypatch.setenv("SHUDDHO_ENABLE_LLM", "false")
    metadata = ai_review_schema.ai_review_prompt_metadata()
    payload = app_module._canonical_llm_job_payload(
        job_id="llm_test",
        status="completed",
        provider="deepseek",
        model="deepseek-flash",
        suggestions=[],
        local_suggestion_count=0,
        response_mode="json_object",
        called=True,
        configured=True,
        parsed=True,
    )
    assert payload["llm_prompt_id"] == metadata["id"]
    assert payload["llm_prompt_version"] == metadata["version"]
    assert payload["llm_prompt_sha256"] == metadata["sha256"]
    assert payload["llm"]["prompt"]["id"] == metadata["id"]
    assert payload["llm"]["prompt"]["version"] == metadata["version"]


def test_runtime_prompt_constants_match_library() -> None:
    ai_spec = active_prompt(AI_REVIEW_PROMPT_ID)
    assert ai_review_schema.PROMPT_ID == ai_spec.id
    assert ai_review_schema.PROMPT_SCHEMA_VERSION == ai_spec.current_version
    assert ai_review_schema.PROMPT_SHA256 == ai_spec.sha256
    assert ai_review_schema.SYSTEM_PROMPT == ai_spec.system_prompt
    assert ai_spec.current_version == "ai-review-v7-rukh-content-quality"

    content_spec = active_prompt(CONTENT_GENERATION_PROMPT_ID)
    assert content_generation.PROMPT_ID == content_spec.id
    assert content_generation.PROMPT_VERSION == content_spec.current_version
    assert content_generation.PROMPT_VERSION == "rukh-content-v2"


def test_conversation_reply_prompt_matches_library() -> None:
    pytest.importorskip("sqlalchemy", reason="Install the coworker extra for conversation tests")
    pytest.importorskip("jwt", reason="Install the coworker extra for conversation tests")
    from services.coworker import conversation_replies

    conversation_spec = active_prompt(CONVERSATION_REPLY_PROMPT_ID)
    assert conversation_replies.CONVERSATION_PROMPT_ID == conversation_spec.id
    assert conversation_replies.CONVERSATION_PROMPT_VERSION == conversation_spec.current_version
    assert conversation_replies.SYSTEM == conversation_spec.system_prompt


def test_prompt_library_cli_prints_valid_catalog(capsys) -> None:
    from services.prompt_library.__main__ import main

    assert main() == 0
    output = json.loads(capsys.readouterr().out)
    assert output["prompt_count"] == len(output["prompts"])
    assert any(entry["id"] == AI_REVIEW_PROMPT_ID for entry in output["prompts"])


def test_ai_review_messages_carry_prompt_provenance() -> None:
    metadata = ai_review_schema.ai_review_prompt_metadata()
    messages = ai_review_schema.build_review_messages(
        request_id="review-1",
        full_text="She go home.",
        sentences=[{"sentenceId": "s_0", "start": 0, "end": 12}],
        local_suggestions=[],
        candidate_sentences=[],
    )
    payload = json.loads(messages[1]["content"])
    assert payload["promptId"] == metadata["id"]
    assert payload["promptVersion"] == metadata["version"]
    assert payload["promptSha256"] == metadata["sha256"]
    assert payload["schemaVersion"] == metadata["version"]
    assert metadata["template_sha256"] == metadata["sha256"]
    assert len(metadata["assembled_sha256"]) == 64
    assert metadata["hash_policy"] == "system-prompt"
    assert messages[0]["content"].startswith(ai_review_schema.SYSTEM_PROMPT)


def test_ai_review_eval_fixture_matches_active_prompt_and_contract() -> None:
    spec = get_prompt(AI_REVIEW_PROMPT_ID)
    assert spec.eval_fixture
    from services.prompt_library.registry import REPO_ROOT

    fixture = json.loads((REPO_ROOT / spec.eval_fixture).read_text(encoding="utf-8"))
    assert fixture["prompt_id"] == spec.id
    assert fixture["prompt_version"] == spec.current_version
    assert fixture["evaluation_mode"] == "offline_acceptance_fixture"
    assert len(fixture["cases"]) >= 4
    case_ids = [case["id"] for case in fixture["cases"]]
    assert len(case_ids) == len(set(case_ids))
    for case in fixture["cases"]:
        assert case["input"].strip()
        assert case["expected_properties"]


def test_check_diagnostics_expose_prompt_provenance(monkeypatch) -> None:
    monkeypatch.setenv("SHUDDHO_ENABLE_LLM", "false")
    response = client.post(
        "/api/check",
        json={
            "text": "আমি  আমি ভাত খাই।",
            "language": "bn",
            "options": {"includeLLM": False, "mode": "fast", "llmMode": "none"},
        },
    )
    assert response.status_code == 200
    payload = response.json()
    metadata = ai_review_schema.ai_review_prompt_metadata()
    assert payload["llm_prompt_id"] == metadata["id"]
    assert payload["llm_prompt_version"] == metadata["version"]
    assert payload["llm_prompt_sha256"] == metadata["sha256"]
    assert payload["llm"]["prompt"]["id"] == metadata["id"]
    assert payload["llm"]["prompt"]["version"] == metadata["version"]
    assert payload["llm"]["prompt"]["sha256"] == metadata["sha256"]
    assert payload["diagnostics"]["prompt"]["id"] == metadata["id"]
    assert payload["diagnostics"]["llm"]["prompt"]["version"] == metadata["version"]


def test_version_health_and_debug_expose_prompt_provenance(monkeypatch) -> None:
    monkeypatch.setenv("SHUDDHO_ENABLE_LLM", "false")
    metadata = ai_review_schema.ai_review_prompt_metadata()
    version_payload = client.get("/version").json()
    assert version_payload["prompt_library_version"] == PROMPT_LIBRARY_VERSION
    assert version_payload["llm_prompt_id"] == metadata["id"]
    assert version_payload["llm_prompt_version"] == metadata["version"]
    assert version_payload["llm_prompt_sha256"] == metadata["sha256"]

    health_payload = client.get("/health/deep").json()
    assert health_payload["llm"]["prompt_library_version"] == PROMPT_LIBRARY_VERSION
    assert health_payload["llm"]["prompt"]["id"] == metadata["id"]
    assert health_payload["llm"]["prompt"]["version"] == metadata["version"]

    debug_payload = client.get("/api/llm/debug").json()
    assert debug_payload["prompt_library_version"] == PROMPT_LIBRARY_VERSION
    assert debug_payload["prompt"]["hash_policy"] == "system-prompt"
    assert debug_payload["prompt"]["sha256"] == metadata["sha256"]


def test_ai_check_response_carries_prompt_provenance(monkeypatch) -> None:
    monkeypatch.setenv("SHUDDHO_ENABLE_LLM", "false")
    response = client.post("/api/ai/check", json={"text": "আমি ভাত খাই।", "language": "bn"})
    assert response.status_code == 200
    payload = response.json()
    metadata = ai_review_schema.ai_review_prompt_metadata()
    assert payload["llm_prompt_id"] == metadata["id"]
    assert payload["llm_prompt_version"] == metadata["version"]
    assert payload["llm_prompt_sha256"] == metadata["sha256"]


def test_cache_and_job_keys_change_when_prompt_provenance_changes(monkeypatch) -> None:
    args = ("She go home.", [], [{"start": 0, "end": 12}], "deepseek", "deepseek-flash", None, "")
    base_cache_key = app_module._cache_key(*args)
    base_job_key = app_module._active_job_key("She go home.", [], "deepseek", "deepseek-flash", None, "", "review_candidates")
    assert base_cache_key == app_module._cache_key(*args)
    assert base_job_key == app_module._active_job_key("She go home.", [], "deepseek", "deepseek-flash", None, "", "review_candidates")

    metadata = ai_review_schema.ai_review_prompt_metadata()
    changed = {**metadata, "sha256": "0" * 64, "template_sha256": "0" * 64}
    monkeypatch.setattr(app_module, "ai_review_prompt_metadata", lambda: dict(changed))
    assert app_module._cache_key(*args) != base_cache_key
    assert app_module._active_job_key("She go home.", [], "deepseek", "deepseek-flash", None, "", "review_candidates") != base_job_key

    changed_v2 = {**metadata, "assembled_sha256": "1" * 64}
    monkeypatch.setattr(app_module, "ai_review_prompt_metadata", lambda: dict(changed_v2))
    assert app_module._cache_key(*args) != base_cache_key
