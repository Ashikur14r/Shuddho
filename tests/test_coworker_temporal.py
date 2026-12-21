"""Real engine tests, enabled in the dedicated coworker CI job."""
import asyncio
import os
from dataclasses import replace
from datetime import timedelta

import pytest
from coworker_worker_helpers import dispatch_tick

pytest.importorskip("temporalio")
pytest.importorskip("sqlalchemy")
pytestmark = [pytest.mark.coworker_integration, pytest.mark.skipif(os.getenv("SHUDDHO_TEMPORAL_TESTS") != "true", reason="Set SHUDDHO_TEMPORAL_TESTS=true to run the Temporal test server")]

from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from transaction_process_harness import counted_google

from test_coworker import container, account, new_task, FakeModel, enable_reviewed_pilot
from test_automations import automation_client, automation_container
from coworker_samples import WorkModel
from research_samples import SimulatedResearch
from services.coworker.drafting import DraftFailure
from services.coworker.errors import CoworkerError
from services.coworker.runner import DocumentRunner
from services.coworker.agent_runtime import AgentRuntime
from services.coworker.agent_schemas import AgentPlanStep, AgentRunCreate, AgentV3Decision
from services.coworker.worker import ActionActivities, Activities, AgentActivities, Dispatcher
from services.coworker.workflow import AgentWorkflow, AgentWorkflowV2, AgentWorkflowV3, ApprovedActionWorkflow, ReportEmailWorkflow, ResearchWorkflow, WorkServicesWorkflow


def make_worker(env, runner, agent_runtime=None):
    activities = Activities(runner)
    actions = ActionActivities(runner.container.actions)
    agent = AgentActivities(agent_runtime or AgentRuntime(runner.container, runner))
    return Worker(env.client, task_queue=runner.container.settings.task_queue,
                  workflows=[ReportEmailWorkflow, WorkServicesWorkflow, ResearchWorkflow, ApprovedActionWorkflow, AgentWorkflow, AgentWorkflowV2, AgentWorkflowV3],
                  activities=[activities.phase, activities.work_phase, activities.research_phase, activities.failed, actions.execute, actions.interrupted,
                              agent.plan, agent.replan, agent.decide_v3, agent.readiness, agent.step, agent.complete, agent.failed],
                  max_cached_workflows=0,
                  graceful_shutdown_timeout=timedelta(seconds=2))


@pytest.mark.parametrize("capability", ["email", "calendar"])
def test_action_worker_restart_after_provider_acceptance_never_resends(container, capability):
    from action_samples import enable_actions, approved
    from services.coworker.google_actions import SEND_URL, EVENTS_URL
    async def scenario():
        provider = enable_actions(container)
        repo = container.actions.repo
        owner = account(container)
        value = approved(repo, owner, capability)
        accepted = asyncio.Event()
        execute = container.actions.provider.execute
        async def interrupted(action, token):
            await execute(action, token)
            accepted.set()
            # Lose both the response and the activity acknowledgement.
            await asyncio.Event().wait()
        container.actions.provider.execute = interrupted
        async with await WorkflowEnvironment.start_time_skipping() as env:
            first = make_worker(env, DocumentRunner(container, FakeModel()))
            first_run = asyncio.create_task(first.run())
            await dispatch_tick(container, env.client)
            await asyncio.wait_for(accepted.wait(), 30)
            await first.shutdown()
            await first_run
            assert repo.get(owner, value["id"])["state"] == "executing"
            container.actions.provider.execute = execute
            async with make_worker(env, DocumentRunner(container, FakeModel())):
                handle = env.client.get_workflow_handle("shuddho-action-" + value["id"])
                async with env.time_skipping_unlocked():
                    await asyncio.wait_for(handle.result(), 30)
            result = repo.get(owner, value["id"])
            assert result["state"] == ("succeeded" if capability == "calendar" else "outcome_unknown")
            assert len([r for r in provider.requests if r.method == "POST" and str(r.url).split("?")[0] in {SEND_URL, EVENTS_URL}]) == 1
            history = (await handle.fetch_history()).to_json()
            for private in ["simulated-refresh-token", "simulated-access-token", "recipient@example.org", "guest@example.org", "alice@example.test", "Review twelve items"]:
                assert private not in history
    asyncio.run(scenario())


async def run_handle(env, task_id):
    workflow_id = "shuddho-task-" + task_id
    execution = await env.client.get_workflow_handle(workflow_id).describe()
    return env.client.get_workflow_handle(workflow_id, run_id=execution.run_id)


@pytest.mark.parametrize("skill_id", ["report_email", "social", "presentation", "spreadsheet", "research"])
def test_worker_restart_after_saved_draft_does_not_repeat_model(container, skill_id):
    async def scenario():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            container.settings = replace(container.settings, work_services_enabled=True, artifact_services_enabled=True, research_services_enabled=True)
            container.repository.settings = container.settings
            task = new_task(container, skill_id=skill_id, **({"research": {"query": "public project update"}} if skill_id == "research" else {}))
            model = FakeModel() if skill_id == "report_email" else WorkModel()
            search = SimulatedResearch(container.settings)
            checkpoint = asyncio.Event()
            class LostAcknowledgement(DocumentRunner):
                async def draft(self, value):
                    await super().draft(value)
                    checkpoint.set()
                    raise RuntimeError("simulated worker loss after checkpoint")
            first = make_worker(env, LostAcknowledgement(container, model, research=search))
            first_run = asyncio.create_task(first.run())
            await dispatch_tick(container, env.client)
            await asyncio.wait_for(checkpoint.wait(), 30)
            await first.shutdown()
            await first_run
            assert container.repository.step(task["id"], "draft") is not None
            async with make_worker(env, DocumentRunner(container, model, research=search)):
                handle = await run_handle(env, task["id"])
                # A reattached handle doesn't get the test environment's
                # start_workflow interceptor. Unlock its virtual retry clock.
                async with env.time_skipping_unlocked():
                    await asyncio.wait_for(handle.result(), 30)
            value = container.repository.get_task(account(container), task["id"])
            assert value["state"] == "completed" and len(value["artifacts"]) == 4
            assert model.calls == 1
            assert search.calls == (1 if skill_id == "research" else 0)
            history = await handle.fetch_history()
            raw = history.to_json()
            assert "Team completed 12 reviews" not in raw
            assert "report.docx" not in raw
            assert "social-posts.docx" not in raw
            assert "example.org/project-update" not in raw and "public project update" not in raw
    asyncio.run(scenario())


def test_cancellation_stops_inflight_step_and_preserves_unknown_usage(container):
    async def scenario():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            owner = account(container)
            task = new_task(container, owner)
            entered = asyncio.Event()
            stopped = asyncio.Event()
            class SlowModel(FakeModel):
                async def generate(self, *_args):
                    entered.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        stopped.set()
            async with make_worker(env, DocumentRunner(container, SlowModel())):
                await dispatch_tick(container, env.client)
                await asyncio.wait_for(entered.wait(), 30)
                container.repository.cancel(owner, task["id"])
                await asyncio.wait_for((await run_handle(env, task["id"])).result(), 30)
            value = container.repository.get_task(owner, task["id"])
            assert stopped.is_set() and value["state"] == "cancelled"
            assert value["usage"]["accounted_tokens"] > 0 and value["artifacts"] == []
    asyncio.run(scenario())


def test_provider_outage_retries_twice_then_has_terminal_error(container):
    async def scenario():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            owner = account(container)
            task = new_task(container, owner)
            class Unavailable(FakeModel):
                async def generate(self, *_args):
                    self.calls += 1
                    raise DraftFailure("model_busy", "The AI service is busy. Please retry.", retryable=True)
            model = Unavailable()
            async with make_worker(env, DocumentRunner(container, model)):
                await dispatch_tick(container, env.client)
                await asyncio.wait_for((await run_handle(env, task["id"])).result(), 30)
            value = container.repository.get_task(owner, task["id"])
            assert model.calls == 2 and value["state"] == "failed"
            assert value["error_code"] == "model_busy"
            assert value["usage"]["model_attempts"] == 2
    asyncio.run(scenario())


def test_wrong_workflow_entry_cannot_run_or_charge_a_service_task(container):
    async def scenario():
        container.settings = replace(container.settings, work_services_enabled=True)
        container.repository.settings = container.settings
        task = new_task(container, skill_id="email")
        model = WorkModel()
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with make_worker(env, DocumentRunner(container, model)):
                await env.client.execute_workflow(ReportEmailWorkflow.run, task["id"], id="wrong-route-" + task["id"],
                                                  task_queue=container.settings.task_queue)
        saved = container.repository.get_task(account(container), task["id"])
        assert saved["state"] == "failed" and saved["error_code"] == "workflow_version"
        assert model.calls == 0 and saved["usage"]["model_attempts"] == 0
    asyncio.run(scenario())


