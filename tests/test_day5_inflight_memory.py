"""Day 5: reject uncommitted planner output after selected memory changes.

These tests use synthetic local identities and a fixed, non-billed planner.
They do not claim operated staging or live model quality evidence.
"""
import asyncio

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("temporalio")

from sqlalchemy import select

from test_conversation_dispatch import container, message
from test_conversation_task_briefs import seeded, pin
from test_coworker import FakeModel, signed_client
from services.coworker.agent_runtime import AgentRuntime
from services.coworker.agent_schemas import AgentV3Decision
from services.coworker.conversation_task_briefs import ConversationTaskBriefService
from services.coworker.errors import CoworkerError
from services.coworker.memory_schemas import MemoryFactUpdate
from services.coworker.models import AgentDecision, ToolInvocation
from services.coworker.runner import DocumentRunner
from services.coworker.task_brief_schemas import TaskBrief


@pytest.mark.parametrize("change", ["corrected", "deleted"])
def test_corrected_or_deleted_pin_during_planner_inference_rejects_new_decision(container, change):
    alice, _, conversation, conversations, dispatch, selected, unselected, _ = seeded(container)
    item = message(conversations, alice, conversation, "Create a customer report for the project release.")
    brief = TaskBrief(objective=item["text"], deliverables=["A customer report"])
    selection = [pin(selected)]
    preview = ConversationTaskBriefService(dispatch.sessions, dispatch.settings).validate(
        alice, conversation["id"], item["id"], expected_sequence=1,
        brief=brief, memory_pins=selection,
    )
    admitted, created = dispatch.dispatch(
        alice, conversation["id"], item["id"], expected_sequence=1,
        reviewed_brief=brief, expected_digest=preview["canonical_digest"],
        memory_pins=selection,
    )
    assert created

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        class DelayedPlanner:
            async def decide(self, _goal, _tools, _observations, **kwargs):
                context = kwargs["dependencies"]["context"]
                assert context["memory_provenance"] == [
                    {"id": selected["id"], "version": selected["version"]}
                ]
                assert "BLUE PARROT" not in str(context)
                entered.set()
                await release.wait()
                return AgentV3Decision(
                    decision="wait", wait_seconds=1,
                ), 24, 1, {
                    "model": "fixed-synthetic-planner",
                    "prompt_sha256": "a" * 64,
                    "tool_schema_sha256": "b" * 64,
                }

        runtime = AgentRuntime(container, DocumentRunner(container, FakeModel()), planner=DelayedPlanner())
        pending = asyncio.create_task(runtime.decide_v3(admitted["run_id"]))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            if change == "corrected":
                corrected = container.memory.update(
                    alice, selected["id"],
                    MemoryFactUpdate(
                        expected_version=selected["version"],
                        value="The corrected customer report must be in Bangla.",
                    ),
                )
                assert corrected["version"] == selected["version"] + 1
            else:
                assert container.memory.delete(alice, selected["id"])["deleted"] is True
            release.set()
            with pytest.raises(CoworkerError) as denied:
                await pending
            assert denied.value.code == "memory_pins_changed"
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    asyncio.run(scenario())
    with dispatch.sessions() as db:
        assert db.scalars(select(AgentDecision).where(
            AgentDecision.run_id == admitted["run_id"],
        )).all() == []
        assert db.scalars(select(ToolInvocation).where(
            ToolInvocation.run_id == admitted["run_id"],
        )).all() == []


