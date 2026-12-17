"""Development-only repair selection. Candidate execution belongs to the Fly worker."""
from hashlib import sha256
from pathlib import Path

import pytest

from scripts import evolution_fly_trial, evolution_repair
from services.coworker.evolution_intake import approval_digest
from tests.test_evolution_intake import sessions, service

CASE = "worker_integrity_unclassified"
CODES = ("sandbox_source_integrity_failed", "sandbox_repository_result_invalid")
BASE = "8153c4cef2530687829dcf3dc09d572ccb7c0e6e"


def test_development_case_requires_exact_approval_and_one_pinned_target(sessions):
    from services.coworker.errors import CoworkerError
    evidence = {"source": "development_test", "case_id": CASE, "source_revision": BASE,
                "source_blob_sha": "99c6dc434cfe17a4deceefaca4de2d14fd4e1a9f", "observation_sha256": "e" * 64}
    repo = service(sessions)
    digest = approval_digest("alice", evidence)
    with pytest.raises(CoworkerError):
        repo.intake("bob", evidence, approved_digest=digest)
    experiment = repo.intake("alice", evidence, approved_digest=digest)
    assert experiment["source_path"] == "services/coworker/evolution_diagnosis.py"
    assert experiment["candidate_limit"] == 2
    assert experiment["target"] == "evolution"
    assert experiment["diagnosis"]["category"] == "planner_defect"
    assert experiment["acceptance_test"] == evolution_repair.TARGETS[CASE].test_path


def test_integrity_trial_is_inert_and_source_drift_stops_before_execution():
    suite = evolution_fly_trial.SUITES[CASE]
    assert [row["id"] for row in suite.cases] == [*CODES, "sandbox_timeout", "provider", "unknown"]
    pin = evolution_repair.TARGETS[CASE]
    data = (Path(__file__).resolve().parents[1] / pin.path).read_bytes()
    def disallow(*args, **kwargs):
        pytest.fail("Unexpected execution")
    assert evolution_fly_trial.run_trial(CASE, data + b" ", disallow, active=lambda: True)["outcome"] == "source_drift"
    if sha256(data).hexdigest() != pin.sha256:
        with pytest.raises(ValueError):
            evolution_repair.propose(CASE, data, CODES, previous=None)
        return
    first = evolution_repair.propose(CASE, data, CODES, previous=None)
    second = evolution_repair.propose(CASE, data, CODES[1:], previous=first)
    assert CODES[0].encode() in first.source and CODES[1].encode() not in first.source
    assert all(code.encode() in second.source for code in CODES)
    assert first.test == second.test and first.patch_sha256 != second.patch_sha256
    assert second.test.count(b"def test_") == 1
    with pytest.raises(ValueError):
        evolution_repair.propose(CASE, data, CODES[1:], previous=second)
    with pytest.raises(ValueError):
        evolution_repair.propose(CASE, data, ("unknown",), previous=None)
