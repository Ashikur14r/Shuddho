"""EV-01/02: approved, durable, owner-bound development evidence."""
from concurrent.futures import ThreadPoolExecutor
import os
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


def signal():
    return {"case_id": "normalized_span", "source_revision": "a" * 40,
            "source_blob_sha": "b" * 40, "source": "development_test",
            "observation_sha256": "c" * 64}


def test_development_signal_is_closed_and_bound_to_the_observation(sessions):
    from services.coworker.evolution_intake import approval_digest
    repo = service(sessions)
    exp = admit(repo, value=signal())
    assert exp["diagnosis"]["category"] == "tool_implementation_defect"
    assert exp["target"] == "writing"
    assert exp["source_path"].endswith("normalizer.py")
    assert exp["state"] == "baseline_captured"
    for change in ({"prompt": "private"}, {"source": "raw_log"}, {"case_id": "unknown"},
                   {"source_revision": "main"}, {"source_blob_sha": False}, {"observation_sha256": "x"}):
        with pytest.raises(CoworkerError):
            admit(repo, value={**signal(), **change})
    with pytest.raises(CoworkerError):
        repo.intake("alice", {**signal(), "observation_sha256": "d" * 64},
                    approved_digest=approval_digest("alice", signal()))


def test_candidate_round_trip_repair_conflict_and_feedback_bound(sessions):
    repo = service(sessions)
    exp = admit(repo, value=signal())
    cid = str(uuid4())
    repo.register_candidate("alice", exp["id"], cid, "d" * 64, exp["baseline"])

    def step(n, state, digest="1" * 64):
        return service(sessions).checkpoint("alice", exp["id"], cid, n, state, digest)

    with pytest.raises(CoworkerError):
        step(0, "pr_ready")
    first = step(0, "coding")
    assert first == step(0, "coding")
    with pytest.raises(CoworkerError):
        step(0, "coding", "2" * 64)
    with pytest.raises(CoworkerError):
        repo.checkpoint("bob", exp["id"], cid, 1, "testing", "1" * 64)
    for n, state in enumerate(("testing", "evaluation_pending", "evaluation_passed", "review_pending",
                               "pr_ready", "pr_opened", "ci_failed", "correction_pending"), 1):
        step(n, state)
    with pytest.raises(CoworkerError):
        step(9, "pr_ready")
    assert step(9, "rejected")["state"] == "rejected"
    with pytest.raises(CoworkerError):
        step(10, "coding")
    with pytest.raises(CoworkerError):
        repo.cancel("alice", exp["id"])


def test_repair_consumes_second_distinct_patch_and_cannot_restart(sessions):
    repo = service(sessions)
    exp = admit(repo, value=signal())
    eid = exp["id"]
    one, two = str(uuid4()), str(uuid4())
    repo.register_candidate("alice", eid, one, "a" * 64, exp["baseline"])
    for n, state in enumerate(("coding", "testing", "repairing")):
        repo.checkpoint("alice", eid, one, n, state, "b" * 64)
    with pytest.raises(CoworkerError):
        repo.checkpoint("alice", eid, one, 3, "coding", "b" * 64)
    repo.register_candidate("alice", eid, two, "c" * 64, exp["baseline"])
    for n, state in enumerate(("coding", "testing")):
        repo.checkpoint("alice", eid, two, n, state, "b" * 64)
    with pytest.raises(CoworkerError):
        repo.checkpoint("alice", eid, two, 2, "repairing", "b" * 64)
    repo.cancel("alice", eid)
    with pytest.raises(CoworkerError):
        repo.checkpoint("alice", eid, two, 2, "evaluation_pending", "b" * 64)


def test_two_workers_cannot_advance_different_candidates(sessions):
    repo = service(sessions)
    exp = admit(repo)
    ids = [str(uuid4()) for _ in range(2)]
    for cid, symbol in zip(ids, "ab"):
        repo.register_candidate("alice", exp["id"], cid, symbol * 64, exp["baseline"])

    def claim(cid):
        try:
            return repo.checkpoint("alice", exp["id"], cid, 0, "coding", "f" * 64)["state"]
        except CoworkerError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(claim, ids)) == ["coding", "conflict"]


def test_exhausted_candidate_rejections_finish_experiment(sessions):
    repo = service(sessions)
    exp = admit(repo)
    for symbol in "ab":
        cid = str(uuid4())
        repo.register_candidate("alice", exp["id"], cid, symbol * 64, exp["baseline"])
        result = repo.reject_candidate("alice", exp["id"], cid, "c" * 64)
    assert result["state"] == "rejected"
    assert repo.reject_candidate("alice", exp["id"], cid, "c" * 64) == result


def test_old_candidate_cannot_finalize_replacement_at_same_state(sessions):
    repo = service(sessions)
    exp = admit(repo)
    one, two = str(uuid4()), str(uuid4())
    for cid, symbol in zip((one, two), "ab"):
        repo.register_candidate("alice", exp["id"], cid, symbol * 64, exp["baseline"])
        for n, step in enumerate(("coding", "testing", "evaluation_pending", "evaluation_rejected")):
            repo.checkpoint("alice", exp["id"], cid, n, step, "f" * 64)
    with pytest.raises(CoworkerError):
        repo.checkpoint("alice", exp["id"], one, 4, "failed", "e" * 64)
    assert repo.get("alice", exp["id"])["state"] == "rejected"