def test_saved_web_evidence_survives_worker_loss_without_researching(container):
    async def scenario():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            container.settings = replace(container.settings, research_services_enabled=True)
            container.repository.settings = container.settings
            task = new_task(container, skill_id="research", research={"query": "public project update"})
            search, model, checkpoint = SimulatedResearch(container.settings), WorkModel(), asyncio.Event()
            class LostSearchAcknowledgement(DocumentRunner):
                async def research(self, task):
                    await super().research(task)
                    checkpoint.set()
                    raise RuntimeError("simulated loss after search checkpoint")
            first = make_worker(env, LostSearchAcknowledgement(container, model, research=search))
            first_run = asyncio.create_task(first.run())
            await dispatch_tick(container, env.client)
            await asyncio.wait_for(checkpoint.wait(), 30)
            await first.shutdown()
            await first_run
            async with make_worker(env, DocumentRunner(container, model, research=search)):
                handle = await run_handle(env, task["id"])
                async with env.time_skipping_unlocked():
                    await asyncio.wait_for(handle.result(), 30)
            assert container.repository.get_task(account(container), task["id"])["state"] == "completed"
            assert search.calls == model.calls == 1
    asyncio.run(scenario())


def test_cancelled_search_stops_before_model_and_retains_unknown_credit(container):
    async def scenario():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            container.settings = replace(container.settings, research_services_enabled=True)
            container.repository.settings = container.settings
            task = new_task(container, skill_id="research", research={"query": "public project update"})
            entered, stopped = asyncio.Event(), asyncio.Event()
            class SlowSearch:
                async def retrieve(self, _options):
                    entered.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        stopped.set()
            model = WorkModel()
            async with make_worker(env, DocumentRunner(container, model, research=SlowSearch())):
                await dispatch_tick(container, env.client)
                await asyncio.wait_for(entered.wait(), 30)
                container.repository.cancel(account(container), task["id"])
                await asyncio.wait_for((await run_handle(env, task["id"])).result(), 30)
            value = container.repository.get_task(account(container), task["id"])
            assert value["state"] == "cancelled" and stopped.is_set() and model.calls == 0
            assert value["usage"]["search"]["state"] == "unknown" and value["usage"]["search"]["accounted_credits"] == 1
    asyncio.run(scenario())



def test_agent_workflow_executes_bounded_email_draft_once(container):
    async def scenario():
        enabled = replace(container.settings, agent_runtime_enabled=True, work_services_enabled=True)
        container.settings = enabled
        container.repository.settings = enabled
        container.agent.settings = enabled
        owner = account(container)
        run, _ = container.agent.create(owner, AgentRunCreate(
            goal="Draft a professional follow-up email to the team.",
            output_language="en",
        ), "agent-temporal-email")
        model = WorkModel()
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with make_worker(env, DocumentRunner(container, model)):
                await dispatch_tick(container, env.client)
                handle = env.client.get_workflow_handle("shuddho-agent-" + run["id"])
                async with env.time_skipping_unlocked():
                    await asyncio.wait_for(handle.result(), 30)
            saved = container.agent.get(owner, run["id"])
            assert saved["state"] == "completed"
            assert [step["tool"] for step in saved["steps"]] == ["email.draft"]
            assert saved["tool_invocations"][0]["state"] == "completed"
            assert saved["tool_invocations"][0]["receipt"]["resource_type"] == "task"
            assert model.calls == 1
            history = (await handle.fetch_history()).to_json()
            assert "Draft a professional follow-up email to the team." not in history
    asyncio.run(scenario())


def test_agent_worker_restart_reuses_child_task_checkpoint(container):
    async def scenario():
        enabled = replace(container.settings, agent_runtime_enabled=True, work_services_enabled=True)
        container.settings = enabled
        container.repository.settings = enabled
        container.agent.settings = enabled
        owner = account(container)
        run, _ = container.agent.create(owner, AgentRunCreate(
            goal="Draft a professional email update.",
            output_language="en",
        ), "agent-temporal-restart")
        model = WorkModel()
        checkpoint = asyncio.Event()

        class LostAfterDraft(DocumentRunner):
            async def draft(self, task):
                await super().draft(task)
                checkpoint.set()
                await asyncio.Event().wait()

        async with await WorkflowEnvironment.start_time_skipping() as env:
            first = make_worker(env, LostAfterDraft(container, model))
            first_run = asyncio.create_task(first.run())
            await dispatch_tick(container, env.client)
            await asyncio.wait_for(checkpoint.wait(), 30)
            await first.shutdown()
            await first_run

            saved = container.agent.get(owner, run["id"])
            task_id = saved["steps"][0]["state"] == "running" and container.agent.step_resource(run["id"], 1)["resource_id"]
            assert task_id
            assert container.repository.step(task_id, "draft") is not None

            async with make_worker(env, DocumentRunner(container, model)):
                handle = env.client.get_workflow_handle("shuddho-agent-" + run["id"])
                async with env.time_skipping_unlocked():
                    await asyncio.wait_for(handle.result(), 30)
            final = container.agent.get(owner, run["id"])
            assert final["state"] == "completed"
            assert model.calls == 1
    asyncio.run(scenario())



def test_agent_action_waits_for_exact_approval_then_resumes_once(container):
    from action_samples import enable_actions, connected, action_request
    async def scenario():
        provider = enable_actions(container)
        enabled = replace(container.settings, agent_runtime_enabled=True, work_services_enabled=True)
        container.settings = enabled
        container.repository.settings = enabled
        container.agent.settings = enabled
        container.actions.repo.settings = enabled
        owner = account(container)
        connection = connected(container.actions.repo, owner)
        action = container.actions.repo.prepare(owner, action_request(connection), "agent-temporal-action-preview")
        run, _ = container.agent.create(owner, AgentRunCreate(
            goal="Complete the attached external action.",
            action_ids=[action["id"]],
            output_language="en",
        ), "agent-temporal-action-run")

        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with make_worker(env, DocumentRunner(container, WorkModel())):
                await dispatch_tick(container, env.client)
                for _ in range(100):
                    if container.agent.get(owner, run["id"])["state"] == "awaiting_approval":
                        break
                    await asyncio.sleep(0.05)
                waiting = container.agent.get(owner, run["id"])
                assert waiting["state"] == "awaiting_approval"
                assert waiting["steps"][0]["tool"] == "email.send"
                assert waiting["tool_invocations"][0]["state"] == "awaiting_approval"
                assert provider.sent == []

                approved = container.actions.repo.approve(owner, action["id"], action["preview_hash"])
                assert approved["state"] == "queued"
                await dispatch_tick(container, env.client)

                handle = env.client.get_workflow_handle("shuddho-agent-" + run["id"])
                async with env.time_skipping_unlocked():
                    await asyncio.wait_for(handle.result(), 30)

            final = container.agent.get(owner, run["id"])
            assert final["state"] == "completed"
            assert final["tool_invocations"][0]["state"] == "completed"
            receipt = final["tool_invocations"][0]["receipt"]
            assert receipt["resource_type"] == "action"
            assert receipt["resource_id"] == action["id"]
            assert receipt["summary"]["provider_confirmed"] is True
            assert len(provider.sent) == 1
            history = (await handle.fetch_history()).to_json()
            for private in ["recipient@example.org", "private@example.org", "প্রকল্পের অগ্রগতি", "simulated-access-token"]:
                assert private not in history
    asyncio.run(scenario())


def test_agent_action_cancel_before_approval_never_dispatches(container):
    from action_samples import enable_actions, connected, action_request
    provider = enable_actions(container)
    enabled = replace(container.settings, agent_runtime_enabled=True, work_services_enabled=True)
    container.settings = enabled
    container.repository.settings = enabled
    container.agent.settings = enabled
    container.actions.repo.settings = enabled
    owner = account(container)
    connection = connected(container.actions.repo, owner)
    action = container.actions.repo.prepare(owner, action_request(connection), "agent-cancel-action-preview")
    run, _ = container.agent.create(owner, AgentRunCreate(
        goal="Complete the attached external action.",
        action_ids=[action["id"]],
        output_language="en",
    ), "agent-cancel-action-run")
    container.agent.save_plan(owner, run["id"], [
        __import__("services.coworker.agent_schemas", fromlist=["AgentPlanStep"]).AgentPlanStep(
            tool="email.send", arguments={"action_id": action["id"]}
        )
    ])
    container.agent.action_waiting(run["id"], 1, action["id"], "awaiting_approval")
    cancelled = container.agent.cancel(owner, run["id"])
    assert cancelled["state"] == "cancelled"
    assert container.actions.repo.get(owner, action["id"])["state"] == "cancelled"
    worker_id = container.repository.register_worker(
        task_queue=container.settings.task_queue,
        source_revision=container.settings.source_revision,
    )
    assert container.repository.heartbeat_worker(worker_id) == "running"
    assert container.actions.repo.claim_outbox(worker_id=worker_id) == []
    container.repository.mark_worker_drained(worker_id)
    assert provider.sent == []