def test_persisted_v3_decision_replays_after_pin_correction_but_new_call_fails(container):
    """An already-committed decision retains historical replay; new output does not."""
    alice, _, conversation, conversations, dispatch, selected, _, _ = seeded(container)
    item = message(conversations, alice, conversation, "Create a customer report for the project release.")
    admitted, _ = dispatch.dispatch(
        alice, conversation["id"], item["id"], expected_sequence=1,
        memory_pins=[pin(selected)],
    )
    decision = AgentV3Decision(decision="wait", wait_seconds=1)
    receipt = {
        "planner_call": 1,
        "model": "fixed-synthetic-planner",
        "prompt_sha256": "a" * 64,
        "tool_schema_sha256": "b" * 64,
        "observation_count": 0,
        "total_tokens": 24,
        "cost_microusd": None,
    }
    container.agent.record_v3_decision(admitted["run_id"], decision, **receipt)
    corrected = container.memory.update(
        alice, selected["id"],
        MemoryFactUpdate(expected_version=1, value="Use Bangla for this customer report."),
    )
    assert corrected["version"] == 2
    # Historical result must not be invalidated by a later correction.
    container.agent.record_v3_decision(admitted["run_id"], decision, **receipt)
    with pytest.raises(CoworkerError) as denied:
        container.agent.record_v3_decision(
            admitted["run_id"], decision, **(receipt | {"planner_call": 2}),
        )
    assert denied.value.code == "memory_pins_changed"
    with dispatch.sessions() as db:
        decisions = db.scalars(select(AgentDecision).where(
            AgentDecision.run_id == admitted["run_id"],
        )).all()
    assert len(decisions) == 1 and decisions[0].planner_call == 1


