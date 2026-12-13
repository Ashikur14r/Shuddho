from services.coworker.evolution_diagnosis import diagnose


def test_worker_output_limits_are_distinct_from_provider_and_unknown_failures():
    for code in ("sandbox_output_limit", "sandbox_artifact_limit"):
        assert diagnose(code) == "sandbox_or_worker_failure"
    assert diagnose("provider_unavailable") == "provider_failure"
    assert diagnose("sandbox_unknown_limit") is None