def test_agent_workflow_replans_once_when_capability_changes(container):
    from services.coworker.agent_schemas import AgentPlannerProposal
    async def scenario():
        enabled = replace(container.settings, agent_runtime_enabled=True, intelligent_planner_enabled=True,
                          work_services_enabled=True, max_agent_planner_calls=2,
                          agent_planner_token_budget=16000)
        container.settings = enabled
        container.repository.settings = enabled
        container.agent.settings = enabled
        owner = account(container)
        run, _ = container.agent.create(owner, AgentRunCreate(
            goal="Draft a professional follow-up email.", output_language="en"
        ), "temporal-intelligent-replan")

        class Planner:
            def __init__(self):
                self.calls = 0
            async def propose(self, *_args, **kwargs):
                self.calls += 1
                tool = "email.draft" if self.calls == 1 else "report.create"
                return AgentPlannerProposal.model_validate({
                    "steps": [{"tool": tool, "objective": "Prepare the requested professional update."}]
                }), 50, 1

        gate = asyncio.Event()
        planner = Planner()
        runner = DocumentRunner(container, FakeModel())

        class GatedRuntime(AgentRuntime):
            async def execute_step(self, run_id, ordinal):
                if planner.calls == 1:
                    gate.set()
                    await asyncio.sleep(0.1)
                return await super().execute_step(run_id, ordinal)

        runtime = GatedRuntime(container, runner, planner=planner)
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with make_worker(env, runner, runtime):
                await dispatch_tick(container, env.client)
                await asyncio.wait_for(gate.wait(), 30)
                changed = replace(enabled, work_services_enabled=False)
                container.settings = changed
                container.repository.settings = changed
                container.agent.settings = changed
                runtime.container.settings = changed
                handle = env.client.get_workflow_handle("shuddho-agent-" + run["id"])
                async with env.time_skipping_unlocked():
                    await asyncio.wait_for(handle.result(), 30)
                history = (await handle.fetch_history()).to_json()
        saved = container.agent.get(owner, run["id"])
        assert saved["state"] == "completed"
        assert saved["planner_mode"] == "replanned"
        assert saved["planner_calls"] == 2
        assert planner.calls == 2
        assert [step["tool"] for step in saved["steps"]] == ["report.create"]
        assert "Draft a professional follow-up email." not in history
    asyncio.run(scenario())



def test_agent_workflow_chains_prior_task_output_without_temporal_payload_leak(container):
    from services.coworker.agent_schemas import AgentPlannerProposal

    async def scenario():
        enabled = replace(
            container.settings,
            agent_runtime_enabled=True,
            intelligent_planner_enabled=True,
            agent_handoffs_enabled=True,
            work_services_enabled=True,
        )
        container.settings = enabled
        container.repository.settings = enabled
        container.agent.settings = enabled
        owner = account(container)
        run, _ = container.agent.create(owner, AgentRunCreate(
            goal="Create a project document and then draft a follow-up email.",
            output_language="en",
        ), "temporal-agent-handoff")

        class Planner:
            async def propose(self, *_args, **_kwargs):
                return AgentPlannerProposal.model_validate({
                    "steps": [
                        {"tool": "document.create", "objective": "Create the project document."},
                        {"tool": "email.draft", "objective": "Draft the follow-up email."},
                    ]
                }), 40, 1

        runner = DocumentRunner(container, WorkModel())
        runtime = AgentRuntime(container, runner, planner=Planner())
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with make_worker(env, runner, runtime):
                await dispatch_tick(container, env.client)
                handle = env.client.get_workflow_handle("shuddho-agent-" + run["id"])
                async with env.time_skipping_unlocked():
                    await asyncio.wait_for(handle.result(), 30)
                history = (await handle.fetch_history()).to_json()

        saved = container.agent.get(owner, run["id"])
        assert saved["state"] == "completed"
        assert [step["tool"] for step in saved["steps"]] == ["document.create", "email.draft"]
        handoff = saved["tool_invocations"][1]["receipt"]["summary"]["handoff"]
        assert len(handoff) == 1
        assert handoff[0]["tool"] == "document.create"
        assert handoff[0]["ordinal"] == 1
        assert "The team completed 12 reviews." not in history
        assert "Project update" not in history

    asyncio.run(scenario())


def test_agent_workflow_replans_remaining_steps_after_incomplete_result(container):
    from services.coworker.agent_schemas import AgentPlannerProposal

    async def scenario():
        enabled = replace(
            container.settings,
            agent_runtime_enabled=True,
            intelligent_planner_enabled=True,
            agent_outcome_replan_enabled=True,
            work_services_enabled=True,
            max_agent_planner_calls=2,
            agent_planner_token_budget=16000,
        )
        container.settings = enabled
        container.repository.settings = enabled
        container.agent.settings = enabled
        owner = account(container)
        run, _ = container.agent.create(owner, AgentRunCreate(
            goal="Create a project document and then draft a follow-up email.",
            output_language="en",
        ), "temporal-outcome-replan")

        class Planner:
            def __init__(self):
                self.calls = []
            async def propose(self, *_args, **kwargs):
                self.calls.append(kwargs.get("reason"))
                steps = (
                    [
                        {"tool": "document.create", "objective": "Create the project document."},
                        {"tool": "email.draft", "objective": "Draft the follow-up email."},
                    ]
                    if len(self.calls) == 1 else
                    [{"tool": "social.draft", "objective": "Prepare a concise update despite missing details."}]
                )
                return AgentPlannerProposal.model_validate({"steps": steps}), 40, 1

        planner = Planner()
        runner = DocumentRunner(container, WorkModel(missing=True))
        runtime = AgentRuntime(container, runner, planner=planner)
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with make_worker(env, runner, runtime):
                await dispatch_tick(container, env.client)
                handle = env.client.get_workflow_handle("shuddho-agent-" + run["id"])
                async with env.time_skipping_unlocked():
                    await asyncio.wait_for(handle.result(), 30)
                history = (await handle.fetch_history()).to_json()

        saved = container.agent.get(owner, run["id"])
        assert saved["state"] == "completed"
        assert saved["planner_calls"] == 2
        assert planner.calls == ["initial", "result_incomplete"]
        assert [step["tool"] for step in saved["steps"]] == ["document.create", "social.draft"]
        assert saved["steps"][0]["state"] == "completed"
        assert "Please provide the missing recipient." not in history
        assert "The team completed 12 reviews." not in history

    asyncio.run(scenario())


def test_agent_dependency_graph_is_server_owned_and_blocks_out_of_order_execution(container):
    from coworker_samples import WorkModel
    from services.coworker.agent_runtime import AgentRuntime
    from services.coworker.agent_schemas import AgentPlanStep, AgentRunCreate

    enabled = replace(
        container.settings,
        agent_runtime_enabled=True,
        agent_dependency_graph_enabled=True,
        work_services_enabled=True,
    )
    container.settings = enabled
    container.repository.settings = enabled
    container.agent.settings = enabled
    owner = account(container)
    run, _ = container.agent.create(owner, AgentRunCreate(
        goal="Create a document and then an email draft.", output_language="en"
    ), "agent-dependency-graph")
    saved = container.agent.save_plan(owner, run["id"], [
        AgentPlanStep(tool="document.create", arguments={
            "instruction": run["goal"], "notes": "", "document_ids": [], "output_language": "en",
        }),
        AgentPlanStep(tool="email.draft", arguments={
            "instruction": run["goal"], "notes": "", "document_ids": [], "output_language": "en",
        }),
    ])
    assert saved["steps"][0]["depends_on"] == []
    assert saved["steps"][1]["depends_on"] == [1]
    runtime = AgentRuntime(container, DocumentRunner(container, WorkModel()))
    with pytest.raises(CoworkerError) as blocked:
        asyncio.run(runtime.execute_step(run["id"], 2))
    assert blocked.value.code == "dependency_blocked"
    asyncio.run(runtime.execute_step(run["id"], 1))
    assert container.agent.dependency_state(owner, run["id"], 2)["ready"] is True