def test_three_arm_fixed_input_synthetic_output_scoring_and_owner_denial(container, record_property):
    """Exercise preview/dispatch/worker context through three held-constant arms.

    The renderer below is a NON-LLM deterministic probe. Its outputs demonstrate
    context propagation, not staged model quality or a successful golden run.
    """
    import hashlib
    from services.coworker.conversation_schemas import ConversationCreate, MessageCreate
    from services.coworker.memory_schemas import MemoryFactCreate
    from services.coworker.models import AgentRun, Workspace

    alice, bob, comparison_conversation, conversations, dispatch, unselected_a, unselected_b, foreign = seeded(container)
    chosen = container.memory.create(
        alice, MemoryFactCreate(
            namespace="project", key="release_tag",
            value="Approved release tag: GREEN HARBOR.",
        ),
    )
    fixed_prompt = "Create a customer report for twelve verified project release checks."
    fixed_source = "Twelve synthetic project checks passed verification."
    fixed_brief = TaskBrief(objective=fixed_prompt, deliverables=["A customer report"])
    fixed_model = "deterministic-non-llm-output-probe-v1"
    fixed_budget = dispatch.settings.max_agent_context_bytes
    selected_service = ConversationTaskBriefService(dispatch.sessions, dispatch.settings)
    comparison_message = message(conversations, alice, comparison_conversation, fixed_prompt)

    with dispatch.sessions() as db:
        a_workspace = db.scalar(select(Workspace.id).where(Workspace.owner_id == alice))
        b_workspace = db.scalar(select(Workspace.id).where(Workspace.owner_id == bob))
        assert a_workspace is not None and b_workspace is not None and a_workspace != b_workspace

    def render(context):
        # The only varying input is the validated pinned fact content.
        tags = [
            fact["value"].removeprefix("Approved release tag: ").rstrip(".")
            for fact in context["explicit_memory"]
            if fact["key"] == "release_tag"
        ]
        assert len(tags) <= 1
        return f"Verified customer release: {fixed_source}" + (
            f" Tag: {tags[0]}." if tags else ""
        )

    class FixedProbePlanner:
        async def decide(self, goal, _tools, _observations, *, dependencies, **kwargs):
            # Witness the actual bounded runtime→planner call, not merely the
            # contents of the database. Only synthetic data stays in this test.
            assert goal == fixed_prompt
            self.context = dependencies["context"]
            self.output = render(self.context)
            return AgentV3Decision(decision="wait", wait_seconds=1), 24, 1, {
                "model": fixed_model,
                "prompt_sha256": "a" * 64,
                "tool_schema_sha256": "b" * 64,
            }

    outcomes = []
    comparison_digests = []
    for arm, selected_version, required_tag in (
        ("without_memory", None, "GREEN HARBOR"),
        ("selected_v1", 1, "GREEN HARBOR"),
        ("corrected_v2", 2, "GOLDEN KITE"),
    ):
        if arm == "corrected_v2":
            corrected = container.memory.update(
                alice, chosen["id"],
                MemoryFactUpdate(
                    expected_version=1,
                    value="Approved release tag: GOLDEN KITE.",
                ),
            )
            assert corrected["version"] == 2
        pins = [] if selected_version is None else [
            pin(chosen if selected_version == 1 else corrected)
        ]
        # Hold conversation, message, brief and sequence constant; distinct
        # digests must be due to the selection/version, not distinct run IDs.
        comparison = selected_service.validate(
            alice, comparison_conversation["id"], comparison_message["id"],
            expected_sequence=1, brief=fixed_brief, memory_pins=pins,
        )
        comparison_digests.append(comparison["canonical_digest"])
        conversation, _ = conversations.create(
            alice, ConversationCreate(title="Synthetic Day 5 arm"),
            f"day5-golden-{arm}",
        )
        item, _ = conversations.append_message(
            alice, conversation["id"],
            MessageCreate(text=fixed_prompt, client_request_key=f"day5-message-{arm}"),
        )
        preview = selected_service.validate(
            alice, conversation["id"], item["id"], expected_sequence=1,
            brief=fixed_brief, memory_pins=pins,
        )
        normalized_pins = [value.model_dump(mode="json") for value in pins]
        assert preview["memory_pins"] == normalized_pins
        accepted, created = dispatch.dispatch(
            alice, conversation["id"], item["id"], expected_sequence=1,
            reviewed_brief=fixed_brief, expected_digest=preview["canonical_digest"],
            memory_pins=pins,
        )
        assert created
        witness = FixedProbePlanner()
        runtime = AgentRuntime(container, DocumentRunner(container, FakeModel()), planner=witness)
        decision = asyncio.run(runtime.decide_v3(accepted["run_id"]))
        assert decision == {"decision": "wait", "wait_seconds": 1}
        context = witness.context
        with dispatch.sessions() as db:
            run = db.get(AgentRun, accepted["run_id"])
            assert run.memory_namespaces == []
            assert run.project_context["memory_pins"] == normalized_pins
            assert run.reviewed_brief["canonical_digest"] == preview["canonical_digest"]
        assert context["memory_provenance"] == (
            [{"id": chosen["id"], "version": selected_version}] if selected_version else []
        )
        assert "BLUE PARROT" not in str(context)
        assert unselected_a["value"] not in str(context)
        assert unselected_b["value"] not in str(context)
        assert foreign["value"] not in str(context)
        # B uses the real owner-scoped read method, rather than an admin SQL query.
        with pytest.raises(CoworkerError) as denied:
            container.context.for_run(bob, accepted["run_id"])
        assert denied.value.status_code == 404
        assert chosen["value"] not in str(denied.value)
        assert chosen["id"] not in {fact["id"] for fact in container.memory.list(bob)}

        output = witness.output
        score = int(required_tag in output)
        digest = hashlib.sha256(output.encode("utf-8")).hexdigest()
        record_property(f"{arm}_output_sha256", digest)
        record_property(f"{arm}_score", score)
        outcomes.append((arm, output, score))
        container.agent.cancel(alice, accepted["run_id"])
        assert dispatch.settings.max_agent_context_bytes == fixed_budget

    assert fixed_model == "deterministic-non-llm-output-probe-v1"
    assert len(set(comparison_digests)) == 3
    assert [result[2] for result in outcomes] == [0, 1, 1]
    assert "GREEN HARBOR" not in outcomes[0][1]
    assert "GOLDEN KITE" in outcomes[2][1] and "GREEN HARBOR" not in outcomes[2][1]


def _selected_memory_child_task(container):
    from services.coworker.schemas import TaskCreate

    alice, _, conversation, conversations, dispatch, selected, _, _ = seeded(container)
    item = message(conversations, alice, conversation, "Create a customer report for the project release.")
    admitted, _ = dispatch.dispatch(
        alice, conversation["id"], item["id"], expected_sequence=1,
        memory_pins=[pin(selected)],
    )
    task, _ = container.repository.create_task(
        alice, TaskCreate(
            instruction="Prepare a customer report and draft email.",
            notes="The team completed 12 reviews.", output_language="en",
        ), "day5-pinned-child-task", agent_run_id=admitted["run_id"],
    )
    return alice, selected, task


