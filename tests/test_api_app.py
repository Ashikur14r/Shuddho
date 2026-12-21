import importlib
import re
import json
import time
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from services.api.shuddho_api.app import (
    app,
    ALLOWED_ORIGIN_REGEX,
    ALLOWED_ORIGINS,
    _parse_allowed_origins,
    analyze,
    corrector_service,
    detector_service,
    health,
    health_deep,
    get_api_preferences,
    put_api_preferences,
    events_api,
    feedback,
    check_canonical,
    ai_check,
    ApiCheckRequest,
)
from shared.schemas.python_models import (
    AnalyzeMode,
    AnalyzeRequest,
    AnalyzeResponse,
    CanonicalCheckRequest,
    Suggestion,
    SuggestionCategory,
    SuggestionSeverity,
    SuggestionSource,
    FeedbackRequest,
    FeedbackRecord,
)

app_module = importlib.import_module("services.api.shuddho_api.app")
client = TestClient(app)


@pytest.fixture(autouse=True)
def isolate_feedback_database(monkeypatch, tmp_path):
    from services.feedback.shuddho_feedback.store import FeedbackStore
    monkeypatch.setattr(app_module, "feedback_store", FeedbackStore(tmp_path / "feedback.db"))


def test_api_preferences_route_returns_full_shape() -> None:
    response = get_api_preferences("pytest-http-user")
    payload = response.model_dump()

    assert payload["user_id"] == "pytest-http-user"
    assert payload["language"] == "bn"
    assert payload["personal_dictionary"] == []
    assert payload["enabledSuggestionTypes"] == [
        "grammar",
        "spelling",
        "punctuation",
        "spacing",
        "style",
        "tone",
        "rewrite",
    ]


def test_api_check_route_returns_suggestions_and_warnings_arrays() -> None:
    response = check_canonical(
        ApiCheckRequest(text="আমি  আমি ভাত খাই।", language="bn")
    )
    payload = response.model_dump()

    assert payload["language"] == "bn"
    assert isinstance(payload["suggestions"], list)
    assert isinstance(payload["warnings"], list)


def test_health_deep_route_returns_backend_reachable() -> None:
    response = health_deep()

    assert response.backend_reachable is True
    assert response.backend_version
    assert isinstance(response.llm, dict)


def test_ai_check_returns_warning_when_llm_disabled(monkeypatch) -> None:
    monkeypatch.setenv("SHUDDHO_ENABLE_LLM", "false")
    response = ai_check(app_module.AiCheckRequest(text="আমি আজ স্কুলে গেছিলাম।", language="bn"))
    assert response.llm_enabled is False
    assert "llm_disabled" in response.warnings


def test_ai_check_warns_when_api_key_missing(monkeypatch) -> None:
    monkeypatch.setenv("SHUDDHO_ENABLE_LLM", "true")
    monkeypatch.setenv("SHUDDHO_LLM_PROVIDER", "gemma")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    response = ai_check(app_module.AiCheckRequest(text="আমি আজ স্কুলে গেছিলাম।", language="bn"))
    assert "google_api_key_missing" in response.warnings



def test_routes_survive_missing_corrector_checkpoint() -> None:
    health_response = health()
    assert health_response.status == "ok"

    deep_response = health_deep()
    assert deep_response.backend_reachable is True
    assert deep_response.corrector.status in {
        "missing_checkpoint",
        "disabled",
        "load_failed",
    }

    check_response = check_canonical(
        ApiCheckRequest(text="আমি  আমি ভাত খাই।", language="bn")
    )
    assert isinstance(check_response.suggestions, list)
    assert isinstance(check_response.warnings, list)
    if deep_response.corrector.status != "ready":
        assert (
            "Sentence-level corrector is not loaded. Shuddho is running rules + spelling only."
            in check_response.warnings
        )


def test_api_events_route_returns_ok() -> None:
    assert events_api({"type": "editor_loaded", "language": "bn"}) == {"ok": True}


def test_cors_configuration_includes_vercel_origin() -> None:
    assert "https://shuddho-web-editor.vercel.app" in ALLOWED_ORIGINS


def test_api_preferences_get_returns_defaults() -> None:
    response = get_api_preferences("pytest-user")

    assert response.language == "bn"
    assert response.dialect == "standard"
    assert "grammar" in response.enabledSuggestionTypes
    assert response.disabledSuggestionTypes == []


def test_api_preferences_put_stores_values() -> None:
    payload = app_module.ApiPreferences(
        user_id="pytest-user", disabledSuggestionTypes=["tone"]
    )

    saved = put_api_preferences(payload, user_id="pytest-user")
    loaded = get_api_preferences("pytest-user")

    assert saved.disabledSuggestionTypes == ["tone"]
    assert loaded.disabledSuggestionTypes == ["tone"]


def test_api_events_returns_ok() -> None:
    assert events_api({"type": "frontend_loaded"}) == {"ok": True}


def test_feedback_route_persists_record_via_store(monkeypatch) -> None:
    captured: list[FeedbackRequest] = []

    class StubFeedbackStore:
        def save(self, payload: FeedbackRequest) -> FeedbackRecord:
            captured.append(payload)
            return FeedbackRecord(
                id=1,
                suggestion_id=payload.suggestion_id,
                action=payload.action,
                text=payload.text,
                replacement=payload.replacement,
                feedback_key=payload.feedback_key,
                rule_id=payload.rule_id,
                subtype=payload.subtype,
                source=payload.source,
                original_text=payload.original_text,
                suppression_key=payload.suppression_key,
                user_dictionary_entry=payload.user_dictionary_entry,
                user_id=payload.user_id,
                created_at=app_module.STARTUP_TIMESTAMP,
            )

    monkeypatch.setattr(app_module, "feedback_store", StubFeedbackStore())
    payload = FeedbackRequest(
        suggestion_id="SUGG_1",
        action="accepted",
        text="আমি ভাত খাই",
        replacement="খাই।",
        feedback_key="fbk-1",
        rule_id="bn.rule",
        subtype="grammar",
        source="rule",
        original_text="খাই",
        user_id="u-1",
    )
    result = feedback(payload)

    assert len(captured) == 1
    assert captured[0].model_dump() == payload.model_dump()
    assert result.id == 1


def test_api_check_compatibility_route_accepts_bangla_text(monkeypatch) -> None:
    def stub_analyze(payload: AnalyzeRequest) -> AnalyzeResponse:
        assert payload.text == "আমি  আমি ভাত খাই।"
        return AnalyzeResponse(
            text=payload.text,
            normalized_text=payload.text,
            corrected_text=payload.text,
            suggestions=[],
            runtime_warnings=["corrector_missing_checkpoint"],
            backend_warning="Sentence-level corrector is not loaded. Shuddho is running rules + spelling only.",
        )

    monkeypatch.setattr(app_module, "analyze", stub_analyze)

    response = check_canonical(
        ApiCheckRequest(text="আমি  আমি ভাত খাই।", language="bn")
    )

    assert response.language == "bn"
    assert response.normalizedText == "আমি  আমি ভাত খাই।"
    assert response.suggestions == []
    assert response.warnings == [
        "corrector_missing_checkpoint",
        "Sentence-level corrector is not loaded. Shuddho is running rules + spelling only.",
    ]