def test_agent_dependency_graph_flag_off_preserves_linear_runtime_contract(container):
    from services.coworker.agent_schemas import AgentPlanStep, AgentRunCreate

    enabled = replace(
        container.settings,
        agent_runtime_enabled=True,
        agent_dependency_graph_enabled=False,
        work_services_enabled=True,
    )
    container.settings = enabled
    container.repository.settings = enabled
    container.agent.settings = enabled
    owner = account(container)
    run, _ = container.agent.create(owner, AgentRunCreate(
        goal="Create a document and email draft.", output_language="en"
    ), "agent-dependency-graph-off")
    saved = container.agent.save_plan(owner, run["id"], [
        AgentPlanStep(tool="document.create", arguments={
            "instruction": run["goal"], "notes": "", "document_ids": [], "output_language": "en",
        }),
        AgentPlanStep(tool="email.draft", arguments={
            "instruction": run["goal"], "notes": "", "document_ids": [], "output_language": "en",
        }),
    ])
    assert all(step["depends_on"] == [] for step in saved["steps"])
    assert container.agent.dependency_state(owner, run["id"], 2)["ready"] is True


def test_agent_dependency_graph_replan_rebuilds_only_unstarted_edges(container):
    from coworker_samples import WorkModel
    from services.coworker.agent_runtime import AgentRuntime
    from services.coworker.agent_schemas import AgentPlanStep, AgentRunCreate

    enabled = replace(
        container.settings,
        agent_runtime_enabled=True,
        agent_dependency_graph_enabled=True,
        work_services_enabled=True,
    )
    container.settings = enabled
    container.repository.settings = enabled
    container.agent.settings = enabled
    owner = account(container)
    run, _ = container.agent.create(owner, AgentRunCreate(
        goal="Create three work outputs.", output_language="en"
    ), "agent-dependency-replan")
    container.agent.save_plan(owner, run["id"], [
        AgentPlanStep(tool="document.create", arguments={
            "instruction": run["goal"], "notes": "", "document_ids": [], "output_language": "en",
        }),
        AgentPlanStep(tool="social.draft", arguments={
            "instruction": run["goal"], "notes": "", "document_ids": [], "output_language": "en",
        }),
        AgentPlanStep(tool="email.draft", arguments={
            "instruction": run["goal"], "notes": "", "document_ids": [], "output_language": "en",
        }),
    ])
    runtime = AgentRuntime(container, DocumentRunner(container, WorkModel()))
    asyncio.run(runtime.execute_step(run["id"], 1))
    replaced = container.agent.replace_remaining_plan(owner, run["id"], 2, [
        AgentPlanStep(tool="meeting.prepare", arguments={
            "instruction": run["goal"], "notes": "", "document_ids": [], "output_language": "en",
        }),
        AgentPlanStep(tool="email.draft", arguments={
            "instruction": run["goal"], "notes": "", "document_ids": [], "output_language": "en",
        }),
    ])
    assert replaced["steps"][0]["state"] == "completed"
    assert replaced["steps"][1]["depends_on"] == [1]
    assert replaced["steps"][2]["depends_on"] == [2]


def seed_parallel_work_dependencies(container, owner, run_id):
    """Seed a valid persisted DAG for scheduler/restart tests.

    The planner derives document dependencies conservatively. These tests
    exercise durable graph execution, not that separate derivation contract.
    Two research branches cannot use the reviewed pilot's one-call budget.
    """
    from sqlalchemy import select
    from services.coworker.models import AgentStep

    with container.repository.sessions.begin() as db:
        steps = db.scalars(select(AgentStep).where(
            AgentStep.owner_id == owner,
            AgentStep.run_id == run_id,
        ).order_by(AgentStep.ordinal)).all()
        assert len(steps) == 3
        assert [step.tool_name for step in steps] == [
            "research.search", "document.create", "document.create",
        ]
        steps[1].depends_on_ordinals = []
        steps[2].depends_on_ordinals = [1, 2]
    saved = container.agent.get(owner, run_id)
    assert [step["depends_on"] for step in saved["steps"]] == [[], [], [1, 2]]


def test_agent_v2_fans_out_research_and_work_steps_then_fans_in(container):
    async def scenario():
        enabled = replace(
            container.settings,
            agent_runtime_enabled=True,
            agent_dependency_graph_enabled=True,
            agent_parallel_execution_enabled=True,
            research_services_enabled=True,
            work_services_enabled=True,
            max_agent_parallel_steps=2,
        )
        container.settings = enabled
        container.repository.settings = enabled
        container.agent.settings = enabled
        enable_reviewed_pilot(container)
        owner = account(container)
        run, _ = container.agent.create(
            owner,
            AgentRunCreate(
                goal="Research two sources and create a project document.",
                output_language="en",
            ),
            "agent-parallel-fan-in",
            tool_allowlist=["document.create", "research.search"],
        )
        container.agent.save_plan(owner, run["id"], [
            AgentPlanStep(tool="research.search", arguments={
                "instruction": "Research the first public update.", "notes": "", "document_ids": [],
                "output_language": "en", "query": "first public project update", "time_range": "any",
            }),
            AgentPlanStep(tool="document.create", arguments={
                "instruction": "Create an independent supporting note.", "notes": "",
                "document_ids": [], "output_language": "en",
            }),
            AgentPlanStep(tool="document.create", arguments={
                "instruction": "Create the combined project document.", "notes": "",
                "document_ids": [], "output_language": "en",
            }),
        ])
        seed_parallel_work_dependencies(container, owner, run["id"])

        entered = set()
        finished = set()
        both_started = asyncio.Event()
        runner = DocumentRunner(container, WorkModel(), research=SimulatedResearch(enabled))

        class ObservedRuntime(AgentRuntime):
            async def execute_step(self, run_id, ordinal):
                if ordinal in {1, 2}:
                    entered.add(ordinal)
                    if entered == {1, 2}:
                        both_started.set()
                    await asyncio.wait_for(both_started.wait(), 10)
                    result = await super().execute_step(run_id, ordinal)
                    finished.add(ordinal)
                    return result
                if ordinal == 3:
                    assert finished == {1, 2}
                return await super().execute_step(run_id, ordinal)

        runtime = ObservedRuntime(container, runner)
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with make_worker(env, runner, runtime):
                await dispatch_tick(container, env.client)
                handle = env.client.get_workflow_handle("shuddho-agent-" + run["id"])
                async with env.time_skipping_unlocked():
                    await asyncio.wait_for(handle.result(), 30)

        final = container.agent.get(owner, run["id"])
        assert final["state"] == "completed"
        assert entered == {1, 2}
        assert finished == {1, 2}
        assert all(step["state"] == "completed" for step in final["steps"])

    asyncio.run(scenario())


def test_agent_v2_failed_branch_preserves_completed_independent_work_and_blocks_fan_in(container):
    async def scenario():
        enabled = replace(
            container.settings,
            agent_runtime_enabled=True,
            agent_dependency_graph_enabled=True,
            agent_parallel_execution_enabled=True,
            research_services_enabled=True,
            work_services_enabled=True,
            max_agent_parallel_steps=2,
        )
        container.settings = enabled
        container.repository.settings = enabled
        container.agent.settings = enabled
        enable_reviewed_pilot(container)
        owner = account(container)
        run, _ = container.agent.create(
            owner,
            AgentRunCreate(
                goal="Research two sources and create a project document.",
                output_language="en",
            ),
            "agent-parallel-failure",
            tool_allowlist=["document.create", "research.search"],
        )
        container.agent.save_plan(owner, run["id"], [
            AgentPlanStep(tool="research.search", arguments={
                "instruction": "Research the first public update.", "notes": "", "document_ids": [],
                "output_language": "en", "query": "first public project update", "time_range": "any",
            }),
            AgentPlanStep(tool="document.create", arguments={
                "instruction": "Create an independent supporting note.", "notes": "",
                "document_ids": [], "output_language": "en",
            }),
            AgentPlanStep(tool="document.create", arguments={
                "instruction": "Create the combined project document.", "notes": "",
                "document_ids": [], "output_language": "en",
            }),
        ])
        seed_parallel_work_dependencies(container, owner, run["id"])
        runner = DocumentRunner(container, WorkModel(), research=SimulatedResearch(enabled))

        class OneBranchFails(AgentRuntime):
            async def execute_step(self, run_id, ordinal):
                if ordinal == 1:
                    await asyncio.sleep(0.05)
                    raise CoworkerError("simulated_branch_failure", "A simulated branch failed.", 409)
                return await super().execute_step(run_id, ordinal)

        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with make_worker(env, runner, OneBranchFails(container, runner)):
                await dispatch_tick(container, env.client)
                handle = env.client.get_workflow_handle("shuddho-agent-" + run["id"])
                async with env.time_skipping_unlocked():
                    await asyncio.wait_for(handle.result(), 30)

        final = container.agent.get(owner, run["id"])
        assert final["state"] == "failed"
        assert final["error_code"] == "simulated_branch_failure"
        assert final["steps"][0]["state"] == "failed"
        assert final["steps"][1]["state"] == "completed"
        assert final["steps"][2]["state"] == "failed"
        assert final["tool_invocations"][1]["receipt"]["resource_type"] == "task"

    asyncio.run(scenario())