@pytest.mark.parametrize("change", ["corrected", "deleted"])
def test_child_draft_rejects_memory_revoked_during_inference(container, change):
    alice, selected, task = _selected_memory_child_task(container)

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        class DelayedModel(FakeModel):
            def messages(self, task, sources):
                assert [entry["key"] for entry in task["memory"]] == [selected["key"]]
                return super().messages(task, sources)

            async def generate(self, *args):
                entered.set()
                await release.wait()
                return await super().generate(*args)

        runner = DocumentRunner(container, DelayedModel())
        pending = asyncio.create_task(runner.run_for_test(task["id"]))
        try:
            await asyncio.wait_for(entered.wait(), timeout=10)
            if change == "corrected":
                container.memory.update(
                    alice, selected["id"], MemoryFactUpdate(
                        expected_version=selected["version"], value="Use Bangla instead.",
                    ),
                )
            else:
                container.memory.delete(alice, selected["id"])
            release.set()
            with pytest.raises(CoworkerError) as denied:
                await pending
            assert denied.value.code == "memory_pins_changed"
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    asyncio.run(scenario())
    assert container.repository.step(task["id"], "draft") is None
    assert container.repository.step(task["id"], "export") is None
    result = container.repository.get_task(alice, task["id"])
    assert result["state"] == "failed" and result["draft"] is None
    assert result["artifacts"] == []
    assert result["usage"]["model_attempts"] == 1


def test_child_publication_revalidates_memory_after_export_checkpoint(container):
    alice, selected, task = _selected_memory_child_task(container)
    runner = DocumentRunner(container, FakeModel())

    async def scenario():
        for phase in ("extract", "draft", "export"):
            await runner.phase(task["id"], phase)
        saved = container.repository.step(task["id"], "export")
        assert saved and len(saved["artifacts"]) == 4
        # Revoke after the draft and private object writes have committed.
        # Invoke the trusted completion method directly to exercise its final
        # persistence transaction independently of the phase-entry check.
        container.memory.delete(alice, selected["id"])
        with pytest.raises(CoworkerError) as denied:
            await runner.complete(container.repository.worker_task(task["id"], check_live=False))
        assert denied.value.code == "memory_pins_changed"

    asyncio.run(scenario())
    result = container.repository.get_task(alice, task["id"])
    assert result["state"] not in {"completed", "needs_input"}
    assert result["artifacts"] == []


def _reviewed_report_run(container):
    alice, _, conversation, conversations, dispatch, selected, _, _ = seeded(container)
    item = message(conversations, alice, conversation, "Create a customer report for the project release.")
    brief = TaskBrief(objective=item["text"], deliverables=["A customer report"], output_language="en")
    selection = [pin(selected)]
    preview = ConversationTaskBriefService(dispatch.sessions, dispatch.settings).validate(
        alice, conversation["id"], item["id"], expected_sequence=1,
        brief=brief, memory_pins=selection,
    )
    options = dict(expected_sequence=1, reviewed_brief=brief,
                   expected_digest=preview["canonical_digest"], memory_pins=selection)
    admitted, created = dispatch.dispatch(alice, conversation["id"], item["id"], **options)
    assert created
    run_id = admitted["run_id"]
    ordinal = container.agent.append_v3_step(alice, run_id, "report.create", brief.objective)
    return alice, selected, run_id, ordinal, (dispatch, conversation["id"], item["id"], options)


def _correct_selected_memory(container, owner, selected):
    updated = container.memory.update(owner, selected["id"], MemoryFactUpdate(
        expected_version=selected["version"], value="Use Bangla for the customer report.",
    ))
    assert updated["version"] == selected["version"] + 1


