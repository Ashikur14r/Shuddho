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
from services.coworker.evolution_workflow import DevelopmentActivities, DevelopmentWorkflow
from tests.test_evolution_intake import admit, service, sessions, signal


STEPS = ["coding", "testing", "evaluation_pending", "evaluation_passed", "review_pending"]


def _lookup(experiment_id, candidate_id, sequence):
    return "alice", STEPS[sequence], f"{sequence + 1:064x}"


def _discard_acknowledgement(address, queue, url):
    class InterruptedIntake(EvolutionIntake):
        def checkpoint(self, *args):
            super().checkpoint(*args)
            os._exit(17)  # Deliberately lose the process and its database connection.

    async def run():
        client = await Client.connect(address)
        repo = InterruptedIntake(session_factory(url), enabled=True)
        with ThreadPoolExecutor(max_workers=2) as pool:
            await Worker(client, task_queue=queue, workflows=[DevelopmentWorkflow], activity_executor=pool,
                         activities=[DevelopmentActivities(repo, _lookup).advance]).run()

    asyncio.run(run())


@pytest.mark.coworker_integration
@pytest.mark.skipif(os.getenv("SHUDDHO_TEMPORAL_TESTS") != "true", reason="Local Temporal server required")
def test_checkpoint_survives_process_loss_and_history_replays(sessions):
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
            child = multiprocessing.get_context("spawn").Process(
                target=_discard_acknowledgement,
                args=(env.client.service_client.config.target_host, queue, url),
            )
            child.start()
            try:
                handle = await env.client.start_workflow(DevelopmentWorkflow.run, identity, id=queue, task_queue=queue)
                await asyncio.to_thread(child.join, 30)
                assert child.exitcode == 17
                assert repo.get("alice", exp["id"])["state"] == "coding"
            finally:
                if child.is_alive():
                    child.kill()
                    child.join(5)
            with ThreadPoolExecutor(max_workers=2) as pool:
                async with Worker(env.client, task_queue=queue, workflows=[DevelopmentWorkflow],
                                  activity_executor=pool, activities=[DevelopmentActivities(repo, _lookup).advance]):
                    assert await asyncio.wait_for(handle.result(), 95) == "review_pending"
                    await Replayer(workflows=[DevelopmentWorkflow]).replay_workflow(await handle.fetch_history())

    asyncio.run(run())
    item, = repo.get("alice", exp["id"])["candidates"]
    assert [event["state"] for event in item["history"]] == STEPS