def test_agent_v2_worker_restart_does_not_duplicate_parallel_task_work(container):
    async def scenario():
        enabled = replace(
            container.settings,
            agent_runtime_enabled=True,
            agent_dependency_graph_enabled=True,
            agent_parallel_execution_enabled=True,
            research_services_enabled=True,
            work_services_enabled=True,
            max_agent_parallel_steps=2,
        )
        container.settings = enabled
        container.repository.settings = enabled
        container.agent.settings = enabled
        enable_reviewed_pilot(container)
        owner = account(container)
        run, _ = container.agent.create(
            owner,
            AgentRunCreate(
                goal="Research two sources and create a project document.",
                output_language="en",
            ),
            "agent-parallel-restart",
            tool_allowlist=["document.create", "research.search"],
        )
        container.agent.save_plan(owner, run["id"], [
            AgentPlanStep(tool="research.search", arguments={
                "instruction": "Research the first public update.", "notes": "", "document_ids": [],
                "output_language": "en", "query": "first public project update", "time_range": "any",
            }),
            AgentPlanStep(tool="document.create", arguments={
                "instruction": "Create an independent supporting note.", "notes": "",
                "document_ids": [], "output_language": "en",
            }),
            AgentPlanStep(tool="document.create", arguments={
                "instruction": "Create the combined project document.", "notes": "",
                "document_ids": [], "output_language": "en",
            }),
        ])
        seed_parallel_work_dependencies(container, owner, run["id"])
        model = WorkModel()
        search = SimulatedResearch(enabled)
        checkpoint = asyncio.Event()
        drafted = set()

        class LostAfterParallelDraft(DocumentRunner):
            async def draft(self, task):
                await super().draft(task)
                worker_task = self.container.repository.worker_task(task["id"], False)
                if worker_task["skill_id"] in {"research", "document"}:
                    drafted.add(task["id"])
                    if len(drafted) == 2:
                        checkpoint.set()
                    await asyncio.Event().wait()

        async with await WorkflowEnvironment.start_time_skipping() as env:
            first_runner = LostAfterParallelDraft(container, model, research=search)
            first = make_worker(env, first_runner, AgentRuntime(container, first_runner))
            first_run = asyncio.create_task(first.run())
            await dispatch_tick(container, env.client)
            await asyncio.wait_for(checkpoint.wait(), 30)
            await first.shutdown()
            await first_run

            midway = container.agent.get(owner, run["id"])
            resources = [container.agent.step_resource(run["id"], ordinal) for ordinal in (1, 2)]
            assert all(resource and resource["resource_type"] == "task" for resource in resources)
            assert len({resource["resource_id"] for resource in resources}) == 2
            assert all(container.repository.step(resource["resource_id"], "draft") is not None for resource in resources)
            assert model.calls == 2
            assert midway["steps"][2]["state"] == "planned"

            runner = DocumentRunner(container, model, research=search)
            async with make_worker(env, runner, AgentRuntime(container, runner)):
                handle = env.client.get_workflow_handle("shuddho-agent-" + run["id"])
                async with env.time_skipping_unlocked():
                    await asyncio.wait_for(handle.result(), 30)

        final = container.agent.get(owner, run["id"])
        assert final["state"] == "completed"
        assert model.calls == 3
        assert search.calls == 1
        assert all(step["state"] == "completed" for step in final["steps"])

    asyncio.run(scenario())