def test_corrected_pin_blocks_new_tool_invocation_after_planning(container):
    """A committed step is not permission to start new work after pin correction."""
    from temporalio.exceptions import ApplicationError
    from temporalio.testing import ActivityEnvironment
    from services.coworker.models import Task
    from services.coworker.worker import AgentActivities

    alice, selected, run_id, ordinal, _ = _reviewed_report_run(container)
    _correct_selected_memory(container, alice, selected)
    checkpoints = container.agent.checkpoints(alice, run_id)
    runtime = AgentRuntime(container, DocumentRunner(container, FakeModel()))
    with pytest.raises(ApplicationError) as denied:
        asyncio.run(ActivityEnvironment().run(
            AgentActivities(runtime).step, {"run_id": run_id, "ordinal": ordinal},
        ))
    assert denied.value.type == "memory_pins_changed" and denied.value.non_retryable
    assert container.agent.invocation_for_step(run_id, ordinal)["state"] == "prepared"
    assert checkpoints == container.agent.checkpoints(alice, run_id)
    with container.repository.sessions() as db:
        assert db.scalars(select(Task).where(Task.agent_run_id == run_id)).all() == []
    assert container.agent.cancel(alice, run_id)["state"] == "cancelled"


def test_corrected_pin_blocks_new_tool_receipt_after_child_output(container):
    """A publication completed before correction does not authorize a new stale receipt."""
    from services.coworker.models import ToolReceipt

    alice, selected, run_id, ordinal, _ = _reviewed_report_run(container)

    class CorrectAfterPublication(DocumentRunner):
        async def phase(self, task_id, phase):
            result = await super().phase(task_id, phase)
            if phase == "complete":
                assert container.repository.get_task(alice, task_id)["state"] == "completed"
                _correct_selected_memory(container, alice, selected)
            return result

    runtime = AgentRuntime(container, CorrectAfterPublication(container, FakeModel()))
    with pytest.raises(CoworkerError) as denied:
        asyncio.run(runtime.execute_step(run_id, ordinal))
    assert denied.value.code == "memory_pins_changed"
    with container.repository.sessions() as db:
        assert db.scalars(select(ToolReceipt).where(ToolReceipt.run_id == run_id)).all() == []
    assert container.agent.invocation_for_step(run_id, ordinal)["state"] == "running"
    # Failure settlement must remain possible after revocation. The child was
    # independently completed before the correction and is historical output;
    # do not destroy or rewrite that private result merely because the parent
    # can no longer publish a fresh observation from it.
    child = container.agent.step_resource(run_id, ordinal)
    runtime.fail(run_id, denied.value.code, denied.value.message)
    assert container.agent.get(alice, run_id)["state"] == "failed"
    assert container.repository.get_task(alice, child["resource_id"])["state"] == "completed"


def test_corrected_pin_blocks_new_run_finalization_after_receipt(container):
    alice, selected, run_id, ordinal, _ = _reviewed_report_run(container)
    runtime = AgentRuntime(container, DocumentRunner(container, FakeModel()))
    assert asyncio.run(runtime.execute_step(run_id, ordinal))["status"] == "completed"
    assert container.agent.v3_can_complete(run_id)
    _correct_selected_memory(container, alice, selected)
    checkpoints = container.agent.checkpoints(alice, run_id)
    with pytest.raises(CoworkerError) as denied:
        runtime.complete(run_id)
    assert denied.value.code == "memory_pins_changed"
    assert container.agent.get(alice, run_id)["state"] == "running"
    assert checkpoints == container.agent.checkpoints(alice, run_id)


def test_historical_completed_selected_memory_run_replay_adds_no_outbox_effect(container):
    from services.coworker.models import AgentOutbox

    alice, selected, run_id, ordinal, replay = _reviewed_report_run(container)
    dispatch, conversation_id, message_id, options = replay
    runtime = AgentRuntime(container, DocumentRunner(container, FakeModel()))
    assert asyncio.run(runtime.execute_step(run_id, ordinal))["status"] == "completed"
    runtime.complete(run_id)
    checkpoints = container.agent.checkpoints(alice, run_id)
    container.agent.delivered(run_id)
    _correct_selected_memory(container, alice, selected)
    # This replay consumes no current memory contents and claims no new work.
    accepted, created = dispatch.dispatch(alice, conversation_id, message_id, **options)
    assert not created and accepted["run_id"] == run_id and accepted["state"] == "completed"
    runtime.complete(run_id)
    assert checkpoints == container.agent.checkpoints(alice, run_id)
    with container.repository.sessions() as db:
        outboxes = db.scalars(select(AgentOutbox)).all()
        assert len(outboxes) == 1 and outboxes[0].run_id == run_id and outboxes[0].delivered


