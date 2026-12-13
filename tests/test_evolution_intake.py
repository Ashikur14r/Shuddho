"""EV-01/02: approved, durable, owner-bound development evidence."""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

pytest.importorskip("sqlalchemy")
from sqlalchemy import func, select
from services.coworker.database import session_factory
from services.coworker.errors import CoworkerError
from services.coworker.models import Account


@pytest.fixture
def sessions(tmp_path):
    from services.coworker.evolution_intake import EvolutionExperiment
    factory = session_factory(f"sqlite:///{tmp_path / 'evolution.sqlite3'}")
    Account.__table__.create(factory.kw["bind"])
    EvolutionExperiment.__table__.create(factory.kw["bind"])
    with factory.begin() as db:
        db.add_all([Account(id=name, issuer="test", subject=name) for name in ("alice", "bob")])
    yield factory
    factory.kw["bind"].dispose()


def service(sessions):
    from services.coworker.evolution_intake import EvolutionIntake
    return EvolutionIntake(sessions, enabled=True)


def test_evolution_intake_contract_exists():
    from services.coworker import evolution_intake
    assert hasattr(evolution_intake, "EvolutionIntake")


def event():
    from services.coworker.evolution_intake import HISTORICAL_LANGUAGE_FAILURE
    return dict(HISTORICAL_LANGUAGE_FAILURE)


def admit(repo, owner="alice", value=None):
    from services.coworker.evolution_intake import approval_digest
    value = event() if value is None else value
    return repo.intake(owner, value, approved_digest=approval_digest(owner, value))


def test_approved_failure_reloads_and_duplicate_events_share_one_experiment(sessions):
    first = admit(service(sessions))
    restarted = service(sessions)
    assert restarted.get("alice", first["id"]) == first
    assert admit(restarted) == first
    assert first["diagnosis"]["category"] == "orchestration_defect"
    assert first["baseline"]["source_revision"] == event()["source_revision"]
    assert first["acceptance_test"].endswith("::test_reviewed_brief_binds_each_deliverable_language_without_collapsing_context")
    with pytest.raises(CoworkerError) as denied:
        restarted.get("bob", first["id"])
    assert denied.value.status_code == 404
    assert admit(restarted, "bob")["id"] != first["id"]


def test_invalid_or_unapproved_evidence_is_never_persisted(sessions):
    from services.coworker.evolution_intake import EvolutionIntake, approval_digest
    from services.coworker.evolution_intake import EvolutionExperiment
    repo = service(sessions)
    with pytest.raises(CoworkerError):
        repo.intake("alice", event(), approved_digest=approval_digest("bob", event()))
    with pytest.raises(CoworkerError):
        EvolutionIntake(sessions).intake("alice", event(), approved_digest=approval_digest("alice", event()))
    for invalid in ({**event(), "raw_conversation": "private@example.test"},
                    {**event(), "source_revision": "main"}, {**event(), "job_id": 1}):
        with pytest.raises(CoworkerError):
            admit(repo, value=invalid)
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(EvolutionExperiment)) == 0


def test_concurrent_duplicate_intake_is_atomic(sessions):
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(lambda _: admit(service(sessions))["id"], range(8)))
    assert len(set(ids)) == 1


def test_candidate_limit_stale_baseline_rejection_and_cancel(sessions):
    repo = service(sessions)
    exp = admit(repo)
    eid = exp["id"]
    baseline = exp["baseline"]
    one, two, three = [str(uuid4()) for _ in range(3)]
    with pytest.raises(CoworkerError):
        repo.register_candidate("alice", eid, one, "a" * 64, {**baseline, "source_revision": "0" * 40})
    first = repo.register_candidate("alice", eid, one, "a" * 64, baseline)
    assert repo.register_candidate("alice", eid, one, "a" * 64, baseline) == first
    with pytest.raises(CoworkerError):
        repo.register_candidate("alice", eid, one, "b" * 64, baseline)
    second = repo.register_candidate("alice", eid, two, "b" * 64, baseline)
    assert len(second["candidates"]) == 2
    rejected = repo.reject_candidate("alice", eid, one, "c" * 64)
    assert repo.reject_candidate("alice", eid, one, "c" * 64) == rejected
    with pytest.raises(CoworkerError):
        repo.reject_candidate("alice", eid, one, "d" * 64)
    with pytest.raises(CoworkerError):
        repo.register_candidate("alice", eid, three, "d" * 64, baseline)
    with pytest.raises(CoworkerError):
        repo.cancel("bob", eid)
    cancelled = repo.cancel("alice", eid)
    assert cancelled["state"] == "cancelled"
    assert repo.cancel("alice", eid) == cancelled
    assert admit(service(sessions)) == cancelled
    with pytest.raises(CoworkerError):
        repo.register_candidate("alice", eid, two, "b" * 64, baseline)