def test_stored_candidate_corruption_fails_closed(sessions):
    from services.coworker.evolution_intake import EvolutionExperiment
    repo = service(sessions)
    exp = admit(repo)
    repo.register_candidate("alice", exp["id"], str(uuid4()), "a" * 64, exp["baseline"])
    with sessions.begin() as db:
        row = db.get(EvolutionExperiment, exp["id"])
        row.candidates = [{**row.candidates[0], "patch_sha256": "f" * 64}]
    with pytest.raises(CoworkerError):
        repo.get("alice", exp["id"])


def test_diagnosis_change_cannot_rewrite_or_lock_old_evidence(sessions, monkeypatch):
    from services.coworker import evolution_intake
    repo = service(sessions)
    exp = admit(repo, value=signal())
    monkeypatch.setattr(evolution_intake, "diagnose", lambda _: "revised")
    assert repo.get("alice", exp["id"]) == exp
    assert repo.cancel("alice", exp["id"])["state"] == "cancelled"


@pytest.mark.parametrize(("case", "module", "test"), [
    ("duplicate_occurrence", "automation_repository.py", "tests/test_automations.py::test_occurrence_dedupes_to_one_bounded_run_and_one_notification"),
    ("wrong_tool", "agent_router.py", "tests/test_core_agent_eval_suite.py"),
    ("worker_limits_unclassified", "evolution_diagnosis.py", "tests/test_evolution_worker_output_limits.py"),
])
def test_development_routes_target_exercised_code(sessions, case, module, test):
    exp = admit(service(sessions), value={**signal(), "case_id": case})
    assert exp["source_path"] == "services/coworker/" + module
    assert exp["acceptance_test"] == test


def test_same_patch_retest_is_replayable_but_cannot_loop_after_restart(sessions):
    repo = service(sessions)
    exp = admit(repo, value=signal())
    eid, cid = exp["id"], str(uuid4())
    repo.register_candidate("alice", eid, cid, "a" * 64, exp["baseline"])
    for index, state in enumerate(("coding", "testing", "repairing", "testing")):
        repo.checkpoint("alice", eid, cid, index, state, f"{index + 1:064x}")

    restarted = service(sessions)
    retried = restarted.checkpoint("alice", eid, cid, 3, "testing", f"{4:064x}")
    assert len(retried["candidates"][0]["history"]) == 4
    with pytest.raises(CoworkerError) as error:
        restarted.checkpoint("alice", eid, cid, 4, "repairing", "b" * 64)
    assert error.value.code == "evolution_candidate_limit"
    assert restarted.get("alice", eid) == retried
    evaluated = restarted.checkpoint("alice", eid, cid, 4, "evaluation_pending", "c" * 64)
    assert evaluated["state"] == "evaluation_pending"
    assert evaluated["candidates"][0]["patch_sha256"] == "a" * 64


def test_reobserving_the_same_pinned_failure_does_not_reset_candidate_budget(sessions):
    repo = service(sessions)
    first = admit(repo, value=signal())
    for digest in ("a" * 64, "b" * 64):
        repo.register_candidate("alice", first["id"], str(uuid4()), digest, first["baseline"])
    latest = repo.get("alice", first["id"])
    changed_receipt = {**signal(), "observation_sha256": "d" * 64}
    with pytest.raises(CoworkerError) as error:
        admit(service(sessions), value=changed_receipt)
    assert error.value.code == "evolution_failure_already_admitted"
    assert admit(service(sessions), value=signal()) == latest
    assert admit(repo, owner="bob", value=changed_receipt)["id"] != first["id"]
    assert admit(repo, value={**changed_receipt, "source_revision": "e" * 40})["id"] != first["id"]


def _concurrent_distinct_receipts(sessions):
    def submit(index):
        value = {**signal(), "observation_sha256": f"{index + 1:064x}"}
        try:
            return admit(service(sessions), value=value)["id"]
        except CoworkerError as error:
            assert error.code == "evolution_failure_already_admitted"
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(submit, range(6)))


def test_concurrent_distinct_receipts_for_same_failure_admit_once(sessions):
    results = _concurrent_distinct_receipts(sessions)
    assert sum(result is not None for result in results) == 1


@pytest.mark.coworker_integration
@pytest.mark.skipif(not os.getenv("SHUDDHO_TEST_POSTGRES_URL"),
                    reason="Dedicated PostgreSQL test database required")
def test_postgres_concurrent_distinct_receipts_for_same_failure_admit_once():
    """Exercise the actual owner row lock in a disposable development schema."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.schema import CreateSchema, DropSchema
    from services.coworker.evolution_schema import EvolutionExperiment

    schema = f"evolution_test_{uuid4().hex}"
    engine = create_engine(os.environ["SHUDDHO_TEST_POSTGRES_URL"],
                           execution_options={"schema_translate_map": {None: schema}})
    try:
        with engine.begin() as conn:
            conn.execute(CreateSchema(schema))
        Account.__table__.create(engine)
        EvolutionExperiment.__table__.create(engine)
        factory = sessionmaker(engine, expire_on_commit=False)
        with factory.begin() as db:
            db.add(Account(id="alice", issuer="test", subject="alice"))
        assert sum(result is not None for result in _concurrent_distinct_receipts(factory)) == 1
        with factory() as db:
            assert db.scalar(select(func.count()).select_from(EvolutionExperiment)) == 1
    finally:
        with engine.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True, if_exists=True))
        engine.dispose()