def test_selected_memory_and_private_output_isolation_in_both_owner_directions(container, signed_client):
    """Each owner's local run produces its own private artifacts; neither can read the other's."""
    import hashlib
    from services.coworker.conversation_schemas import ConversationCreate

    alice, bob, a_conversation, conversations, dispatch, selected, _, foreign = seeded(container)
    b_conversation, _ = conversations.create(
        bob, ConversationCreate(title="Other owner's report"), "day5-other-owner-conversation",
    )
    client, headers = signed_client
    records = []
    for actor, conversation, fact, subject in (
        (alice, a_conversation, selected, "day5-owner"),
        (bob, b_conversation, foreign, "day5-foreign-owner"),
    ):
        item = message(conversations, actor, conversation,
                       "Create a customer report for the project release.")
        admitted, _ = dispatch.dispatch(actor, conversation["id"], item["id"],
                                        expected_sequence=1, memory_pins=[pin(fact)], output_language="en")
        run_id = admitted["run_id"]
        ordinal = container.agent.append_v3_step(actor, run_id, "report.create", item["text"])
        runtime = AgentRuntime(container, DocumentRunner(container, FakeModel()))
        assert asyncio.run(runtime.execute_step(run_id, ordinal))["status"] == "completed"
        runtime.complete(run_id)
        result = container.agent.step_resource(run_id, ordinal)
        assert result["resource_type"] == "task"
        task = container.repository.get_task(actor, result["resource_id"])
        assert task["state"] == "completed" and task["artifacts"]
        assert container.memory.context_for_run(actor, run_id)["provenance"] == [
            {"id": fact["id"], "version": fact["version"]},
        ]
        records.append((actor, run_id, task, fact, subject))

    for record, outsider in zip(records, reversed(records), strict=True):
        actor, run_id, task, fact, subject = record
        other_owner, _, _, _, other_subject = outsider
        assert fact["id"] not in {item["id"] for item in container.memory.list(other_owner)}
        for lookup in (
            lambda: container.context.for_run(other_owner, run_id),
            lambda: container.agent.get(other_owner, run_id),
            lambda: container.repository.get_task(other_owner, task["id"]),
        ):
            with pytest.raises(CoworkerError) as denied:
                lookup()
            assert denied.value.status_code == 404
        for artifact in task["artifacts"]:
            path = f'/api/v1/artifacts/{artifact["id"]}'
            response = client.get(path + "/download", headers=headers(subject))
            assert response.status_code == 200
            assert response.json()["content_path"] == path + "/content"
            downloaded = client.get(path + "/content", headers=headers(subject))
            assert downloaded.status_code == 200
            data = downloaded.content
            assert hashlib.sha256(data).hexdigest() == artifact["sha256"]
            assert len(data) == artifact["byte_size"] > 0
            assert client.get(path + "/download", headers=headers(other_subject)).status_code == 404
            assert client.get(path + "/content", headers=headers(other_subject)).status_code == 404


def test_corrected_pin_blocks_child_admission_after_invocation_claim(container):
    """A correction between claiming a tool and admitting its child cannot consume task quota."""
    from services.coworker.models import DailyUsage, Outbox, Task
    from services.coworker.schemas import TaskCreate

    alice, selected, run_id, ordinal, _ = _reviewed_report_run(container)
    container.agent.begin_invocation(run_id, ordinal)
    invocation = container.agent.invocation_for_step(run_id, ordinal)
    with container.repository.sessions() as db:
        before = sum(row.task_count for row in db.scalars(select(DailyUsage)).all())
    _correct_selected_memory(container, alice, selected)
    with pytest.raises(CoworkerError) as denied:
        container.repository.create_task(
            alice, TaskCreate(instruction="Create a customer report for the project release.",
                              notes="Report notes from admitted goal", output_language="en"),
            f"agent:{run_id}:{ordinal}", enqueue=False,
            agent_run_id=run_id, agent_step_id=invocation["step_id"],
        )
    assert denied.value.code == "memory_pins_changed"
    with container.repository.sessions() as db:
        assert db.scalars(select(Task).where(Task.agent_run_id == run_id)).all() == []
        assert db.scalars(select(Outbox)).all() == []
        assert sum(row.task_count for row in db.scalars(select(DailyUsage)).all()) == before


