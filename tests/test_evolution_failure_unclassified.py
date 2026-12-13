from services.coworker.evolution_diagnosis import diagnose


def test_worker_limits_are_distinct_from_provider_and_unknown_failures():
    for code in ("sandbox_timeout", "sandbox_resource_limit", "sandbox_runner_unavailable"):
        assert diagnose(code) == "sandbox_or_worker_failure"
    assert diagnose("provider_unavailable") == "provider_failure"
    assert diagnose("unknown") is None