def test_agent_v3_deepseek_adapter_executes_grounded_multistep_workflow(container):
    async def scenario():
        import json
        import httpx
        from services.coworker.agent_planning_model import DeepSeekAgentPlanner

        goal = "Create a project document, then use the verified result to draft a follow-up email."
        enabled = replace(
            container.settings,
            agent_runtime_enabled=True,
            agent_runtime_v3_enabled=True,
            intelligent_planner_enabled=True,
            work_services_enabled=True,
            artifact_services_enabled=True,
            agent_handoffs_enabled=True,
            agent_multi_handoffs_enabled=True,
            deepseek_api_key="synthetic-test-key",
            max_agent_v3_planner_calls=4,
            agent_v3_planner_token_budget=24000,
        )
        container.settings = enabled
        container.repository.settings = enabled
        container.agent.settings = enabled
        owner = account(container)
        run, _ = container.agent.create(
            owner,
            AgentRunCreate(goal=goal, output_language="en"),
            "agent-v3-deepseek-adapter-e2e",
        )
        assert run["runtime_version"] == 3

        decisions = [
            {
                "decision": "next_step",
                "tool": "document.create",
                "objective": "Create the project document.",
            },
            {
                "decision": "next_step",
                "tool": "email.draft",
                "objective": "Draft a follow-up email grounded in the verified document result.",
            },
            {"decision": "complete"},
        ]
        observed_requests = []

        def respond(request):
            request_body = json.loads(request.content.decode("utf-8"))
            user_message = next(
                message for message in request_body["messages"]
                if message["role"] == "user"
            )
            user_payload = json.loads(user_message["content"])
            observed_requests.append((request_body, user_payload))
            decision = decisions[len(observed_requests) - 1]
            return httpx.Response(
                200,
                json={
                    "choices": [{
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(decision),
                        },
                    }],
                    "usage": {"total_tokens": 50},
                },
            )

        class CaptureHandoffWorkModel(WorkModel):
            def __init__(self):
                super().__init__()
                self.email_sources = []

            def messages(self, task, sources):
                if task["skill_id"] == "email":
                    self.email_sources = [dict(source) for source in sources]
                return super().messages(task, sources)

        planner = DeepSeekAgentPlanner(enabled, httpx.MockTransport(respond))
        model = CaptureHandoffWorkModel()
        runner = DocumentRunner(container, model)
        runtime = AgentRuntime(container, runner, planner=planner)
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with make_worker(env, runner, runtime):
                await dispatch_tick(container, env.client)
                handle = env.client.get_workflow_handle("shuddho-agent-" + run["id"])
                async with env.time_skipping_unlocked():
                    await asyncio.wait_for(handle.result(), 30)
                history = (await handle.fetch_history()).to_json()

        saved = container.agent.get(owner, run["id"])
        assert len(observed_requests) == 3
        assert all(body["model"] == enabled.deepseek_model for body, _ in observed_requests)
        assert all(body["stream"] is False for body, _ in observed_requests)
        assert all(body["response_format"] == {"type": "json_object"} for body, _ in observed_requests)
        assert all(payload["permissions"]["model_may_expand_authority"] is False
                   for _, payload in observed_requests)
        assert observed_requests[0][1]["verified_observations"] == []
        document_observation = observed_requests[1][1]["verified_observations"][0]
        assert document_observation["tool"] == "document.create"
        assert document_observation["status"] == "completed"
        assert document_observation["summary"]["result_excerpt"].strip()
        final_observations = observed_requests[2][1]["verified_observations"]
        assert [item["tool"] for item in final_observations] == ["document.create", "email.draft"]
        assert all(item["status"] == "completed" for item in final_observations)

        assert saved["state"] == "completed"
        assert saved["runtime_version"] == 3
        assert saved["planner_mode"] == "v3"
        assert saved["planner_calls"] == 3
        assert saved["planner_actual_tokens"] == 150
        assert [item["decision"] for item in saved["decisions"]] == [
            "next_step", "next_step", "complete",
        ]
        assert [step["tool"] for step in saved["steps"]] == ["document.create", "email.draft"]
        assert all(item["receipt"]["status"] == "completed" for item in saved["tool_invocations"])

        # The downstream draft must consume the exact completed upstream artifact,
        # with owner-scoped provenance and a source ID bound into the draft.
        upstream = saved["tool_invocations"][0]
        downstream = saved["tool_invocations"][1]
        handoff_source_id = "agent-step-" + upstream["id"]
        # The email draft intentionally retains its original user brief as well as
        # the verified upstream handoff. Assert the handoff by identity, not list order.
        assert len(model.email_sources) == 2
        brief_source = next(source for source in model.email_sources if source["id"] == "brief")
        assert brief_source["text"]
        model_source = next(
            source for source in model.email_sources if source["id"] == handoff_source_id
        )
        assert "The team completed 12 reviews." in model_source["text"]
        import hashlib
        assert hashlib.sha256(model_source["text"].encode("utf-8")).hexdigest() == model_source["sha256"]

        email_draft = container.repository.step(downstream["receipt"]["resource_id"], "draft")
        assert {source["id"] for source in email_draft["sources"]} == {"brief", handoff_source_id}
        persisted_handoff_source = next(
            source for source in email_draft["sources"] if source["id"] == handoff_source_id
        )
        assert persisted_handoff_source["sha256"] == model_source["sha256"]
        assert email_draft["handoff_provenance"][0]["tool"] == "document.create"
        assert email_draft["handoff_provenance"][0]["invocation_id"] == upstream["id"]
        assert email_draft["draft"]["email"]["body"] == "The team completed 12 reviews."
        assert set(email_draft["draft"]["source_ids"]) == {"brief", handoff_source_id}
        assert any(
            source["id"] == handoff_source_id and len(source["sha256"]) == 64
            for source in email_draft["sources"]
        )
        assert goal not in history
        assert "synthetic-test-key" not in history
        assert "The team completed 12 reviews." not in history

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("fault", "status_code", "expected_attempts"),
    [
        ("429", 429, 2),
        ("500", 500, 2),
        ("timeout", None, 2),
        ("400", 400, 1),
    ],
)
def test_agent_v3_model_failures_retry_within_bound_without_creating_work(
    container, fault, status_code, expected_attempts,
):
    async def scenario():
        import httpx
        from services.coworker.agent_planning_model import DeepSeekAgentPlanner
        from sqlalchemy import select
        from services.coworker.models import AgentDecision, MemoryProposal, ToolInvocation

        enabled = replace(
            container.settings,
            agent_runtime_enabled=True,
            agent_runtime_v3_enabled=True,
            intelligent_planner_enabled=True,
            work_services_enabled=True,
            artifact_services_enabled=True,
            agent_memory_enabled=True,
            context_retrieval_enabled=True,
            deepseek_api_key="synthetic-test-key",
            max_active_agent_runs=10,
            max_agent_v3_planner_calls=2,
            agent_v3_planner_token_budget=16000,
        )
        container.settings = enabled
        container.repository.settings = enabled
        container.agent.settings = enabled
        container.context.settings = enabled
        container.memory.settings = enabled
        owner = account(container)
        run, _ = container.agent.create(
            owner,
            AgentRunCreate(goal="Create a concise project update.", output_language="en"),
            f"agent-v3-model-failure-{fault}",
        )
        assert run["runtime_version"] == 3

        attempts = 0

        def respond(request):
            nonlocal attempts
            attempts += 1
            if fault == "timeout":
                raise httpx.ReadTimeout("PRIVATE timeout detail", request=request)
            return httpx.Response(status_code, text="PRIVATE PROVIDER BODY")

        planner = DeepSeekAgentPlanner(enabled, httpx.MockTransport(respond))
        runner = DocumentRunner(container, WorkModel())
        runtime = AgentRuntime(container, runner, planner=planner)
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with make_worker(env, runner, runtime):
                await dispatch_tick(container, env.client)
                handle = env.client.get_workflow_handle("shuddho-agent-" + run["id"])
                async with env.time_skipping_unlocked():
                    await asyncio.wait_for(handle.result(), 30)
                history = (await handle.fetch_history()).to_json()

        saved = container.agent.get(owner, run["id"])
        assert attempts == expected_attempts
        assert saved["state"] == "failed"
        assert saved["planner_calls"] == expected_attempts
        assert saved["decisions"] == []
        assert saved["plan"] == []
        # Ordinal zero is the persistent run-created sentinel, not executable work.
        assert len(saved["steps"]) == 1
        assert saved["steps"][0]["ordinal"] == 0
        assert saved["steps"][0]["tool"] is None
        assert saved["tool_invocations"] == []
        assert "PRIVATE" not in history
        with container.repository.sessions() as db:
            assert db.scalars(select(AgentDecision).where(
                AgentDecision.run_id == run["id"],
            )).all() == []
            assert db.scalars(select(MemoryProposal).where(
                MemoryProposal.run_id == run["id"],
            )).all() == []
            assert db.scalars(select(ToolInvocation).where(
                ToolInvocation.run_id == run["id"],
            )).all() == []

    asyncio.run(scenario())


@pytest.mark.parametrize("transient_draft_failure", [False, True])
def test_agent_v3_result_aware_decisions_change_next_step_and_verify_completion(container, transient_draft_failure):
    async def scenario():
        enabled = replace(
            container.settings,
            agent_runtime_enabled=True,
            agent_runtime_v3_enabled=True,
            intelligent_planner_enabled=True,
            work_services_enabled=True,
            max_agent_v3_planner_calls=4,
            agent_v3_planner_token_budget=24000,
        )
        container.settings = enabled
        container.repository.settings = enabled
        container.agent.settings = enabled
        owner = account(container)
        run, _ = container.agent.create(
            owner,
            AgentRunCreate(
                goal="Create a project document, then use the verified result to draft a follow-up email.",
                output_language="en",
            ),
            "agent-v3-result-aware",
        )
        assert run["runtime_version"] == 3

        class ResultAwarePlanner:
            def __init__(self):
                self.calls = []
            async def decide(self, goal, tools, observations, *, remaining_budget, dependencies):
                self.calls.append(list(observations))
                if len(self.calls) == 1:
                    decision = AgentV3Decision(
                        decision="next_step",
                        tool="document.create",
                        objective="Create the project document.",
                    )
                elif len(self.calls) == 2:
                    assert observations and observations[0]["tool"] == "document.create"
                    assert "result_excerpt" in observations[0]["summary"]
                    decision = AgentV3Decision(
                        decision="next_step",
                        tool="email.draft",
                        objective="Draft a follow-up email grounded in the verified document result.",
                    )
                else:
                    assert len(observations) == 2
                    decision = AgentV3Decision(decision="complete")
                return decision, 50, 1, {
                    "model": "synthetic-v3",
                    "prompt_sha256": "a" * 64,
                    "tool_schema_sha256": "b" * 64,
                }

        class TransientWorkModel(WorkModel):
            attempts = 0

            async def generate(self, *args):
                self.attempts += 1
                if transient_draft_failure and self.attempts == 1:
                    raise DraftFailure(
                        "model_unavailable", "Synthetic transient draft failure.",
                        retryable=True, total_tokens=3,
                    )
                return await super().generate(*args)

        planner = ResultAwarePlanner()
        model = TransientWorkModel()
        runner = DocumentRunner(container, model)
        runtime = AgentRuntime(container, runner, planner=planner)
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with make_worker(env, runner, runtime):
                await dispatch_tick(container, env.client)
                handle = env.client.get_workflow_handle("shuddho-agent-" + run["id"])
                async with env.time_skipping_unlocked():
                    await asyncio.wait_for(handle.result(), 30)
                history = (await handle.fetch_history()).to_json()

        saved = container.agent.get(owner, run["id"])
        assert saved["state"] == "completed"
        assert saved["runtime_version"] == 3
        assert saved["planner_mode"] == "v3"
        assert saved["planner_calls"] == 3
        assert saved["planner_actual_tokens"] == 150
        assert [item["decision"] for item in saved["decisions"]] == ["next_step", "next_step", "complete"]
        assert [step["tool"] for step in saved["steps"]] == ["document.create", "email.draft"]
        assert all(item["receipt"]["status"] == "completed" for item in saved["tool_invocations"])
        assert model.attempts == (3 if transient_draft_failure else 2)
        retries = [item for item in saved["checkpoints"] if item["kind"] == "tool_retry"]
        assert len(retries) == (1 if transient_draft_failure else 0)
        if transient_draft_failure:
            assert retries[0]["evidence"] == {"attempt": 2, "error_code": "provider_unavailable"}
        from sqlalchemy import select
        from services.coworker.models import Task
        with container.repository.sessions() as db:
            tasks = db.scalars(select(Task).where(Task.agent_run_id == run["id"])).all()
            assert len(tasks) == 2
            for ordinal, invocation in enumerate(saved["tool_invocations"], 1):
                task = next(item for item in tasks if item.id == invocation["receipt"]["resource_id"])
                assert task.idempotency_key == f'agent:{run["id"]}:{ordinal}'
                assert task.agent_step_id == invocation["step_id"]
                assert task.state == "completed"
        assert await runtime.execute_step(run["id"], 1) == {"status": "completed"}
        assert container.agent.get(owner, run["id"])["tool_invocations"] == saved["tool_invocations"]
        assert model.attempts == (3 if transient_draft_failure else 2)
        assert "Create a project document, then use the verified result" not in history
        assert "The team completed 12 reviews." not in history

    asyncio.run(scenario())