def test_source_revocation_does_not_prevent_agent_failure_settlement(container):
    from test_conversation_dispatch import _v3_selected_source_run
    from services.coworker.worker import AgentActivities

    alice, run_id, upload, _ = _v3_selected_source_run(container)
    container.repository.delete_document(alice, upload["id"])
    with pytest.raises(CoworkerError) as denied:
        container.agent.worker_run(run_id)
    assert denied.value.code == "context_sources_changed"
    runtime = AgentRuntime(container, DocumentRunner(container, FakeModel()))
    asyncio.run(AgentActivities(runtime).failed({
        "run_id": run_id, "code": denied.value.code, "message": denied.value.message,
    }))
    saved = container.agent.get(alice, run_id)
    assert saved["state"] == "failed" and saved["error_code"] == "context_sources_changed"


def test_legacy_conversation_source_revocation_blocks_new_tool_invocation(container):
    """Document pins predate explicit memory pins and still need a fresh use check."""
    from test_conversation_dispatch import _v3_selected_source_run
    from services.coworker.models import AgentRun

    alice, run_id, upload, msg = _v3_selected_source_run(container)
    with container.repository.sessions() as db:
        run = db.get(AgentRun, run_id)
        assert "memory_pins" not in (run.project_context or {})
    ordinal = container.agent.append_v3_step(alice, run_id, "report.create", msg["text"])
    container.repository.delete_document(alice, upload["id"])
    with pytest.raises(CoworkerError) as denied:
        container.agent.begin_invocation(run_id, ordinal)
    assert denied.value.code == "context_sources_changed"
    assert container.agent.invocation_for_step(run_id, ordinal)["state"] == "prepared"


def _selected_memory_research_task(container):
    """Build a local, explicitly granted reviewed research child with exact selected memory."""
    from dataclasses import replace
    from test_cw11_registry import REV_A, publish, worker
    from services.coworker.models import AgentRun
    from services.coworker.reviewed_skill_registry import REVIEWED_RESEARCH_SKILL
    from services.coworker.schemas import TaskCreate, ResearchOptions

    alice, _, conversation, conversations, dispatch, selected, _, _ = seeded(container)
    settings = replace(dispatch.settings, source_revision=REV_A, research_services_enabled=True,
                       agent_reviewed_research_skill_enabled=True)
    container.settings = container.repository.settings = container.agent.settings = dispatch.settings = settings
    worker(container, REV_A)
    publication = "day5_synthetic_research_v1"
    publish(container, publication)
    container.repository.select_reviewed_skill(
        REVIEWED_RESEARCH_SKILL, publication, actor_reference="day5-test-operator",
        reason="Local research boundary regression fixture", worker_source_revision=REV_A,
    )
    msg = message(conversations, alice, conversation, "Research public project release evidence.")
    admitted, _ = dispatch.dispatch(alice, conversation["id"], msg["id"], expected_sequence=1,
                                    memory_pins=[pin(selected)], output_language="en")
    run_id = admitted["run_id"]
    # Conversation dispatch currently has no reviewed-research grant. Simulate
    # the explicit server-owned grant required by CW11, not a public bypass.
    with container.repository.sessions.begin() as db:
        db.get(AgentRun, run_id).tool_allowlist = ["research.search"]
    ordinal = container.agent.append_v3_step(alice, run_id, "research.search", msg["text"])
    container.agent.begin_invocation(run_id, ordinal)
    invocation = container.agent.invocation_for_step(run_id, ordinal)
    args = invocation["arguments"]
    task, created = container.repository.create_task(
        alice, TaskCreate(skill_id="research", instruction=args["instruction"], notes=args["notes"],
                          document_ids=args["document_ids"], output_language=args["output_language"],
                          research=ResearchOptions(query=args["query"], time_range=args["time_range"])),
        f"agent:{run_id}:{ordinal}", enqueue=False,
        agent_run_id=run_id, agent_step_id=invocation["step_id"],
    )
    assert created and container.repository.step(task["id"], "search_attempt") is None
    return alice, selected, task