def test_api_check_accepts_minimal_payload() -> None:
    response = client.post("/api/check", json={"text": "আমি ভাত খাই।"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["llm"]["status"] == "skipped"


def test_api_check_accepts_fast_mode_without_bool_parsing_errors() -> None:
    response = client.post(
        "/api/check",
        json={
            "text": "গত মাসে আমি চিড়িয়াখানায় যাবে।",
            "language": "bn",
            "options": {
                "includeLLM": False,
                "asyncLLM": False,
                "llmMode": "none",
                "mode": "fast",
            },
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["llm"]["status"] == "skipped"


def test_api_check_accepts_smart_review_candidates_payload() -> None:
    response = client.post(
        "/api/check",
        json={
            "text": "গত মাসে আমি চিড়িয়াখানায় যাবে।",
            "language": "bn",
            "options": {
                "includeLLM": True,
                "asyncLLM": True,
                "llmMode": "review_candidates",
                "mode": "smart",
            },
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["llm"]["requested"] is True


def test_api_check_fast_timings_has_no_none() -> None:
    response = client.post(
        "/api/check",
        json={
            "text": "আমি ভাত খাই।",
            "language": "bn",
            "options": {"includeLLM": False, "asyncLLM": False, "mode": "fast", "llmMode": "none"},
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert "timings" in data
    assert all(value is not None for value in data["timings"].values())
    assert all(isinstance(value, (int, float)) for value in data["timings"].values())
    assert data["llm"]["status"] == "skipped"


def test_api_check_async_llm_timings_has_no_none() -> None:
    response = client.post(
        "/api/check",
        json={
            "text": "গত মাসে আমি চিড়িয়াখানায় যাবে।",
            "language": "bn",
            "options": {"includeLLM": True, "asyncLLM": True, "mode": "smart", "llmMode": "review_candidates"},
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert all(value is not None for value in data["timings"].values())
    assert all(isinstance(value, (int, float)) for value in data["timings"].values())
    if "llm_ms" in data["timings"]:
        assert isinstance(data["timings"]["llm_ms"], (int, float))
    assert isinstance(data.get("llm"), dict)


def test_api_check_response_validation_fallback_when_payload_invalid(monkeypatch) -> None:
    original_model = app_module.CanonicalCheckResponse

    class _BoomModel:
        def __init__(self, **_: object) -> None:
            raise ValidationError.from_exception_data("CanonicalCheckResponse", [])

    monkeypatch.setattr(app_module, "CanonicalCheckResponse", _BoomModel)
    response = client.post("/api/check", json={"text": "আমি ভাত খাই।", "language": "bn"})
    monkeypatch.setattr(app_module, "CanonicalCheckResponse", original_model)

    assert response.status_code == 200
    payload = response.json()
    assert "canonical_response_validation_error" in (payload.get("warnings") or [])
    assert all(value is not None for value in payload.get("timings", {}).values())


def test_api_check_mode_and_llmmode_strings_do_not_crash() -> None:
    response = client.post(
        "/api/check",
        json={
            "text": "আমি ভাত খাই।",
            "language": "bn",
            "options": {"includeLLM": True, "asyncLLM": True, "mode": "smart", "llmMode": "review_candidates"},
        },
    )
    assert response.status_code == 200
    assert isinstance(response.json().get("llm"), dict)



def test_health_route_returns_fast_ok_without_llm_keys(monkeypatch) -> None:
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    response = client.get("/health")

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["service"] == "shuddho-api"
    assert "llm" not in payload


def test_health_deep_does_not_call_llm_provider(monkeypatch) -> None:
    def fail_llm_call(*args, **kwargs):
        raise AssertionError("health/deep must not call Gemma")

    monkeypatch.setattr(app_module, "run_gemma_check", fail_llm_call)

    response = client.get("/health/deep")

    assert response.status_code == 200


def test_llm_debug_does_not_call_llm_provider(monkeypatch) -> None:
    monkeypatch.setattr(
        app_module,
        "run_gemma_check",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("debug must not call Gemma")),
    )
    assert client.get("/api/llm/debug").status_code == 200


def test_cors_preflight_allows_vercel_frontend_origin() -> None:
    response = client.options(
        "/health",
        headers={
            "Origin": "https://shuddho-web-editor.vercel.app",
            "Access-Control-Request-Method": "GET",
        },
    )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "https://shuddho-web-editor.vercel.app"

@pytest.mark.parametrize("origin,expected", [
    ("https://rukhai.vercel.app", 200),
    ("https://rukhai.vercel.app.attacker.example", 400),
    ("https://rukhai-preview.vercel.app", 400),
])
def test_live_branded_frontend_cors_preflight(origin, expected):
    response = client.options(
        "/api/check",
        headers={"Origin": origin, "Access-Control-Request-Method": "POST",
                 "Access-Control-Request-Headers": "content-type,authorization"},
    )
    assert response.status_code == expected
    if expected == 200:
        assert response.headers["access-control-allow-origin"] == origin
    else:
        assert "access-control-allow-origin" not in response.headers


def test_cors_preflight_allows_patch_for_conversation_rename() -> None:
    response = client.options(
        "/api/v1/conversations/00000000-0000-0000-0000-000000000001",
        headers={
            "Origin": "https://shuddho-web-editor.vercel.app",
            "Access-Control-Request-Method": "PATCH",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "https://shuddho-web-editor.vercel.app"
    assert response.headers.get("access-control-allow-credentials") == "true"
    assert "PATCH" in response.headers["access-control-allow-methods"]


def test_api_check_validation_returns_json_422_not_asgi_500() -> None:
    response = client.post("/api/check", json={"text": ""})
    assert response.status_code == 422
    payload = response.json()
    assert payload["error"] == "request_validation_error"


def test_cors_config_includes_vercel_frontend_origin() -> None:
    assert "https://shuddho-web-editor.vercel.app" in ALLOWED_ORIGINS


def test_health_reports_detector_and_corrector_status() -> None:
    response = health()
    payload = response.model_dump()
    detector_runtime = detector_service.runtime_status()
    corrector_runtime = corrector_service.runtime_status()

    assert response.ok is True
    assert response.service == "shuddho-api"
    assert response.status == "ok"
    assert response.backend_reachable is True
    assert response.detector_loaded is detector_service.is_loaded()
    assert response.detector_checkpoint == detector_service.checkpoint_path
    assert response.corrector_loaded is corrector_service.is_loaded()
    assert response.corrector_checkpoint == corrector_service.checkpoint_path
    assert response.allowed_origins == ALLOWED_ORIGINS
    assert set(payload) == {
        "ok",
        "service",
        "status",
        "version",
        "uptime_seconds",
        "allowed_origins_count",
        "config",
        "backend_reachable",
        "detector_loaded",
        "detector_checkpoint",
        "corrector_loaded",
        "corrector_checkpoint",
        "allowed_origins",
        "detector",
        "corrector",
        "analysis_profile",
        "degraded_reasons",
        "mode_capabilities",
    }
    assert response.detector.loaded is detector_runtime.loaded
    assert response.detector.enabled is detector_runtime.enabled
    assert response.detector.status == detector_runtime.status
    assert response.detector.reason == detector_runtime.reason
    assert response.detector.checkpoint == detector_runtime.checkpoint
    assert response.detector.backend_name == detector_runtime.backend_name
    assert response.detector.threshold == detector_runtime.threshold
    assert response.corrector.loaded is corrector_runtime.loaded
    assert response.corrector.enabled is corrector_runtime.enabled
    assert response.corrector.status == corrector_runtime.status
    assert response.corrector.reason == corrector_runtime.reason
    assert response.corrector.checkpoint == corrector_runtime.checkpoint
    assert response.corrector.backend_name == corrector_runtime.backend_name
    assert response.corrector.threshold == corrector_runtime.threshold
    assert response.analysis_profile in {
        "full_local",
        "backend_without_detector",
        "backend_without_corrector",
        "backend_rules_and_spell_only",
    }
    assert all(
        reason.startswith(("detector_", "corrector_"))
        for reason in response.degraded_reasons
    )
    assert set(response.mode_capabilities) == {"standard", "strict", "formal"}
    assert "rules" in response.mode_capabilities["standard"]
    assert "spell" in response.mode_capabilities["strict"]


def test_health_exposes_degraded_runtime_reasons(monkeypatch) -> None:
    class StubDetectorService:
        checkpoint_path = "artifacts/detector/detector-base"

        def is_loaded(self) -> bool:
            return False

        def runtime_status(self):
            return type(
                "DetectorStatus",
                (),
                {
                    "enabled": False,
                    "loaded": False,
                    "status": "disabled",
                    "reason": "SHUDDHO_DETECTOR_ENABLED=false disabled detector startup.",
                    "checkpoint": self.checkpoint_path,
                    "checkpoint_exists": True,
                    "backend_name": "disabled",
                    "threshold": 0.92,
                },
            )()

    class StubCorrectorService:
        checkpoint_path = "artifacts/corrector/corrector-base"

        def is_loaded(self) -> bool:
            return False

        def runtime_status(self):
            return type(
                "CorrectorStatus",
                (),
                {
                    "enabled": True,
                    "loaded": False,
                    "status": "missing_checkpoint",
                    "reason": "Corrector checkpoint could not be loaded from 'artifacts/corrector/corrector-base': missing required corrector checkpoint files: metadata.json",
                    "checkpoint": self.checkpoint_path,
                    "checkpoint_exists": False,
                    "backend_name": "disabled",
                    "threshold": 0.86,
                },
            )()

    monkeypatch.setattr(app_module, "detector_service", StubDetectorService())
    monkeypatch.setattr(app_module, "corrector_service", StubCorrectorService())

    response = app_module.health()

    assert response.analysis_profile == "backend_rules_and_spell_only"
    assert response.backend_reachable is True
    assert response.degraded_reasons == [
        "detector_disabled",
        "corrector_missing_checkpoint",
    ]
    assert (
        response.detector.reason
        == "SHUDDHO_DETECTOR_ENABLED=false disabled detector startup."
    )
    assert response.corrector.reason.startswith(
        "Corrector checkpoint could not be loaded"
    )
    assert (
        "sentence_level_local_corrector" not in response.mode_capabilities["standard"]
    )


def test_health_deep_reports_full_profile_when_mock_corrector_loaded(
    monkeypatch,
) -> None:
    class StubDetectorService:
        checkpoint_path = "artifacts/detector/detector-base"

        def is_loaded(self) -> bool:
            return True

        def runtime_status(self):
            return type(
                "DetectorStatus",
                (),
                {
                    "enabled": True,
                    "loaded": True,
                    "status": "ready",
                    "reason": None,
                    "checkpoint": self.checkpoint_path,
                    "checkpoint_exists": True,
                    "backend_name": "stub_detector",
                    "threshold": 0.92,
                },
            )()

    class StubCorrectorService:
        checkpoint_path = "artifacts/corrector/corrector-base"

        def is_loaded(self) -> bool:
            return True

        def runtime_status(self):
            return type(
                "CorrectorStatus",
                (),
                {
                    "enabled": True,
                    "loaded": True,
                    "status": "ready",
                    "reason": None,
                    "checkpoint": self.checkpoint_path,
                    "checkpoint_exists": True,
                    "backend_name": "stub_corrector",
                    "threshold": 0.86,
                },
            )()

    monkeypatch.setattr(app_module, "detector_service", StubDetectorService())
    monkeypatch.setattr(app_module, "corrector_service", StubCorrectorService())

    response = app_module.health_deep()

    assert response.corrector.status == "ready"
    assert response.corrector.loaded is True
    assert response.analysis_profile == "full_local"
    assert response.degraded_reasons == []
    assert "sentence_level_local_corrector" in response.mode_capabilities["standard"]


def test_cors_allows_extension_origin() -> None:
    origin = "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

    assert re.fullmatch(ALLOWED_ORIGIN_REGEX, origin)


def test_cors_allows_localhost_dev_origin() -> None:
    origin = "http://localhost:5173"

    assert re.fullmatch(ALLOWED_ORIGIN_REGEX, origin)


def test_default_allowed_origins_include_local_dev_hosts() -> None:
    assert "http://127.0.0.1:5173" in ALLOWED_ORIGINS
    assert "http://localhost:5173" in ALLOWED_ORIGINS


def test_parse_allowed_origins_can_include_production_frontend_origin() -> None:
    allowed_origins = _parse_allowed_origins(
        "http://127.0.0.1:5173, https://shuddho-web-editor.vercel.app"
    )

    assert allowed_origins == [
        "http://127.0.0.1:5173",
        "http://localhost:5173",
        "https://shuddho-web-editor.vercel.app",
        "https://rukhai.vercel.app",
    ]


def test_parse_allowed_origins_supports_trycloudflare_origin() -> None:
    allowed_origins = _parse_allowed_origins(
        "https://random-name.trycloudflare.com, https://shuddho-web-editor.vercel.app"
    )

    assert allowed_origins == [
        "http://127.0.0.1:5173",
        "http://localhost:5173",
        "https://shuddho-web-editor.vercel.app",
        "https://rukhai.vercel.app",
        "https://random-name.trycloudflare.com",
    ]


def test_parse_allowed_origins_keeps_default_frontend_origin_when_env_lists_only_local_hosts() -> (
    None
):
    allowed_origins = _parse_allowed_origins(
        "http://127.0.0.1:5173, http://localhost:5173"
    )

    assert allowed_origins == [
        "http://127.0.0.1:5173",
        "http://localhost:5173",
        "https://shuddho-web-editor.vercel.app",
        "https://rukhai.vercel.app",
    ]


def test_analyze_route_forwards_mode_to_analysis_pipeline(monkeypatch) -> None:
    recorded_call: dict[str, object] = {}

    class StubPipeline:
        def analyze(
            self, text: str, personal_dictionary: list[str] | None, mode: AnalyzeMode
        ) -> AnalyzeResponse:
            recorded_call["text"] = text
            recorded_call["personal_dictionary"] = personal_dictionary
            recorded_call["mode"] = mode
            return AnalyzeResponse(
                text=text, normalized_text=text, corrected_text=text, suggestions=[]
            )

    class StubFeedbackStore:
        def load_personal_dictionary(self, user_id: str | None = None) -> list[str]:
            assert user_id is None
            return []

        def load_suppressed_keys(self, user_id: str | None = None) -> set[str]:
            assert user_id is None
            return set()

    monkeypatch.setattr(app_module, "analysis_pipeline", StubPipeline())
    monkeypatch.setattr(app_module, "feedback_store", StubFeedbackStore())

    response = analyze(
        AnalyzeRequest(
            text="বাংলা",
            personal_dictionary=["নিজস্ব শব্দ"],
            mode=AnalyzeMode.FORMAL,
        )
    )

    assert response.suggestions == []
    assert recorded_call == {
        "text": "বাংলা",
        "personal_dictionary": ["নিজস্ব শব্দ"],
        "mode": AnalyzeMode.FORMAL,
    }
    assert response.corrected_text == "বাংলা"


def test_analyze_route_merges_user_dictionary_and_filters_suppressed_suggestions(
    monkeypatch,
) -> None:
    recorded_call: dict[str, object] = {}

    class StubPipeline:
        def analyze(
            self, text: str, personal_dictionary: list[str] | None, mode: AnalyzeMode
        ) -> AnalyzeResponse:
            recorded_call["text"] = text
            recorded_call["personal_dictionary"] = personal_dictionary
            recorded_call["mode"] = mode
            return AnalyzeResponse(
                text=text,
                normalized_text=text,
                corrected_text="আমি।",
                suggestions=[
                    _suggestion(
                        "REP_001", "আমি আমি", ["আমি"], suppression_key="sup_hidden"
                    ),
                    _suggestion(
                        "PUNC_001",
                        "।।",
                        ["।"],
                        category=SuggestionCategory.PUNCTUATION,
                        suppression_key="sup_visible",
                        span_start=7,
                    ),
                ],
            )

    class StubFeedbackStore:
        def load_personal_dictionary(self, user_id: str | None = None) -> list[str]:
            assert user_id == "web-user"
            return ["সংরক্ষিত শব্দ"]

        def load_suppressed_keys(self, user_id: str | None = None) -> set[str]:
            assert user_id == "web-user"
            return {"sup_hidden"}

    monkeypatch.setattr(app_module, "analysis_pipeline", StubPipeline())
    monkeypatch.setattr(app_module, "feedback_store", StubFeedbackStore())

    response = analyze(
        AnalyzeRequest(
            text="আমি আমি।।",
            personal_dictionary=["নিজস্ব শব্দ", "সংরক্ষিত শব্দ"],
            mode=AnalyzeMode.STRICT,
            user_id="web-user",
        )
    )

    assert recorded_call == {
        "text": "আমি আমি।।",
        "personal_dictionary": ["নিজস্ব শব্দ", "সংরক্ষিত শব্দ"],
        "mode": AnalyzeMode.STRICT,
    }
    assert [suggestion.rule_id for suggestion in response.suggestions] == ["PUNC_001"]
    assert response.corrected_text == "আমি আমি।"


def test_health_deep_reports_runtime_lexicon_metadata() -> None:
    response = health_deep()

    assert response.backend_reachable is True
    assert response.last_startup_timestamp is not None
    assert response.backend_version
    assert response.env_file_path
    assert response.lexicon.runtime_source
    assert response.lexicon.runtime_source_of_truth in {
        "csv_runtime",
        "built_runtime_csv",
        "seed_fallback",
    }
    assert response.lexicon.accepted_word_count >= 0
    assert response.lexicon.candidate_word_count >= 0
    assert response.lexicon.correction_map_count >= 0
    assert response.lexicon.restart_required is True


def test_analyze_route_preserves_runtime_metadata_from_pipeline(monkeypatch) -> None:
    class StubPipeline:
        def analyze(
            self, text: str, personal_dictionary: list[str] | None, mode: AnalyzeMode
        ) -> AnalyzeResponse:
            assert personal_dictionary == ["নিজস্ব"]
            assert mode == AnalyzeMode.STANDARD
            return AnalyzeResponse(
                text=text,
                normalized_text=text,
                corrected_text=text,
                suggestions=[],
                analysis_profile="backend_without_corrector",
                runtime_source="backend_without_corrector",
                runtime_warnings=["corrector_missing_checkpoint"],
                used_detector=True,
                used_corrector=False,
                lexicon_source="words_clean.csv",
                lexicon_version="abc123",
                backend_version="from-pipeline",
                sentence_count=2,
                request_mode_applied=AnalyzeMode.STANDARD,
            )

    class StubFeedbackStore:
        def load_personal_dictionary(self, user_id: str | None = None) -> list[str]:
            assert user_id is None
            return []

        def load_suppressed_keys(self, user_id: str | None = None) -> set[str]:
            assert user_id is None
            return set()

    monkeypatch.setattr(app_module, "analysis_pipeline", StubPipeline())
    monkeypatch.setattr(app_module, "feedback_store", StubFeedbackStore())

    response = analyze(
        AnalyzeRequest(
            text="আমি বাংলা। আমি আসি।",
            personal_dictionary=["নিজস্ব"],
            mode=AnalyzeMode.STANDARD,
        )
    )

    assert response.analysis_profile == "backend_without_corrector"
    assert response.runtime_source == "backend_without_corrector"
    assert response.runtime_warnings == ["corrector_missing_checkpoint"]
    assert response.used_detector is True
    assert response.used_corrector is False
    assert response.lexicon_source == app_module.spell_engine.lexicon_source
    assert response.lexicon_version == app_module.spell_engine.lexicon_version
    assert response.backend_version == app_module.BACKEND_VERSION
    assert response.sentence_count == 2


def _suggestion(
    rule_id: str,
    original_text: str,
    replacements: list[str],
    *,
    category: SuggestionCategory = SuggestionCategory.GRAMMAR,
    suppression_key: str | None = None,
    span_start: int = 0,
) -> Suggestion:
    return Suggestion(
        id=rule_id.lower(),
        rule_id=rule_id,
        category=category,
        subtype=rule_id.lower(),
        span_start=span_start,
        span_end=span_start + len(original_text),
        original_text=original_text,
        replacement_options=replacements,
        confidence=0.95,
        explanation_bn="",
        explanation_en="",
        source=SuggestionSource.RULE,
        severity=SuggestionSeverity.MEDIUM,
        suppression_key=suppression_key,
    )


def test_llm_auto_enabled_when_key_set_and_unset_enable(monkeypatch) -> None:
    monkeypatch.setenv("SHUDDHO_LLM_PROVIDER", "gemma")
    monkeypatch.delenv("SHUDDHO_ENABLE_LLM", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "key")
    enabled, _, _, _ = app_module._llm_config()
    assert enabled is True


def test_llm_auto_disabled_without_key(monkeypatch) -> None:
    monkeypatch.setenv("SHUDDHO_LLM_PROVIDER", "gemma")
    monkeypatch.delenv("SHUDDHO_ENABLE_LLM", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    enabled, _, _, _ = app_module._llm_config()
    assert enabled is False


def test_llm_false_overrides_key(monkeypatch) -> None:
    monkeypatch.setenv("SHUDDHO_LLM_PROVIDER", "gemma")
    monkeypatch.setenv("SHUDDHO_ENABLE_LLM", "false")
    monkeypatch.setenv("GOOGLE_API_KEY", "key")
    enabled, _, _, _ = app_module._llm_config()
    assert enabled is False


def test_health_deep_gemma_details(monkeypatch) -> None:
    monkeypatch.setenv("SHUDDHO_LLM_PROVIDER", "gemma")
    monkeypatch.setenv("GOOGLE_API_KEY", "key")
    monkeypatch.setenv("SHUDDHO_ENABLE_LLM", "true")
    resp = health_deep().model_dump()
    assert resp["llm"]["provider"] == "gemma"
    assert resp["llm"]["model"] == "gemma-4-26b-a4b-it"
    assert resp["llm"]["configured"] is True


def test_ai_check_invalid_json_warning(monkeypatch) -> None:
    monkeypatch.setenv("SHUDDHO_LLM_PROVIDER", "gemma")
    monkeypatch.setenv("SHUDDHO_ENABLE_LLM", "true")
    monkeypatch.setenv("GOOGLE_API_KEY", "key")
    def stub(**kwargs):
        return {"suggestions": [], "warnings": ["gemma_invalid_json"], "provider": "gemma", "model": "gemma-4-26b-a4b-it", "raw_used": False}
    monkeypatch.setattr(app_module, "run_gemma_check", stub)
    response = ai_check(app_module.AiCheckRequest(text="আমি আজ স্কুলে গেছিলাম।", language="bn"))
    assert "gemma_invalid_json" in response.warnings


def test_api_check_returns_local_when_gemma_fails(monkeypatch) -> None:
    monkeypatch.setenv("SHUDDHO_LLM_PROVIDER", "gemma")
    monkeypatch.setenv("SHUDDHO_ENABLE_LLM", "true")
    monkeypatch.setenv("SHUDDHO_LLM_ON_CHECK", "always")
    monkeypatch.setenv("GOOGLE_API_KEY", "key")
    monkeypatch.setattr(app_module, "run_gemma_check", lambda **kwargs: {"suggestions": [], "warnings": ["gemma_request_failed"], "provider": "gemma", "model": "gemma-4-26b-a4b-it", "raw_used": False})
    response = check_canonical(CanonicalCheckRequest(text="আমি  আমি ভাত খাই।", language="bn"))
    assert isinstance(response.suggestions, list)
    assert "gemma_request_failed" in response.warnings

def test_api_check_accepts_minimal_payload() -> None:
    response = client.post("/api/check", json={"text": "আমি ভাত খাই।"})
    assert response.status_code == 200
    assert response.json()["llm"]["status"] == "skipped"


def test_api_check_accepts_fast_local_payload() -> None:
    response = client.post("/api/check", json={"text": "গত মাসে আমি চিড়িয়াখানায় যাবে।", "language": "bn", "options": {"includeLLM": False, "mode": "fast"}})
    assert response.status_code == 200
    assert response.json()["llm"]["requested"] is False


def test_api_check_accepts_deep_ai_review_payload() -> None:
    response = client.post("/api/check", json={"text": "গত মাসে আমি চিড়িয়াখানায় যাবে।", "language": "bn", "options": {"includeLLM": True, "asyncLLM": True, "llmMode": "review_candidates", "mode": "smart"}})
    assert response.status_code == 200
    assert response.json()["llm"]["requested"] is True


def test_api_check_accepts_camel_case() -> None:
    response = client.post("/api/check", json={"text": "আমি ভাত খাই।", "documentId": "doc1", "userId": "user1", "language": "bn-BD"})
    assert response.status_code == 200


def test_invalid_request_returns_request_validation_error() -> None:
    response = client.post("/api/check", json={})
    assert response.status_code == 422
    assert response.json()["error"] == "request_validation_error"


def test_api_llm_debug_never_returns_api_key(monkeypatch) -> None:
    monkeypatch.setenv("SHUDDHO_LLM_PROVIDER", "gemma")
    monkeypatch.setenv("GOOGLE_API_KEY", "secret-token")
    payload = client.get("/api/llm/debug").json()
    assert "secret-token" not in str(payload)


def test_version_returns_validation_fix_version() -> None:
    payload = client.get("/version").json()
    assert payload["llm_pipeline_version"] == "validation-fix-v1"


def test_api_check_include_llm_false_has_explicit_skip_reason(monkeypatch) -> None:
    monkeypatch.setenv("SHUDDHO_ENABLE_LLM", "true")
    response = client.post("/api/check", json={"text": "আমি  আমি ভাত খাই।", "language": "bn", "options": {"includeLLM": False, "mode": "fast", "llmMode": "none"}})
    assert response.status_code == 200
    payload = response.json()
    assert payload["llm_requested"] is False
    assert payload["llm_status"] == "skipped"
    assert payload["llm"]["skip_reason"] == "include_llm_false"
    assert isinstance(payload["suggestions"], list)


def test_api_check_env_always_forces_llm_when_include_llm_false(monkeypatch) -> None:
    calls = []

    def fake_run_ai_check(text, request_id, local_suggestions=None, timeout_seconds=None):
        calls.append({"text": text, "local_suggestions": list(local_suggestions or [])})
        return app_module.AiCheckResponse(
            suggestions=[],
            provider="gemma",
            model="gemma-4-26b-a4b-it",
            llm_enabled=True,
            configured=True,
            called=True,
            parsed=True,
            status="completed_empty",
            response_mode="json_schema",
        )

    monkeypatch.setattr(app_module, "_run_ai_check", fake_run_ai_check)
    monkeypatch.setenv("SHUDDHO_ENABLE_LLM", "true")
    monkeypatch.setenv("SHUDDHO_LLM_PROVIDER", "gemma")
    monkeypatch.setenv("SHUDDHO_LLM_ON_CHECK", "always")
    monkeypatch.setenv("GOOGLE_API_KEY", "fake-key")

    response = client.post(
        "/api/check",
        json={
            "text": "আমি  আমি ভাত খাই।",
            "language": "bn",
            "options": {"includeLLM": False, "asyncLLM": False, "mode": "fast", "llmMode": "none"},
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert calls
    assert payload["llm_requested"] is True
    assert payload["llm_attempted"] is True
    assert payload["llm_status"] == "completed_empty"
    assert payload["llm"]["skip_reason"] is None
    assert payload["diagnostics"]["llm"]["requested"] is True
    assert payload["diagnostics"]["llm"]["attempted"] is True
    assert payload["diagnostics"]["llm"]["http_status"] is None
    assert payload["rejected_ai_suggestion_count"] == 0











def test_api_check_include_llm_false_skips_llm(monkeypatch) -> None:
    called = False

    def fail_run_ai_check(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("LLM should not run when includeLLM=false")

    monkeypatch.setattr(app_module, "_run_ai_check", fail_run_ai_check)
    response = check_canonical(
        ApiCheckRequest(
            text="আমি ভাত খাই।",
            language="bn",
            options={"includeLLM": False, "asyncLLM": False, "mode": "fast", "llmMode": "none"},
        )
    )
    assert called is False
    assert response.llm_requested is False
    assert response.llm_attempted is False
    assert response.llm_status == "skipped"


def test_api_check_include_llm_true_merges_valid_ai(monkeypatch) -> None:
    monkeypatch.setenv("SHUDDHO_ENABLE_LLM", "true")
    monkeypatch.setenv("SHUDDHO_LLM_PROVIDER", "gemma")
    monkeypatch.setenv("GOOGLE_API_KEY", "fake-key")
    monkeypatch.setenv("GEMMA_MODEL", "gemma-4-26b-a4b-it")

    def fake_run_ai_check(text, request_id, local_suggestions=None, timeout_seconds=None):
        return app_module.AiCheckResponse(
            suggestions=[
                {
                    "id": "ai-1",
                    "sentenceId": "s_0",
                    "original": "ভাত",
                    "replacement": "ভাতটা",
                    "issueType": "clarity",
                    "severity": "low",
                    "explanation": "আরও নির্দিষ্ট করুন",
                    "confidence": 0.9,
                    "start": 4,
                    "end": 7,
                }
            ],
            correctedText="আমি ভাতটা খাই।",
            documentAssessment={"summary": "ok"},
            provider="gemma",
            model="gemma-4-26b-a4b-it",
            llm_enabled=True,
            configured=True,
            called=True,
            parsed=True,
            status="completed",
            response_mode="json_schema",
        )

    monkeypatch.setattr(app_module, "_run_ai_check", fake_run_ai_check)
    response = check_canonical(
        ApiCheckRequest(
            text="আমি ভাত খাই।",
            language="bn",
            options={"includeLLM": True, "asyncLLM": False, "mode": "smart", "llmMode": "review_candidates"},
        )
    )
    assert response.llm_requested is True
    assert response.llm_attempted is True
    assert response.llm_used is True
    assert response.llm_provider == "gemma"
    assert response.llm_model == "gemma-4-26b-a4b-it"
    assert response.ai_suggestion_count == 1
    assert any(s.originalText == "ভাত" and s.provider == "gemma" for s in response.suggestions)


def test_api_check_gemma_mock_returns_three_ai_suggestions(monkeypatch) -> None:
    monkeypatch.setenv("SHUDDHO_ENABLE_LLM", "true")
    monkeypatch.setenv("SHUDDHO_LLM_PROVIDER", "gemma")
    monkeypatch.setenv("GOOGLE_API_KEY", "fake-key")
    monkeypatch.setenv("GEMMA_MODEL", "gemma-4-26b-a4b-it")
    text = "আমি  ভাত খাই। তুমি পানি খাই। সে সে স্কুলে যায়"

    def fake_run_ai_check(text, request_id, local_suggestions=None, timeout_seconds=None):
        return app_module.AiCheckResponse(
            suggestions=[
                {"id": "ai-spacing", "sentenceId": "s_0", "original": "আমি  ভাত", "replacement": "আমি ভাত", "issueType": "spacing", "severity": "low", "explanation": "অতিরিক্ত ফাঁক", "confidence": 0.86},
                {"id": "ai-grammar", "sentenceId": "s_1", "original": "খাই", "replacement": "খাও", "issueType": "grammar", "severity": "medium", "explanation": "ব্যক্তি অনুযায়ী ক্রিয়া", "confidence": 0.84, "start": 999, "end": 1002},
                {"id": "ai-repeat", "sentenceId": "s_2", "original": "সে সে", "replacement": "সে", "issueType": "repeated_word", "severity": "medium", "explanation": "পুনরাবৃত্ত শব্দ", "confidence": 0.82},
            ],
            correctedText="আমি ভাত খাই। তুমি পানি খাও। সে স্কুলে যায়",
            documentAssessment={"summary": "তিনটি সংশোধন দরকার", "overallQuality": "fair", "language": "bn"},
            provider="gemma",
            model="gemma-4-26b-a4b-it",
            llm_enabled=True,
            configured=True,
            called=True,
            parsed=True,
            status="completed",
            response_mode="json_schema",
            ai_raw_suggestion_count=3,
        )

    monkeypatch.setattr(app_module, "_run_ai_check", fake_run_ai_check)
    response = client.post("/api/check", json={"text": text, "language": "bn", "options": {"includeLLM": True, "asyncLLM": False}})
    assert response.status_code == 200
    payload = response.json()
    ai_suggestions = [s for s in payload["suggestions"] if s.get("source") in {"model", "hybrid"}]
    assert payload["llm_status"] == "completed"
    assert payload["ai_suggestion_count"] == 3
    assert payload["rejected_ai_suggestion_count"] == 0
    assert payload["diagnostics"]["ai_raw_suggestion_count"] == 3
    assert payload["diagnostics"]["ai_valid_suggestion_count"] == 3
    assert payload["diagnostics"]["ai_rejected_suggestion_count"] == 0
    assert payload["diagnostics"]["ai_empty_reason"] is None
    assert {s["type"] for s in ai_suggestions} >= {"spacing", "grammar", "repeated_word"}
    assert len(ai_suggestions) >= 3




def test_api_check_local_suggestions_continue_when_corrector_missing(monkeypatch) -> None:
    monkeypatch.setenv("SHUDDHO_LLM_ON_CHECK", "manual")

    class StubCorrectorService:
        checkpoint_path = "artifacts/corrector/corrector-base"

        def is_loaded(self) -> bool:
            return False

        def runtime_status(self):
            return type(
                "CorrectorStatus",
                (),
                {
                    "enabled": True,
                    "loaded": False,
                    "status": "missing_checkpoint",
                    "reason": "missing required corrector checkpoint files: best_model.pt",
                    "checkpoint": self.checkpoint_path,
                    "checkpoint_exists": False,
                    "backend_name": "disabled",
                    "threshold": 0.86,
                },
            )()

    monkeypatch.setattr(app_module, "corrector_service", StubCorrectorService())
    response = check_canonical(
        ApiCheckRequest(
            text="আমি  আমি ভাত খাই।",
            language="bn",
            options={"includeLLM": False, "asyncLLM": False, "mode": "fast", "llmMode": "none"},
        )
    )

    assert response.local_suggestion_count == len(response.suggestions)
    assert response.local_suggestion_count > 0
    assert "corrector_missing_checkpoint" in response.warnings
    assert response.diagnostics["backendReachable"] is True
    assert response.diagnostics["backendStatus"] == "ok"
    assert response.diagnostics["correctorLoaded"] is False
    assert response.diagnostics["correctorReason"] == "missing required corrector checkpoint files: best_model.pt"


def test_api_check_calls_gemma_when_llm_configured_and_corrector_missing(monkeypatch) -> None:
    class StubCorrectorService:
        checkpoint_path = "artifacts/corrector/corrector-base"

        def is_loaded(self) -> bool:
            return False

        def runtime_status(self):
            return type(
                "CorrectorStatus",
                (),
                {
                    "enabled": True,
                    "loaded": False,
                    "status": "missing_checkpoint",
                    "reason": "missing required corrector checkpoint files: best_model.pt",
                    "checkpoint": self.checkpoint_path,
                    "checkpoint_exists": False,
                    "backend_name": "disabled",
                    "threshold": 0.86,
                },
            )()

    calls = []

    def fake_run_ai_check(text, request_id, local_suggestions=None, timeout_seconds=None):
        calls.append({"text": text, "local_suggestions": list(local_suggestions or [])})
        return app_module.AiCheckResponse(
            suggestions=[],
            provider="gemma",
            model="gemma-4-26b-a4b-it",
            llm_enabled=True,
            configured=True,
            called=True,
            parsed=True,
            status="completed_empty",
            response_mode="json_schema",
        )

    monkeypatch.setattr(app_module, "corrector_service", StubCorrectorService())
    monkeypatch.setattr(app_module, "_run_ai_check", fake_run_ai_check)
    monkeypatch.setenv("SHUDDHO_ENABLE_LLM", "true")
    monkeypatch.setenv("SHUDDHO_LLM_PROVIDER", "gemma")
    monkeypatch.setenv("GOOGLE_API_KEY", "fake-key")
    monkeypatch.setenv("GEMMA_MODEL", "gemma-4-26b-a4b-it")

    response = check_canonical(
        ApiCheckRequest(
            text="আমি  আমি ভাত খাই।",
            language="bn",
            options={"includeLLM": True, "asyncLLM": False, "mode": "smart", "llmMode": "review_candidates"},
        )
    )

    assert calls
    assert response.llm_requested is True
    assert response.llm_attempted is True
    assert response.llm_provider == "gemma"
    assert response.llm_model == "gemma-4-26b-a4b-it"
    assert "corrector_missing_checkpoint" in response.warnings
    assert response.diagnostics["llmEnabled"] is True
    assert response.diagnostics["llmConfigured"] is True
    assert response.diagnostics["llmProvider"] == "gemma"
    assert response.diagnostics["llmModel"] == "gemma-4-26b-a4b-it"


def test_llm_debug_does_not_expose_api_key(monkeypatch) -> None:
    monkeypatch.setenv("SHUDDHO_ENABLE_LLM", "true")
    monkeypatch.setenv("SHUDDHO_LLM_PROVIDER", "gemma")
    monkeypatch.setenv("GOOGLE_API_KEY", "sk-secret-value")
    monkeypatch.setenv("GEMMA_MODEL", "gemma-4-26b-a4b-it")
    response = app_module.llm_debug()
    rendered = json.dumps(response)
    assert response["api_key_present"] is True
    assert "sk-secret-value" not in rendered
    assert response["provider"] == "gemma"
    assert response["model"] == "gemma-4-26b-a4b-it"
    assert "timeout_settings" in response
    assert response["circuit_state"] in {"open", "closed"}


def test_health_shapes_include_lightweight_process_fields() -> None:
    response = app_module.health()
    assert response.ok is True
    assert response.version
    assert response.uptime_seconds >= 0
    assert response.allowed_origins_count == len(response.allowed_origins)
    assert "llm_provider" in response.config


def test_health_deep_shape_includes_llm_without_secret(monkeypatch) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "sk-secret-value")
    response = app_module.health_deep()
    rendered = response.model_dump_json()
    assert response.ok is True
    assert isinstance(response.llm, dict)
    assert "sk-secret-value" not in rendered


def test_api_check_reports_rejected_ai_suggestions(monkeypatch) -> None:
    monkeypatch.setenv("SHUDDHO_ENABLE_LLM", "true")
    monkeypatch.setenv("SHUDDHO_LLM_PROVIDER", "gemma")
    monkeypatch.setenv("GOOGLE_API_KEY", "fake-key")

    def fake_run_ai_check(text, request_id, local_suggestions=None, timeout_seconds=None):
        return app_module.AiCheckResponse(
            suggestions=[{"id": "bad", "sentenceId": "s_0", "original": "নেই", "replacement": "আছে", "issueType": "grammar", "confidence": 0.9}],
            provider="gemma",
            model="gemma-4-26b-a4b-it",
            llm_enabled=True,
            configured=True,
            called=True,
            parsed=True,
            status="completed",
            response_mode="json_schema",
        )

    monkeypatch.setattr(app_module, "_run_ai_check", fake_run_ai_check)
    response = check_canonical(
        ApiCheckRequest(
            text="আমি ভাত খাই।",
            language="bn",
            options={"includeLLM": True, "asyncLLM": False, "mode": "smart", "llmMode": "review_candidates"},
        )
    )
    assert response.llm_status == "completed_rejected"
    assert response.rejected_ai_suggestion_count == 1
    assert "ai_suggestions_rejected" in response.warnings
    assert response.diagnostics["llm"]["rejection_warnings"]


def test_safe_cors_accepts_exact_production_origin() -> None:
    origin = "https://shuddho-web-editor.vercel.app"
    assert origin in ALLOWED_ORIGINS


def test_safe_cors_rejects_unrelated_vercel_and_attacker_domain() -> None:
    assert "https://evil-project.vercel.app" not in ALLOWED_ORIGINS
    assert not re.fullmatch(ALLOWED_ORIGIN_REGEX, "https://evil-project.vercel.app")
    assert not re.fullmatch(ALLOWED_ORIGIN_REGEX, "https://vercel.app.attacker.example")


def test_cors_preflight_health_and_post_echo_production_origin() -> None:
    origin = "https://shuddho-web-editor.vercel.app"
    preflight = client.options(
        "/api/check",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == origin
    assert preflight.headers.get("access-control-allow-credentials") == "true"
    assert preflight.headers["access-control-allow-origin"] != "*"

    health_response = client.get("/health", headers={"Origin": origin})
    assert health_response.status_code == 200
    assert health_response.headers["access-control-allow-origin"] == origin

    post = client.post(
        "/api/check",
        headers={"Origin": origin},
        json={"text": "আমি বাংলা লিখি  ।। বাংলা বাংলা ভাষা খুব সুন্দর !!", "language": "bn", "options": {"includeLLM": False, "asyncLLM": False, "llmMode": "none", "mode": "fast"}},
    )
    assert post.status_code == 200
    assert post.headers["access-control-allow-origin"] == origin
    assert post.json()["local_suggestion_count"] == 5


def test_llm_cache_hit_normalizes_succeeded_status(monkeypatch) -> None:
    key = "pytest-cache"
    with app_module.llm_jobs_lock:
        app_module.llm_jobs[key] = {"job_id": key, "status": "succeeded", "llm_status": "succeeded", "suggestions": [], "created_at": time.time()}
    response = client.get(f"/api/llm/review/{key}")
    assert response.json()["status"] == "completed"
    assert response.json()["llm_status"] == "completed"


def _fake_provider_result(status="completed", suggestions=None, provider="gemma", model="gemma-3.5-flash", warnings=None):
    return {
        "suggestions": suggestions if suggestions is not None else [],
        "correctedText": "আমি বাংলা লিখি।। বাংলা ভাষা খুব সুন্দর !!",
        "documentAssessment": {"summary": "ok", "overallQuality": "good", "language": "bn"},
        "warnings": warnings or [],
        "provider": provider,
        "model": model,
        "called": True,
        "configured": True,
        "parsed": status in {"completed", "completed_empty", "completed_rejected"},
        "status": status,
        "response_mode": "json_schema",
        "http_status": 200 if status == "completed" else None,
        "usage": {"total_tokens": 10},
        "timings": {"llm_ms": 1},
        "ai_raw_suggestion_count": len(suggestions or []),
    }


def _local_suggestions(text: str):
    start = text.index("।।")
    return [{
        "id": "local-punctuation", "ruleId": "bn.punctuation", "type": "punctuation",
        "originalText": "।।", "suggestedText": "।", "replacementOptions": ["।"],
        "explanationBn": "একটি দাঁড়ি যথেষ্ট।", "span": {"startIndex": start, "endIndex": start + 2},
        "confidence": 0.9, "source": "rule", "provider": "local",
    }]


def test_async_llm_job_contract_valid_ai_merges_local(monkeypatch):
    text = "আমি বাংলা লিখি।। বাংলা ভাষা খুব সুন্দর !!"
    ai_suggestion = {"id": "ai-1", "sentenceId": "s_0", "original": "!!", "replacement": "!", "issueType": "punctuation", "severity": "low", "explanation": "একটি বিস্ময়চিহ্ন যথেষ্ট।", "confidence": 0.9, "start": text.index("!!"), "end": text.index("!!") + 2}
    monkeypatch.setattr(app_module, "_run_ai_check", lambda *args, **kwargs: app_module.AiCheckResponse(**_fake_provider_result(suggestions=[ai_suggestion])))
    app_module.llm_cache.clear()
    job_id = "llm_pytest_valid"
    app_module.llm_jobs[job_id] = {}
    app_module._run_llm_job(job_id, text, [], _local_suggestions(text), "req-1")
    job = app_module.llm_jobs[job_id]
    assert job["status"] == "completed"
    assert job["llm_used"] is True
    assert job["llm_provider"] == "gemma"
    assert job["ai_valid_suggestion_count"] == 1
    assert job["local_suggestion_count"] == 1
    assert len(job["suggestions"]) >= 2
    assert job["llm"]["used"] is True


def test_async_llm_job_completed_empty_preserves_local(monkeypatch):
    monkeypatch.setattr(app_module, "_run_ai_check", lambda *args, **kwargs: app_module.AiCheckResponse(**_fake_provider_result(status="completed_empty", suggestions=[])))
    app_module.llm_cache.clear()
    job_id = "llm_pytest_empty"
    app_module.llm_jobs[job_id] = {}
    text = "আমি বাংলা লিখি।।"
    app_module._run_llm_job(job_id, text, [], _local_suggestions(text), "req-2")
    job = app_module.llm_jobs[job_id]
    assert job["status"] == "completed_empty"
    assert job["llm_used"] is True
    assert job["ai_empty_reason"] == "model_returned_no_suggestions"
    assert [item["id"] for item in job["suggestions"]] == ["local-punctuation"]
    assert job["suggestions"][0]["span"] == _local_suggestions(text)[0]["span"]


def test_async_llm_job_completed_rejected_preserves_local(monkeypatch):
    text = "আমি বাংলা লিখি।।"
    # Preserve provider raw count as if validation rejected one raw suggestion.
    def rejected(*args, **kwargs):
        payload = _fake_provider_result(status="completed_rejected", suggestions=[], warnings=["ai_suggestions_rejected"])
        payload["ai_raw_suggestion_count"] = 1
        return app_module.AiCheckResponse(**payload)
    monkeypatch.setattr(app_module, "_run_ai_check", rejected)
    app_module.llm_cache.clear()
    job_id = "llm_pytest_rejected"
    app_module.llm_jobs[job_id] = {}
    app_module._run_llm_job(job_id, text, [], _local_suggestions(text), "req-3")
    job = app_module.llm_jobs[job_id]
    assert job["status"] == "completed_rejected"
    assert job["llm_used"] is True
    assert job["ai_raw_suggestion_count"] == 1
    assert job["ai_valid_suggestion_count"] == 0
    assert job["ai_rejected_suggestion_count"] == 1
    assert [item["id"] for item in job["suggestions"]] == ["local-punctuation"]
    assert job["suggestions"][0]["span"] == _local_suggestions(text)[0]["span"]




def test_async_llm_failure_payload_preserves_local(monkeypatch):
    monkeypatch.setattr(app_module, "_run_ai_check", lambda *args, **kwargs: app_module.AiCheckResponse(**_fake_provider_result(status="timeout", warnings=["gemma_timeout"])))
    app_module.llm_cache.clear()
    job_id = "llm_pytest_fail"
    app_module.llm_jobs[job_id] = {}
    text = "আমি বাংলা লিখি।।"
    app_module._run_llm_job(job_id, text, [], _local_suggestions(text), "req-4")
    job = app_module.llm_jobs[job_id]
    assert job["status"] == "timeout"
    assert job["llm_used"] is False
    assert [item["id"] for item in job["suggestions"]] == ["local-punctuation"]
    assert job["suggestions"][0]["span"] == _local_suggestions(text)[0]["span"]


def test_cors_origin_parser_accepts_canonical_and_rejects_malformed():
    origins = app_module._parse_allowed_origins("SHUDDHO_ALLOWED_ORIGINS=https://evil.example,https://attacker.example/path")
    assert "https://shuddho-web-editor.vercel.app" in origins
    assert "https://evil.example" not in origins
    assert "https://attacker.example" not in origins
    assert not any("rumman52s-projects.vercel.app" in origin for origin in origins)


@pytest.mark.parametrize("invalid_origin", [
    "https://[broken",
    "https://bad.example?query",
    "https://bad.example/#fragment",
    "https://bad.example/;parameter",
    "https://bad.example///",
    "https://user@bad.example",
    "https://bad.example:invalid",
    "https://bad.example:65536",
    "https://bad.example:",
    "https://bad.exa\tmple",
    "https://*.example",
])
def test_malformed_cors_item_is_ignored_without_losing_valid_origins(invalid_origin):
    allowed = app_module._parse_allowed_origins(
        f"{invalid_origin}, https://approved.example:8443/, https://approved.example:8443"
    )
    assert allowed == [*app_module.DEFAULT_ALLOWED_ORIGINS, "https://approved.example:8443"]


@pytest.mark.parametrize("origin,allowed", [
    ("https://approved.example:8443", True),
    ("https://bad.example", False),
])
def test_configured_origin_preflight(origin, allowed):
    from fastapi import FastAPI
    from fastapi.middleware.cors import CORSMiddleware

    probe = FastAPI()
    probe.add_middleware(
        CORSMiddleware,
        allow_origins=app_module._parse_allowed_origins(
            "https://bad.example?query,https://approved.example:8443/"
        ),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["content-type", "authorization", "x-request-id", "x-user-id",
                       "x-tenant-id", "idempotency-key", "last-event-id"],
    )
    response = TestClient(probe).options("/api/check", headers={
        "Origin": origin, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type",
    })
    if allowed:
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == origin
        assert response.headers["access-control-allow-credentials"] == "true"
    else:
        assert response.status_code == 400
        assert "access-control-allow-origin" not in response.headers


@pytest.mark.parametrize("payload,field,kind", [
    ({"text": ["SYNTHETIC_PRIVATE_SENTINEL"]}, "text", "string_type"),
    ({"text": "SYNTHETIC_PRIVATE_SENTINEL" + "x" * app_module.MAX_AI_CHECK_CHARS}, "text", "value_error"),
    ({"text": ""}, "text", "value_error"),
    ({}, "text", "missing"),
    ({"text": "SYNTHETIC_PRIVATE_SENTINEL", "language": "SYNTHETIC_PRIVATE_SENTINEL"}, "language", "literal_error"),
])
@pytest.mark.parametrize("raw_logging", ["false", "true"])
def test_writing_validation_returns_safe_json_without_rejected_body(payload, field, kind, raw_logging, monkeypatch, caplog):
    monkeypatch.setenv("SHUDDHO_LOG_RAW_TEXT", raw_logging)
    response = client.post("/api/ai/check", json=payload)
    assert response.status_code == 422
    assert response.json()["error"] == "request_validation_error"
    detail = response.json()["detail"][0]
    assert detail["loc"][-1] == field
    assert detail["type"] == kind
    assert detail["msg"]
    assert "input" not in detail and "ctx" not in detail
    assert "SYNTHETIC_PRIVATE_SENTINEL" not in response.text
    assert "SYNTHETIC_PRIVATE_SENTINEL" not in caplog.text


def test_canonical_payload_validation_does_not_echo_rejected_input(monkeypatch, caplog):
    monkeypatch.setenv("SHUDDHO_LOG_RAW_TEXT", "false")
    response = client.post("/api/check", json={"text": "SYNTHETIC_PRIVATE_SENTINEL", "revision": -1})
    assert response.status_code == 422
    assert response.json()["error"] == "canonical_payload_validation_error"
    assert response.json()["detail"][0]["loc"] == ["revision"]
    assert "input" not in response.json()["detail"][0]
    assert "ctx" not in response.json()["detail"][0]
    assert "SYNTHETIC_PRIVATE_SENTINEL" not in caplog.text


@pytest.mark.parametrize("configured,canonical", [
    ("HTTPS://APPROVED.example:443/", "https://approved.example"),
    ("http://Approved.example:80", "http://approved.example"),
    ("https://APPROVED.example:08443", "https://approved.example:8443"),
    ("https://[2001:DB8::1]:443", "https://[2001:db8::1]"),
])
def test_browser_serialized_origin_preflight_is_exact(configured, canonical):
    from fastapi import FastAPI
    from fastapi.middleware.cors import CORSMiddleware

    probe = FastAPI()
    probe.add_middleware(CORSMiddleware, allow_origins=_parse_allowed_origins(configured),
                         allow_credentials=True, allow_methods=["POST"],
                         allow_headers=["authorization", "content-type"])
    probe_client = TestClient(probe)
    headers = {"Access-Control-Request-Method": "POST",
               "Access-Control-Request-Headers": "authorization,content-type"}
    response = probe_client.options("/api/check", headers={**headers, "Origin": canonical})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == canonical
    assert response.headers["access-control-allow-credentials"] == "true"
    for denied in ("https://approved.example.attacker.test", "https://unapproved.example", "https://approved.example:444"):
        response = probe_client.options("/api/check", headers={**headers, "Origin": denied})
        assert response.status_code == 400
        assert "access-control-allow-origin" not in response.headers


def test_equivalent_cors_origin_entries_deduplicate_without_wildcards():
    assert _parse_allowed_origins(
        "https://APPROVED.example:443/,https://approved.example,https://approved.example:0443,*"
    ) == [*app_module.DEFAULT_ALLOWED_ORIGINS, "https://approved.example"]


def test_evolution_writing_readback_from_local_bangla_check():
    from scripts.evolution_agent_adapters import writing

    text = "Maya আমি  আমি ভাত খাই।"
    response = client.post("/api/check", json={"text": text, "language": "bn",
        "options": {"includeLLM": False, "mode": "fast"}})
    assert response.status_code == 200
    payload = response.json()
    assert payload["suggestions"] and any(s["ruleId"] == "REP_001" for s in payload["suggestions"])
    # Suggestions are returned for user review. The submitted text is not auto-edited.
    case = dict(case_id="bn-local-review", source_revision="8153c4cef2530687829dcf3dc09d572ccb7c0e6e",
                text=text, expected_text=text, language="bn", names=["Maya"], expected_status="skipped")
    result = writing(**case, response=payload)
    assert result["passed"] and "Maya" not in json.dumps(result)
    assert not writing(**case, response={**payload, "language": "en"})["passed"]