def test_agent_v3_rejects_unverified_completion_and_unregistered_tool(container):
    async def scenario():
        enabled = replace(
            container.settings,
            agent_runtime_enabled=True,
            agent_runtime_v3_enabled=True,
            intelligent_planner_enabled=True,
            work_services_enabled=True,
            max_agent_v3_planner_calls=4,
            agent_v3_planner_token_budget=24000,
        )
        container.settings = enabled
        container.repository.settings = enabled
        container.agent.settings = enabled
        owner = account(container)

        class CompleteFirst:
            async def decide(self, *_args, **_kwargs):
                return AgentV3Decision(decision="complete"), 10, 1, {
                    "model": "synthetic-v3", "prompt_sha256": "c" * 64, "tool_schema_sha256": "d" * 64,
                }

        run, _ = container.agent.create(
            owner,
            AgentRunCreate(goal="Create a document.", output_language="en"),
            "agent-v3-unverified-complete",
        )
        runtime = AgentRuntime(container, DocumentRunner(container, WorkModel()), planner=CompleteFirst())
        with pytest.raises(CoworkerError) as incomplete:
            await runtime.decide_v3(run["id"])
        assert incomplete.value.code == "agent_unverified_completion"

        class BadTool:
            async def decide(self, *_args, **_kwargs):
                return AgentV3Decision(
                    decision="next_step", tool="shell.exec", objective="Run an arbitrary command."
                ), 10, 1, {
                    "model": "synthetic-v3", "prompt_sha256": "e" * 64, "tool_schema_sha256": "f" * 64,
                }

        second, _ = container.agent.create(
            owner,
            AgentRunCreate(goal="Run a command.", output_language="en"),
            "agent-v3-bad-tool",
        )
        runtime = AgentRuntime(container, DocumentRunner(container, WorkModel()), planner=BadTool())
        with pytest.raises(CoworkerError) as scoped:
            await runtime.decide_v3(second["id"])
        assert scoped.value.code == "planner_tool_scope"

    asyncio.run(scenario())


def test_agent_runtime_version_is_frozen_per_new_run(container):
    async def scenario():
        owner = account(container)

        v1_settings = replace(
            container.settings,
            agent_runtime_enabled=True,
            agent_runtime_v3_enabled=False,
            agent_dependency_graph_enabled=False,
            agent_parallel_execution_enabled=False,
            max_active_agent_runs=4,
        )
        container.settings = v1_settings
        container.repository.settings = v1_settings
        container.agent.settings = v1_settings
        v1, _ = container.agent.create(
            owner, AgentRunCreate(goal="Create a document.", output_language="en"), "frozen-v1"
        )

        v2_settings = replace(
            v1_settings,
            agent_dependency_graph_enabled=True,
            agent_parallel_execution_enabled=True,
        )
        container.settings = v2_settings
        container.repository.settings = v2_settings
        container.agent.settings = v2_settings
        v2, _ = container.agent.create(
            owner, AgentRunCreate(goal="Create a document.", output_language="en"), "frozen-v2"
        )

        v3_settings = replace(
            v2_settings,
            agent_runtime_v3_enabled=True,
            intelligent_planner_enabled=True,
        )
        container.settings = v3_settings
        container.repository.settings = v3_settings
        container.agent.settings = v3_settings
        v3, _ = container.agent.create(
            owner, AgentRunCreate(goal="Create a document.", output_language="en"), "frozen-v3"
        )
        assert [v1["runtime_version"], v2["runtime_version"], v3["runtime_version"]] == [1, 2, 3]

        # Roll the feature flag back before dispatch. The already-admitted v3 run
        # remains v3; new admission returns to the prior v2 path.
        rolled_back = replace(v3_settings, agent_runtime_v3_enabled=False)
        container.settings = rolled_back
        container.repository.settings = rolled_back
        container.agent.settings = rolled_back

        class Client:
            def __init__(self):
                self.entries = {}
            async def start_workflow(self, entry, value, **kwargs):
                self.entries[str(value["run_id"] if isinstance(value, dict) else value)] = entry

        client = Client()
        worker_id = await asyncio.to_thread(
            container.repository.register_worker,
            task_queue=container.settings.task_queue,
            source_revision=container.settings.source_revision,
        )
        assert await asyncio.to_thread(container.repository.heartbeat_worker, worker_id) == "running"
        run_ids = [v1["id"], v2["id"], v3["id"]]
        claimed = await asyncio.to_thread(
            container.agent.claim_outbox,
            worker_id=worker_id,
            run_ids=run_ids,
        )
        assert set(claimed) == set(run_ids)
        dispatcher = Dispatcher(container, client, worker_id)
        try:
            for run_id in claimed:
                try:
                    await dispatcher.dispatch_agent_run(run_id)
                finally:
                    await asyncio.to_thread(
                        container.repository.complete_worker_claim,
                        worker_id=worker_id,
                        claim_type="agent_dispatch",
                        resource_id=run_id,
                    )
        finally:
            await asyncio.to_thread(container.repository.mark_worker_drained, worker_id)
        assert client.entries[v1["id"]] == AgentWorkflow.run
        assert client.entries[v2["id"]] == AgentWorkflowV2.run
        assert client.entries[v3["id"]] == AgentWorkflowV3.run

        later, _ = container.agent.create(
            owner, AgentRunCreate(goal="Create another document.", output_language="en"), "post-v3-rollback"
        )
        assert later["runtime_version"] == 2

    asyncio.run(scenario())


def test_object_store_disconnect_retries_export_and_verification_without_false_completion(container):
    import hashlib
    import threading

    async def scenario():
        owner = account(container)
        task = new_task(container, owner)
        delegate = container.storage

        class FaultingStore:
            def __init__(self, wrapped):
                self.wrapped = wrapped
                self.put_calls = []
                self.target_put_calls = []
                self.get_calls = []
                self.get_attempts = 0
                self.put_retry_entered = threading.Event()
                self.release_put = threading.Event()
                self.get_retry_entered = threading.Event()
                self.release_get = threading.Event()

            def put(self, key, data, content_type):
                digest = hashlib.sha256(data).hexdigest()
                self.put_calls.append((key, digest))
                if key.endswith("/email-draft.txt"):
                    self.target_put_calls.append((key, digest))
                    if len(self.target_put_calls) == 1:
                        # This deterministic text artifact was stored, but its write response was lost.
                        self.wrapped.put(key, data, content_type)
                        raise OSError("simulated object-store write response loss")
                    if len(self.target_put_calls) == 2:
                        self.put_retry_entered.set()
                        if not self.release_put.wait(20):
                            raise TimeoutError("test did not release the object-store write retry")
                return self.wrapped.put(key, data, content_type)

            def get(self, key, max_bytes):
                self.get_calls.append(key)
                self.get_attempts += 1
                if self.get_attempts == 1:
                    raise OSError("simulated object-store read disconnect")
                if self.get_attempts == 2:
                    self.get_retry_entered.set()
                    if not self.release_get.wait(20):
                        raise TimeoutError("test did not release the object-store read retry")
                return self.wrapped.get(key, max_bytes)

            def __getattr__(self, name):
                return getattr(self.wrapped, name)

        storage = FaultingStore(delegate)
        container.storage = storage
        model = FakeModel()

        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with make_worker(env, DocumentRunner(container, model)):
                await dispatch_tick(container, env.client)
                handle = await run_handle(env, task["id"])
                async with env.time_skipping_unlocked():
                    assert await asyncio.wait_for(
                        asyncio.to_thread(storage.put_retry_entered.wait, 20), 30
                    )
                    current = container.repository.get_task(owner, task["id"])
                    assert current["state"] != "completed"
                    assert container.repository.step(task["id"], "export") is None

                    storage.release_put.set()
                    assert await asyncio.wait_for(
                        asyncio.to_thread(storage.get_retry_entered.wait, 20), 30
                    )
                    current = container.repository.get_task(owner, task["id"])
                    assert current["state"] != "completed"
                    assert current["artifacts"] == []
                    assert container.repository.step(task["id"], "export") is not None

                    storage.release_get.set()
                    await asyncio.wait_for(handle.result(), 30)

        result = container.repository.get_task(owner, task["id"])
        assert result["state"] == "completed"
        assert len(result["artifacts"]) == 4
        assert model.calls == 1
        # The deterministic text artifact is retried against the exact same key and bytes.
        assert storage.target_put_calls[0] == storage.target_put_calls[1]
        # Completion re-reads the same first artifact after the transient read fault.
        assert storage.get_calls[0] == storage.get_calls[1]
        assert len({key for key, _digest in storage.target_put_calls}) == 1
        for artifact in result["artifacts"]:
            owned = container.repository.artifact(owner, artifact["id"])
            body = container.storage.get(owned["object_key"], owned["byte_size"])
            assert hashlib.sha256(body).hexdigest() == owned["sha256"]

    asyncio.run(scenario())