@pytest.mark.parametrize("change", ["unchanged", "corrected"])
def test_selected_memory_is_rechecked_at_research_reservation(container, change):
    """A locally granted research child cannot reserve a fresh paid call after correction."""
    from services.coworker.models import AuditEvent

    alice, selected, task = _selected_memory_research_task(container)
    if change == "corrected":
        _correct_selected_memory(container, alice, selected)
        with pytest.raises(CoworkerError) as denied:
            container.repository.reserve_search(task["id"])
        assert denied.value.code == "memory_pins_changed"
        assert container.repository.step(task["id"], "search_attempt") is None
    else:
        container.repository.reserve_search(task["id"])
        assert container.repository.step(task["id"], "search_attempt")["state"] == "reserved"
        # Settlement remains possible for a legitimately reserved operation.
        _correct_selected_memory(container, alice, selected)
        container.repository.settle_search(task["id"], "completed", 1)
        assert container.repository.step(task["id"], "search_attempt")["actual_credits"] == 1
    with container.repository.sessions() as db:
        reservations = db.scalars(select(AuditEvent).where(
            AuditEvent.resource_id == task["id"], AuditEvent.action == "search_budget_reserved",
        )).all()
        assert len(reservations) == (0 if change == "corrected" else 1)


@pytest.mark.parametrize("change_at", ["after_reservation", "during_provider", "after_checkpoint"])
def test_selected_memory_research_dispatch_and_checkpoint_fences(container, monkeypatch, change_at):
    """Do not dispatch on stale pins; preserve real settlement and historical replay."""
    from research_samples import SimulatedResearch

    alice, selected, task = _selected_memory_research_task(container)
    task_id = task["id"]
    search = SimulatedResearch(container.settings)
    runner = DocumentRunner(container, FakeModel(), research=search)
    if change_at == "after_reservation":
        reserve = container.repository.reserve_search

        def reserve_then_correct(task_id):
            reserve(task_id)
            _correct_selected_memory(container, alice, selected)

        monkeypatch.setattr(container.repository, "reserve_search", reserve_then_correct)
    elif change_at == "during_provider":
        retrieve = search.retrieve

        async def retrieve_then_correct(options):
            result = await retrieve(options)  # Only httpx.MockTransport is used.
            await asyncio.to_thread(_correct_selected_memory, container, alice, selected)
            return result

        monkeypatch.setattr(search, "retrieve", retrieve_then_correct)

    if change_at == "after_checkpoint":
        asyncio.run(runner.phase(task_id, "research"))
        historical = container.repository.step(task_id, "research")
        assert historical is not None and search.calls == 1
        settlement = container.repository.step(task_id, "search_attempt")
        _correct_selected_memory(container, alice, selected)
        asyncio.run(runner.phase(task_id, "research"))
        assert search.calls == 1
        assert container.repository.step(task_id, "research") == historical
        assert container.repository.step(task_id, "search_attempt") == settlement
    else:
        with pytest.raises(CoworkerError) as denied:
            asyncio.run(runner.phase(task_id, "research"))
        assert denied.value.code == "memory_pins_changed"
        assert container.repository.step(task_id, "research") is None
        settlement = container.repository.step(task_id, "search_attempt")
        if change_at == "after_reservation":
            assert search.calls == 0
            assert settlement["state"] == "failed"
            assert settlement["actual_credits"] == settlement["accounted_credits"] == 0
        else:
            assert search.calls == 1
            assert settlement["state"] == "completed"
            assert settlement["actual_credits"] == settlement["accounted_credits"] == 1
        # No retry or new reservation after a reserved/settled search.
        with pytest.raises(CoworkerError) as denied:
            container.repository.reserve_search(task_id)
        assert denied.value.code == "search_outcome_unknown"
