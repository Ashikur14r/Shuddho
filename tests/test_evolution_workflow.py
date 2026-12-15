"""Temporal development receipts only. No server or external provider needed."""
import asyncio
from uuid import uuid4

import pytest

pytest.importorskip("temporalio")
from services.coworker import evolution_workflow as ev
from tests.test_evolution_intake import sessions, service, admit, signal


def test_activity_restart_and_duplicate_delivery(sessions):
    repo = service(sessions)
    exp = admit(repo, value=signal())
    cid = str(uuid4())
    repo.register_candidate("alice", exp["id"], cid, "1" * 64, exp["baseline"])
    identity = {"experiment_id": exp["id"], "candidate_id": cid}
    calls = []

    def lookup(experiment_id, candidate_id, sequence):
        calls.append(sequence)
        return "alice", ("coding", "testing")[sequence], "a" * 64

    def advance(seq):
        return ev.DevelopmentActivities(repo, lookup).advance({**identity, "sequence": seq})

    assert advance(0) == advance(0) == "coding"
    assert advance(1) == "testing"
    assert len(repo.get("alice", exp["id"])["candidates"][0]["history"]) == 2
    repo.cancel("alice", exp["id"])
    with pytest.raises(ev.ApplicationError):
        advance(1)
    assert ev.DevelopmentActivities(repo, lambda *args: None).advance({**identity, "sequence": 1}) == "blocked"


def test_workflow_stops_at_review_and_limits_retries(monkeypatch):
    calls = []

    async def execute(name, value, **options):
        calls.append(value)
        assert options["retry_policy"].maximum_attempts == 2
        return ("coding", "testing", "evaluation_pending", "evaluation_passed", "review_pending")[value["sequence"]]

    monkeypatch.setattr(ev.workflow, "execute_activity", execute)
    identity = {"experiment_id": str(uuid4()), "candidate_id": str(uuid4())}
    assert asyncio.run(ev.DevelopmentWorkflow().run(identity)) == "review_pending"
    assert calls == [{**identity, "sequence": n} for n in range(5)]
    with pytest.raises(ev.ApplicationError):
        asyncio.run(ev.DevelopmentWorkflow().run({**identity, "prompt": "untrusted"}))


def test_resume_from_committed_repair_never_replays_previous_work(sessions):
    repo = service(sessions)
    exp = admit(repo, value=signal())
    cid = str(uuid4())
    repo.register_candidate("alice", exp["id"], cid, "1"*64, exp["baseline"])
    identity = {"experiment_id": exp["id"], "candidate_id": cid}
    steps = ["coding", "testing", "repairing", "testing", "evaluation_pending",
             "evaluation_passed", "review_pending"]
    reads = []

    def lookup(eid, candidate, sequence):
        reads.append(sequence)
        return "alice", steps[sequence], f"{sequence + 1:064x}"

    def restart(owner="alice"):
        return ev.DevelopmentActivities(service(sessions), lookup, authorized_owner=lambda *_: owner).resume(identity)

    assert restart(None) == "blocked"
    with pytest.raises(ev.ApplicationError):
        restart("bob")
    assert [restart() for _ in steps] == steps
    assert restart() == "review_pending"
    assert reads == list(range(len(steps)))
    assert restart(None) == "blocked"
    repo.cancel("alice", exp["id"])
    assert restart() == "cancelled"
    assert reads == list(range(len(steps)))


def test_resume_cannot_promote_or_disclose_untrusted_observations(sessions):
    repo = service(sessions)
    exp = admit(repo, value=signal())
    cid = str(uuid4())
    repo.register_candidate("alice", exp["id"], cid, "1"*64, exp["baseline"])
    identity = {"experiment_id": exp["id"], "candidate_id": cid}
    for receipt in [("alice", "approved", "b"*64), ("bob", "coding", "b"*64), ("alice", "private", "secret")]:
        activity = ev.DevelopmentActivities(repo, lambda *_: receipt, authorized_owner=lambda *_: "alice")
        with pytest.raises(ev.ApplicationError) as error:
            activity.resume(identity)
        assert error.value.non_retryable and "secret" not in str(error.value)
    assert repo.get("alice", exp["id"])["state"] == "candidate_generated"


def test_resume_tracks_the_existing_draft_until_feedback_and_exhaustion(sessions):
    from tests.test_evolution_draft_delivery import Host, feedback, ci_failure
    from services.coworker.errors import CoworkerError

    host = Host(sessions, exhausted=True)
    identity = {"experiment_id": host.eid, "candidate_id": host.cid}
    def resume():
        return ev.DevelopmentActivities(service(sessions), lambda *_: pytest.fail("must not recode"),
                                        authorized_owner=lambda *_: "alice").resume(identity)
    assert resume() == "review_pending"
    assert host.run().pull_request_number == 87
    assert resume() == resume() == "pr_opened"
    with pytest.raises(CoworkerError):
        feedback(host, ci_failure(host))
    assert resume() == resume() == "budget_exhausted"
    assert len(host.writes) == 1


