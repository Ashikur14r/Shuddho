"""Opt-in crash after the real SQL commit, before Temporal gets the activity reply."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import multiprocessing
import os
from uuid import uuid4

import pytest

pytest.importorskip("temporalio")
pytest.importorskip("sqlalchemy")
from temporalio.client import Client
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from services.coworker.database import session_factory
from services.coworker.evolution_intake import EvolutionIntake
from services.coworker.evolution_workflow import DevelopmentActivities, DevelopmentResumeWorkflow, DevelopmentWorkflow
from tests.test_evolution_intake import admit, service, sessions, signal


STEPS = ["coding", "testing", "evaluation_pending", "evaluation_passed", "review_pending"]


def _lookup(experiment_id, candidate_id, sequence):
    return "alice", STEPS[sequence], f"{sequence + 1:064x}"


def _recovery_worker(client, queue, repo, pool, v2):
    if v2:
        # A recorded test failure ends the experiment without simulating approval.
        def lookup(eid, cid, sequence):
            if sequence == 2:
                return "alice", "failed", "f" * 64
            return _lookup(eid, cid, sequence)
        activities = DevelopmentActivities(repo, lookup, authorized_owner=lambda *_: "alice")
        flow, observe = DevelopmentResumeWorkflow, activities.resume
    else:
        flow, observe = DevelopmentWorkflow, DevelopmentActivities(repo, _lookup).advance
    return Worker(client, task_queue=queue, workflows=[flow], activity_executor=pool, activities=[observe])


def _discard_acknowledgement(address, queue, url, v2, ready):
    class InterruptedIntake(EvolutionIntake):
        def checkpoint(self, *args, **kwargs):
            super().checkpoint(*args, **kwargs)
            os._exit(17)  # Deliberately lose the process and its database connection.

    async def run():
        client = await Client.connect(address)
        repo = InterruptedIntake(session_factory(url), enabled=True)
        with ThreadPoolExecutor(max_workers=2) as pool:
            async with _recovery_worker(client, queue, repo, pool, v2):
                ready.set()
                await asyncio.Future()

    asyncio.run(run())


@pytest.mark.coworker_integration
@pytest.mark.skipif(os.getenv("SHUDDHO_TEMPORAL_TESTS") != "true", reason="Local Temporal server required")
@pytest.mark.parametrize("v2", [False, True])
def test_checkpoint_survives_process_loss_and_history_replays(sessions, v2):
    flow = DevelopmentResumeWorkflow if v2 else DevelopmentWorkflow
    expected = ["coding", "testing", "failed"] if v2 else STEPS
    repo = service(sessions)
    exp = admit(repo, value=signal())
    cid = str(uuid4())
    repo.register_candidate("alice", exp["id"], cid, "a" * 64, exp["baseline"])
    identity = {"experiment_id": exp["id"], "candidate_id": cid}
    url = str(sessions.kw["bind"].url)
    assert url.startswith("sqlite:///")

    async def run():
        # Use a real clock for activity lease expiry after the worker disappears.
        async with await WorkflowEnvironment.start_local() as env:
            queue = "evolution-" + exp["id"]
            context = multiprocessing.get_context("spawn")
            ready = context.Event()
            child = context.Process(
                target=_discard_acknowledgement,
                args=(env.client.service_client.config.target_host, queue, url, v2, ready),
            )
            child.start()
            try:
                # Bound process imports/connection/worker startup separately
                # from the actual commit-and-crash deadline.
                assert await asyncio.to_thread(ready.wait, 90), "Development worker did not start"
                handle = await env.client.start_workflow(flow.run, identity, id=queue, task_queue=queue)
                await asyncio.to_thread(child.join, 30)
                assert child.exitcode == 17
                assert repo.get("alice", exp["id"])["state"] == "coding"
            finally:
                if child.is_alive():
                    child.kill()
                    child.join(5)
            with ThreadPoolExecutor(max_workers=2) as pool:
                async with _recovery_worker(env.client, queue, repo, pool, v2):
                    assert await asyncio.wait_for(handle.result(), 95) == expected[-1]
                    await Replayer(workflows=[flow]).replay_workflow(await handle.fetch_history())

    asyncio.run(run())
    item, = repo.get("alice", exp["id"])["candidates"]
    assert [event["state"] for event in item["history"]] == expected


@pytest.mark.coworker_integration
@pytest.mark.skipif(os.getenv("SHUDDHO_TEMPORAL_TESTS") != "true", reason="Local Temporal server required")
def test_resume_waits_for_host_review_and_reconnects_to_one_draft(sessions):
    from services.coworker.evolution_workflow import DevelopmentResumeWorkflow, start_development
    from tests.test_evolution_draft_delivery import Host, feedback, ci_failure

    host = Host(sessions)
    identity = {"experiment_id": host.eid, "candidate_id": host.cid}
    queue = "resume-" + host.eid
    observed = []

    def current_owner(*ids):
        assert ids == (host.eid, host.cid)
        observed.append(service(sessions).get("alice", host.eid)["state"])
        return "alice"

    async def seen(state):
        async def wait():
            while state not in observed:
                await asyncio.sleep(.05)
        await asyncio.wait_for(wait(), 30)

    async def run():
        async with await WorkflowEnvironment.start_local() as env:
            with ThreadPoolExecutor(max_workers=2) as pool:
                def worker():
                    activities = DevelopmentActivities(service(sessions), _lookup, authorized_owner=current_owner)
                    return Worker(env.client, task_queue=queue, workflows=[DevelopmentResumeWorkflow],
                                  activity_executor=pool, activities=[activities.resume])
                async with worker():
                    handle = await start_development(env.client, identity, task_queue=queue)
                    duplicate = await start_development(env.client, identity, task_queue=queue)
                    assert duplicate.result_run_id == handle.result_run_id
                    await seen("review_pending")
                assert host.run().pull_request_number == 87
                await handle.signal(DevelopmentResumeWorkflow.refresh)
                await handle.signal(DevelopmentResumeWorkflow.refresh)
                async with worker():
                    await seen("pr_opened")
                    assert host.run().pull_request_number == 87
                    green = ci_failure(host, status="technical_passed", failed_jobs=(), workflow_conclusion="success")
                    assert feedback(host, green) == "awaiting_human_approval"
                    await handle.signal(DevelopmentResumeWorkflow.refresh)
                    await seen("awaiting_human_approval")
                    host.intake.cancel("alice", host.eid)
                    await handle.signal(DevelopmentResumeWorkflow.refresh)
                    assert await asyncio.wait_for(handle.result(), 30) == "cancelled"
                await Replayer(workflows=[DevelopmentResumeWorkflow]).replay_workflow(await handle.fetch_history())

    asyncio.run(run())
    assert len(host.writes) == 1
    assert host.intake.get("alice", host.eid)["state"] == "cancelled"
