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