def test_wakeup_carries_no_approval_and_timeout_preserves_pending_state(monkeypatch):
    identity = {"experiment_id": str(uuid4()), "candidate_id": str(uuid4())}
    flow = ev.DevelopmentResumeWorkflow()
    states = iter(["review_pending", "pr_opened", "awaiting_human_approval"])
    async def observe(name, value, **options):
        assert name == "shuddho_evolution_resume_v2" and value == identity
        assert options["retry_policy"].maximum_attempts == 2
        return next(states)
    count = 0
    async def wait(condition, *, timeout):
        nonlocal count
        assert not condition()
        count += 1
        if count == 3:
            raise asyncio.TimeoutError
        flow.refresh()
        flow.refresh()
        assert condition()
    monkeypatch.setattr(ev.workflow, "execute_activity", observe)
    monkeypatch.setattr(ev.workflow, "wait_condition", wait)
    assert asyncio.run(flow.run(identity)) == "awaiting_human_approval"
    assert count == 3


def test_duplicate_development_wakeup_reuses_workflow_id():
    from temporalio.common import WorkflowIDConflictPolicy
    identity = {"experiment_id": str(uuid4()), "candidate_id": str(uuid4())}
    calls = []
    class Client:
        async def start_workflow(self, entry, value, **options):
            assert entry == ev.DevelopmentResumeWorkflow.run
            assert value == identity and options["id_conflict_policy"] == WorkflowIDConflictPolicy.USE_EXISTING
            assert options["task_queue"] == "development"
            calls.append(options["id"])
    for _ in range(2):
        asyncio.run(ev.start_development(Client(), identity, task_queue="development"))
    assert len(set(calls)) == 1
    assert all(key in calls[0] for key in identity.values())


def test_no_receipt_after_revocation_or_supersession(sessions):
    repo = service(sessions)
    exp = admit(repo, value=signal())
    cid = str(uuid4())
    repo.register_candidate("alice", exp["id"], cid, "1"*64, exp["baseline"])
    identity = {"experiment_id": exp["id"], "candidate_id": cid}
    grants = iter(["alice", None])
    activities = ev.DevelopmentActivities(repo, lambda *_: ("alice", "coding", "a"*64),
                                          authorized_owner=lambda *_: next(grants))
    with pytest.raises(ev.ApplicationError):
        activities.resume(identity)
    assert repo.get("alice", exp["id"])["state"] == "candidate_generated"
    repo.reject_candidate("alice", exp["id"], cid, "b"*64)
    repo.register_candidate("alice", exp["id"], str(uuid4()), "2"*64, exp["baseline"])
    activities = ev.DevelopmentActivities(repo, lambda *_: pytest.fail("stale lookup"),
                                          authorized_owner=lambda *_: "alice")
    assert activities.resume(identity) == "superseded"


def test_resume_follows_selected_candidate_even_if_registered_first(sessions):
    repo = service(sessions)
    exp = admit(repo, value=signal())
    first, second = str(uuid4()), str(uuid4())
    for cid, symbol in ((first, "1"), (second, "2")):
        repo.register_candidate("alice", exp["id"], cid, symbol * 64, exp["baseline"])
    repo.checkpoint("alice", exp["id"], first, 0, "coding", "a" * 64)
    lookups = []
    def observe(eid, cid, seq):
        lookups.append((eid, cid, seq))
        return "alice", "testing", "b" * 64
    activity = ev.DevelopmentActivities(repo, observe, authorized_owner=lambda *_: "alice")
    assert activity.resume({"experiment_id": exp["id"], "candidate_id": first}) == "testing"
    assert activity.resume({"experiment_id": exp["id"], "candidate_id": second}) == "superseded"
    assert lookups == [(exp["id"], first, 1)]


def test_resume_rejects_changed_candidate_set_during_lookup(sessions):
    repo = service(sessions)
    exp = admit(repo, value=signal())
    cid = str(uuid4())
    repo.register_candidate("alice", exp["id"], cid, "1" * 64, exp["baseline"])
    def observe(*_):
        repo.register_candidate("alice", exp["id"], str(uuid4()), "2" * 64, exp["baseline"])
        return "alice", "coding", "c" * 64
    activity = ev.DevelopmentActivities(repo, observe, authorized_owner=lambda *_: "alice")
    assert activity.resume({"experiment_id": exp["id"], "candidate_id": cid}) == "superseded"
    assert all(item["state"] == "generated" for item in repo.get("alice", exp["id"])["candidates"])
