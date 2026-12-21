from services.coworker.evolution_diagnosis import diagnose


def test_worker_integrity_errors_are_not_product_failures():
    for code in ("sandbox_source_integrity_failed", "sandbox_repository_result_invalid"):
        assert diagnose(code) == "sandbox_or_worker_failure"
    assert diagnose("sandbox_timeout") == "sandbox_or_worker_failure"
    assert diagnose("provider_unavailable") == "provider_failure"
    assert diagnose("sandbox_unreviewed_integrity_error") is None