@pytest.mark.parametrize("storage_backend", ["local", "s3-loopback"])
def test_attachment_storage_disconnect_retries_before_dispatch_and_never_resends(
    container, request, counted_google, storage_backend, record_property,
):
    import hashlib
    import threading

    from action_samples import connected, enable_actions
    from services.coworker.action_schemas import ActionPrepare
    from transaction_process_harness import LoopbackAttachmentRead, LoopbackGoogleTransport

    async def scenario():
        enable_actions(container)
        container.actions.provider.transport = LoopbackGoogleTransport(counted_google.origin)
        settings = replace(container.settings, action_attachments_enabled=True)
        settings.validate()
        container.settings = settings
        container.repository.settings = settings
        container.actions.repo.settings = settings

        owner = account(container)
        task = new_task(container, owner)
        body = b"approved attachment bytes"
        key = f"{owner}/outputs/{task['id']}/approved.txt"
        container.storage.put(key, body, "text/plain")
        container.repository.complete(task["id"], [{
            "filename": "approved.txt",
            "content_type": "text/plain",
            "object_key": key,
            "byte_size": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
        }])
        artifact = container.repository.get_task(owner, task["id"])["artifacts"][0]
        connection = connected(container.actions.repo, owner, "email")
        action_request = ActionPrepare.model_validate({
            "connection_id": connection["id"],
            "attachment_ids": [artifact["id"]],
            "payload": {
                "kind": "email_send_with_attachments",
                "to": ["recipient@example.org"],
                "cc": [],
                "bcc": [],
                "subject": "Approved attachment",
                "body": "Please review the attached Shuddho artifact.",
            },
        })
        prepared = container.actions.repo.prepare(owner, action_request, "s3-attachment-recovery")
        approved = container.actions.repo.approve(owner, prepared["id"], prepared["preview_hash"])
        delegate = container.storage

        class FaultingReadStore:
            def __init__(self, wrapped):
                self.wrapped = wrapped
                self.calls = 0
                self.retry_entered = threading.Event()
                self.release = threading.Event()

            def get(self, object_key, max_bytes):
                self.calls += 1
                if self.calls == 1:
                    raise OSError("simulated object-store attachment read disconnect")
                if self.calls == 2:
                    self.retry_entered.set()
                    if not self.release.wait(20):
                        raise TimeoutError("test did not release the attachment read retry")
                return self.wrapped.get(object_key, max_bytes)

            def __getattr__(self, name):
                return getattr(self.wrapped, name)

        if storage_backend == "s3-loopback":
            observed = LoopbackAttachmentRead(replace(settings, storage_bucket="synthetic-attachments"), key, body)
            request.addfinalizer(observed.close)
            storage = observed.store
        else:
            observed = storage = FaultingReadStore(delegate)
        container.actions.storage = storage

        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with make_worker(env, DocumentRunner(container, FakeModel())):
                await dispatch_tick(container, env.client)
                handle = env.client.get_workflow_handle("shuddho-action-" + approved["id"])
                async with env.time_skipping_unlocked():
                    try:
                        assert await asyncio.wait_for(
                            asyncio.to_thread(observed.retry_entered.wait, 20), 30
                        )
                        # The approved action must not be claimed before reading storage.
                        assert container.actions.repo.get(owner, approved["id"])["state"] == "queued"
                        assert counted_google.counts() == (0, 0, [])
                    finally:
                        observed.release.set()
                    await asyncio.wait_for(handle.result(), 30)

        result = container.actions.repo.get(owner, approved["id"])
        assert result["state"] == "succeeded"
        assert observed.calls == 2
        assert counted_google.counts() == (1, 1, [approved["id"]])
        # Replaying an already-confirmed action cannot send the email again.
        await container.actions.execute(approved["id"])
        assert counted_google.counts() == (1, 1, [approved["id"]])
        record_property("evidence_level", "local_synthetic_attachment_action")
        record_property("storage_backend", storage_backend)
        record_property("storage_read_count", observed.calls)
        record_property("pre_recovery_dispatch_count", 0)
        record_property("pre_recovery_mutation_count", 0)
        dispatches, mutations, _ = counted_google.counts()
        record_property("provider_dispatch_count", dispatches)
        record_property("provider_mutation_count", mutations)

    asyncio.run(scenario())

def test_day7_real_temporal_schedule_triggers_once_and_pauses(automation_client, automation_container):
    """Real Temporal schedule API; explicit trigger is not a naturally elapsed day."""
    from datetime import datetime
    from services.coworker.automation_scheduler import AutomationScheduleReconciler, schedule_id
    from services.coworker.worker import AutomationActivities
    from services.coworker.workflow import AutomationOccurrenceWorkflow
    from test_automations import _enable_briefings, briefing_automation_payload, create_project_document_goal

    client, headers = automation_client
    auth = headers()
    _enable_briefings(automation_container)
    goal, _project_id, _document_id, _version_id = create_project_document_goal(
        client, auth, automation_container, key="day7-temporal-goal",
    )
    body = briefing_automation_payload(goal)
    body["quiet_hours"] = {"start": "22:00", "end": "07:00"}
    created = client.post("/api/v1/automations", headers=auth | {"Idempotency-Key": "day7-temporal-automation"}, json=body)
    assert created.status_code == 201
    automation = created.json()

    async def scenario():
        # Time-skipping Temporal does not implement the CreateSchedule RPC.
        async with await WorkflowEnvironment.start_local() as env:
            reconciler = AutomationScheduleReconciler(env.client, automation_container.settings.task_queue)
            handle = env.client.get_schedule_handle(schedule_id(automation["id"]))
            async with Worker(
                env.client, task_queue=automation_container.settings.task_queue,
                workflows=[AutomationOccurrenceWorkflow],
                activities=[AutomationActivities(automation_container.automations).accept],
            ):
                assert await reconciler.apply(automation)
                current = await handle.describe()
                assert current.schedule.spec.time_zone_name == "Asia/Dhaka"
                assert current.schedule.policy.catchup_window == timedelta(hours=1)
                assert not current.schedule.state.paused
                await handle.trigger()
                for _ in range(100):
                    result = client.get(f'/api/v1/automations/{automation["id"]}/history', headers=auth)
                    assert result.status_code == 200
                    observed = result.json()["history"]
                    assert len(observed) <= 1
                    if observed and observed[0]["occurrence_state"] != "accepting":
                        break
                    await asyncio.sleep(0.1)
                assert len(observed) == 1
                assert observed[0]["occurrence_state"] == "accepted"
                assert observed[0]["run_id"]
                due = datetime.fromisoformat(observed[0]["due_at"].replace("Z", "+00:00"))
                replay = automation_container.automations.accept_occurrence(automation["id"], 1, due)
                assert replay["replayed"] and replay["run_id"] == observed[0]["run_id"]

            paused = client.post(f'/api/v1/automations/{automation["id"]}/pause',
                                 headers=auth, json={"expected_revision": 1})
            assert paused.status_code == 200 and paused.json()["state"] == "paused"
            assert not await reconciler.apply(paused.json())
            assert (await handle.describe()).schedule.state.paused
            later = automation_container.automations.accept_occurrence(automation["id"], 1, due + timedelta(minutes=1))
            assert later["state"] == "skipped" and later["run_id"] is None
            assert len(client.get(f'/api/v1/automations/{automation["id"]}/history',
                                  headers=auth).json()["history"]) == 2

    asyncio.run(scenario())
