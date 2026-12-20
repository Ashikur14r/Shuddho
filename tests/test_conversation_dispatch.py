"""CW-06 admission tests: one atomic ledger identity, no external mutation."""
from dataclasses import replace
import asyncio
import hashlib
from datetime import timedelta
import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("temporalio")

from sqlalchemy import select

from test_coworker import account, container, signed_client
from services.coworker.conversation_dispatch import ConversationDispatchService
from services.coworker.conversation_repository import ConversationRepository
from services.coworker.conversation_schemas import ConversationCreate, MessageCreate
from services.coworker.errors import CoworkerError
from services.coworker.models import AgentOutbox, AgentRun, ConversationMessage


def setup(container, *, key="cw06"):
    settings = replace(container.settings, conversations_enabled=True, agent_runtime_enabled=True, work_services_enabled=True)
    conversations = ConversationRepository(container.repository.sessions, settings)
    dispatch = ConversationDispatchService(container.repository.sessions, settings, container.agent)
    owner = account(container, key)
    conv, _ = conversations.create(owner, ConversationCreate(title="Reports"), f"{key}-conversation")
    return owner, conv, conversations, dispatch


def message(conversations, owner, conversation, text="Create a detailed report about quarterly sales"):
    value, _ = conversations.append_message(
        owner, conversation["id"], MessageCreate(text=text, client_request_key="message-one"),
    )
    return value


def test_no_implicit_dispatch_on_message_append(container):
    owner, conv, conversations, dispatch = setup(container)
    msg = message(conversations, owner, conv)
    assert msg["resource_links"] == []
    with dispatch.sessions() as db:
        assert db.scalars(select(AgentRun).where(AgentRun.owner_id == owner)).all() == []


def test_explicit_dispatch_is_atomic_and_idempotent(container):
    owner, conv, conversations, dispatch = setup(container)
    msg = message(conversations, owner, conv)
    first, created = dispatch.dispatch(owner, conv["id"], msg["id"], expected_sequence=1)
    assert created and first["replayed"] is False
    second, created = dispatch.dispatch(owner, conv["id"], msg["id"], expected_sequence=1)
    assert not created and second["run_id"] == first["run_id"]
    with dispatch.sessions() as db:
        rows = db.scalars(select(AgentRun).where(AgentRun.owner_id == owner)).all()
        assert len(rows) == 1
        assert rows[0].action_ids == []
        assert rows[0].connector_read_grant_ids == []
        assert db.get(AgentOutbox, rows[0].id) is not None
        saved = db.get(ConversationMessage, msg["id"])
        assert saved.resource_links == [{"resource_type": "agent_run", "resource_id": rows[0].id}]
    activity = dispatch.activity(owner, conv["id"])["items"]
    assert len(activity) == 1 and activity[0]["run_id"] == first["run_id"]


def test_dispatch_replay_rejects_changed_output_language(container):
    owner, conv, conversations, dispatch = setup(container, key="dispatch-language-binding")
    msg = message(conversations, owner, conv)
    first, _ = dispatch.dispatch(owner, conv["id"], msg["id"], expected_sequence=1, output_language="en")
    with pytest.raises(CoworkerError) as conflict:
        dispatch.dispatch(owner, conv["id"], msg["id"], expected_sequence=1, output_language="bn")
    assert conflict.value.code == "idempotency_conflict"
    replay, created = dispatch.dispatch(owner, conv["id"], msg["id"], expected_sequence=1, output_language="en")
    assert not created and replay["run_id"] == first["run_id"]
    with dispatch.sessions() as db:
        assert len(db.scalars(select(AgentRun).where(AgentRun.owner_id == owner)).all()) == 1
        assert db.get(AgentRun, first["run_id"]).output_language == "en"


def test_pending_goal_memory_cannot_outlive_its_erased_conversation(container):
    from services.coworker.agent_schemas import AgentMemoryProposal
    from test_context_memory import enable_pa04

    enable_pa04(container)
    owner, conv, conversations, dispatch = setup(container, key="erased-conversation-memory")
    msg = message(conversations, owner, conv)
    admitted, _ = dispatch.dispatch(owner, conv["id"], msg["id"], expected_sequence=1)
    _context, sources = container.context.planner_context(owner, admitted["run_id"])
    proposal = container.memory.propose_from_agent(owner, admitted["run_id"], AgentMemoryProposal(
        namespace="project", key="quarterly_report", value="Prepare quarterly sales reports.",
        language="en", source_ids=["goal"],
    ), sources)
    container.agent.cancel(owner, admitted["run_id"])
    conversations.delete(owner, conv["id"])
    with pytest.raises(CoworkerError) as denied:
        container.memory.accept_proposal(owner, proposal["id"])
    assert denied.value.code == "memory_proposal_source_invalidated"
    assert container.memory.list(owner) == []


def test_stale_message_revision_is_rejected_without_orphan_run(container):
    owner, conv, conversations, dispatch = setup(container)
    first = message(conversations, owner, conv)
    conversations.append_message(
        owner, conv["id"], MessageCreate(text="Second message", client_request_key="message-two"),
    )
    with pytest.raises(CoworkerError) as failure:
        dispatch.dispatch(owner, conv["id"], first["id"], expected_sequence=1)
    assert failure.value.code == "conversation_revision_conflict"
    with dispatch.sessions() as db:
        assert db.scalars(select(AgentRun).where(AgentRun.owner_id == owner)).all() == []


@pytest.mark.parametrize("text", ["Send this email now", "How are you?", "Pay this invoice"])
def test_unqualified_routes_do_not_create_agent_runs(container, text):
    owner, conv, conversations, dispatch = setup(container, key="route-" + str(len(text)))
    msg = message(conversations, owner, conv, text)
    with pytest.raises(CoworkerError) as denied:
        dispatch.dispatch(owner, conv["id"], msg["id"], expected_sequence=1)
    assert denied.value.code == "conversation_route_unavailable"
    with dispatch.sessions() as db:
        assert db.scalars(select(AgentRun).where(AgentRun.owner_id == owner)).all() == []


def test_owner_isolation_and_deleted_conversation(container):
    owner, conv, conversations, dispatch = setup(container)
    other = account(container, "foreign")
    msg = message(conversations, owner, conv)
    with pytest.raises(CoworkerError) as hidden:
        dispatch.dispatch(other, conv["id"], msg["id"], expected_sequence=1)
    assert hidden.value.code == "not_found"
    with pytest.raises(CoworkerError):
        dispatch.activity(other, conv["id"])
    conversations.delete(owner, conv["id"])
    with pytest.raises(CoworkerError):
        dispatch.dispatch(owner, conv["id"], msg["id"], expected_sequence=1)


def test_runtime_flags_stay_default_off(container):
    owner = account(container)
    service = ConversationDispatchService(container.repository.sessions, container.settings, container.agent)
    with pytest.raises(CoworkerError) as failure:
        service.dispatch(owner, "invalid", "invalid", expected_sequence=1)
    assert failure.value.code == "conversation_dispatch_unavailable"


def test_revision_checked_cancel_disarms_outbox_and_allows_deletion(container):
    owner, conv, conversations, dispatch = setup(container, key="cw06-cancel")
    msg = message(conversations, owner, conv)
    admitted, _ = dispatch.dispatch(owner, conv["id"], msg["id"], expected_sequence=1)
    before = dispatch.activity(owner, conv["id"])["items"][0]
    with pytest.raises(CoworkerError) as stale:
        dispatch.cancel(owner, conv["id"], msg["id"], expected_sequence=1,
                        expected_event_sequence=before["event_sequence"] + 1)
    assert stale.value.code == "agent_revision_conflict"
    with pytest.raises(CoworkerError) as active:
        conversations.delete(owner, conv["id"])
    assert active.value.code == "conversation_active_work"
    cancelled = dispatch.cancel(owner, conv["id"], msg["id"], expected_sequence=1,
                                expected_event_sequence=before["event_sequence"])
    assert cancelled["state"] == "cancelled"
    assert dispatch.cancel(owner, conv["id"], msg["id"], expected_sequence=1,
                           expected_event_sequence=before["event_sequence"])["state"] == "cancelled"
    with dispatch.sessions() as db:
        run = db.get(AgentRun, admitted["run_id"])
        assert run.cancel_requested
        assert db.get(AgentOutbox, run.id).delivered is True
    assert conversations.delete(owner, conv["id"])["deleted"] is True


def test_cancel_wrong_owner_is_hidden(container):
    owner, conv, conversations, dispatch = setup(container, key="cw06-owner-cancel")
    msg = message(conversations, owner, conv)
    dispatch.dispatch(owner, conv["id"], msg["id"], expected_sequence=1)
    foreign = account(container, "cw06-foreign")
    with pytest.raises(CoworkerError) as denied:
        dispatch.cancel(foreign, conv["id"], msg["id"],
                        expected_sequence=1, expected_event_sequence=1)
    assert denied.value.code == "not_found"


def test_http_conversation_dispatch_and_activity_contract(container, signed_client):
    container.settings = replace(container.settings, conversations_enabled=True, agent_runtime_enabled=True, work_services_enabled=True)
    container.conversations.settings = container.settings
    container.conversation_dispatch.settings = container.settings
    client, headers = signed_client
    auth = headers() | {"Idempotency-Key": "cw06-http-conversation-key"}
    created = client.post("/api/v1/conversations", json={"title": "Reports"}, headers=auth)
    assert created.status_code == 201, created.text
    conversation_id = created.json()["id"]
    path = f"/api/v1/conversations/{conversation_id}"
    added = client.post(path + "/messages", json={
        "text": "Create a detailed report about quarterly sales",
        "client_request_key": "cw06-http-message-key",
    }, headers=headers())
    assert added.status_code == 201, added.text
    msg = added.json()
    endpoint = path + "/messages/" + msg["id"] + "/dispatch"
    # Malformed identities must be denied before any admission or replay.
    fact = "00000000-0000-4000-8000-000000000001"
    for invalid in (
        {"expected_sequence": True},
        {"expected_sequence": "1"},
        {"expected_sequence": 1.0},
        {"expected_sequence": 1, "memory_pins": [
            {"fact_id": fact, "expected_version": 1},
            {"fact_id": fact, "expected_version": 2},
        ]},
    ):
        rejected = client.post(endpoint, json=invalid, headers=headers())
        assert rejected.status_code == 422, rejected.text
    with container.repository.sessions() as db:
        assert db.scalars(select(AgentRun)).all() == []
        assert db.scalars(select(AgentOutbox)).all() == []
    admitted = client.post(endpoint, json={"expected_sequence": 1}, headers=headers())
    assert admitted.status_code == 202, admitted.text
    assert admitted.json()["run_id"]
    replay = client.post(endpoint, json={"expected_sequence": 1}, headers=headers())
    assert replay.status_code == 200 and replay.json()["run_id"] == admitted.json()["run_id"]
    activity = client.get(path + "/activity", headers=headers())
    assert activity.status_code == 200
    event = activity.json()["items"][0]
    assert event["run_id"] == admitted.json()["run_id"]
    page = client.get(path + "/activity?after=start&limit=1", headers=headers())
    assert page.status_code == 200, page.text
    assert page.json()["items"][0]["run_id"] == admitted.json()["run_id"]
    assert page.json()["has_more"] is False
    resumed = client.get(
        path + "/activity", params={"after": page.json()["next_cursor"]}, headers=headers(),
    )
    assert resumed.status_code == 200 and resumed.json()["items"] == []
    invalid = client.get(path + "/activity?after=not-a-real-cursor", headers=headers())
    assert invalid.status_code == 422
    cancel = client.post(path + "/messages/" + msg["id"] + "/cancel", json={
        "expected_sequence": 1, "expected_event_sequence": event["event_sequence"],
    }, headers=headers())
    assert cancel.status_code == 200, cancel.text
    assert cancel.json()["state"] == "cancelled"
    assert client.post("/api/v1/agent-runs", json={"goal": msg["text"]}, headers={
        **headers(), "Idempotency-Key": "conversation:" + msg["id"],
    }).status_code == 409


def test_activity_cursor_replays_pages_and_skips_unlaunched_messages(container):
    """Reading paginated activity must never launch or duplicate Agent work."""
    owner, conv, conversations, dispatch = setup(container, key="cw07-cursor")
    first = message(conversations, owner, conv)
    first_run, _ = dispatch.dispatch(owner, conv["id"], first["id"], expected_sequence=1)
    idle, _ = conversations.append_message(
        owner, conv["id"], MessageCreate(
            text="Keep this note without launching work", client_request_key="cw07-idle-message",
        ),
    )
    third, _ = conversations.append_message(
        owner, conv["id"], MessageCreate(
            text="Create a detailed report about annual sales", client_request_key="cw07-third-message",
        ),
    )
    last_run, _ = dispatch.dispatch(owner, conv["id"], third["id"], expected_sequence=3)

    one = dispatch.activity(owner, conv["id"], after="start", limit=1)
    assert one["has_more"] is True
    assert [item["run_id"] for item in one["items"]] == [first_run["run_id"]]
    two = dispatch.activity(owner, conv["id"], after=one["next_cursor"], limit=1)
    assert two["has_more"] is True and two["items"] == []
    three = dispatch.activity(owner, conv["id"], after=two["next_cursor"], limit=1)
    assert three["has_more"] is False
    assert [item["run_id"] for item in three["items"]] == [last_run["run_id"]]
    final = dispatch.activity(owner, conv["id"], after=three["next_cursor"], limit=1)
    assert final["items"] == [] and final["next_cursor"] == three["next_cursor"]
    assert final["has_more"] is False
    assert idle["sequence"] == 2
    with dispatch.sessions() as db:
        assert len(db.scalars(select(AgentRun).where(AgentRun.owner_id == owner)).all()) == 2

    # Without a cursor, the legacy snapshot still observes new run-state changes
    # on old messages; a message-only cursor cannot represent Agent event revisions.
    snapshot = dispatch.activity(owner, conv["id"])
    assert [item["run_id"] for item in snapshot["items"]] == [first_run["run_id"], last_run["run_id"]]
    current_event_sequence = snapshot["items"][-1]["event_sequence"]
    dispatch.cancel(owner, conv["id"], third["id"], expected_sequence=3,
                    expected_event_sequence=current_event_sequence)
    refreshed = dispatch.activity(owner, conv["id"])
    assert refreshed["items"][-1]["state"] == "cancelled"


def test_activity_cursors_reject_wrong_conversation_and_malformed_input(container):
    owner, conv, conversations, dispatch = setup(container, key="cw07-cursor-scope")
    first = message(conversations, owner, conv)
    dispatch.dispatch(owner, conv["id"], first["id"], expected_sequence=1)
    cursor = dispatch.activity(owner, conv["id"], after="start", limit=1)["next_cursor"]
    another, _ = conversations.create(
        owner, ConversationCreate(title="Other"), "cw07-cursor-other-conversation",
    )
    with pytest.raises(CoworkerError) as wrong_conversation:
        dispatch.activity(owner, another["id"], after=cursor)
    assert wrong_conversation.value.code == "invalid_cursor"

    foreign = account(container, "cw07-cursor-foreign")
    with pytest.raises(CoworkerError) as wrong_owner:
        dispatch.activity(foreign, conv["id"], after=cursor)
    assert wrong_owner.value.code == "not_found"

    for invalid in ["1", "v1:anything:1", "v1:bad:99999", "v1:bad:-1", "v1:bad:00", "a" * 128]:
        with pytest.raises(CoworkerError) as bad:
            dispatch.activity(owner, conv["id"], after=invalid)
        assert bad.value.code == "invalid_cursor"


def _v3_selected_source_run(container):
    from services.coworker.schemas import UploadRequest

    settings = replace(
        container.settings, conversations_enabled=True, agent_runtime_enabled=True,
        agent_runtime_v3_enabled=True, intelligent_planner_enabled=True,
        work_services_enabled=True, context_retrieval_enabled=True,
        max_agent_v3_planner_calls=2, agent_v3_planner_token_budget=16000,
    )
    container.settings = settings
    for service in (container.repository, container.agent, container.context, container.memory,
                    container.conversations, container.conversation_dispatch):
        service.settings = settings
    owner = account(container)
    body = b"Quarterly project update: twelve reviews completed."
    upload = container.repository.create_upload(owner, UploadRequest(
        filename="project.txt", byte_size=len(body), sha256=hashlib.sha256(body).hexdigest(),
    ))
    source = container.repository.get_upload(owner, upload["id"])
    container.storage.put(source["object_key"], body, "text/plain")
    container.repository.finish_upload(owner, upload["id"])
    conversation, _ = container.conversations.create(
        owner, ConversationCreate(title="Project update"), "late-v3-source-conversation",
    )
    msg, _ = container.conversations.append_message(owner, conversation["id"], MessageCreate(
        text="Draft an email with a detailed project update using the selected document.",
        client_request_key="late-v3-source-message", selected_resource_ids=[upload["version_id"]],
    ))
    admitted, _ = container.conversation_dispatch.dispatch(
        owner, conversation["id"], msg["id"], expected_sequence=1,
    )
    return owner, admitted["run_id"], upload, msg


@pytest.mark.parametrize("change", ["deleted", "expired", "sha256", "version", "unlinked", "unchanged"])
def test_late_v3_planner_response_rechecks_selected_conversation_sources(container, change):
    """A source invalidated during inference cannot create a decision or tool step."""
    from services.coworker.agent_runtime import AgentRuntime
    from services.coworker.agent_schemas import AgentV3Decision
    from services.coworker.models import (
        AgentCheckpoint, AgentDecision, DocumentVersion, MemoryProposal, ToolInvocation, utcnow,
    )
    from services.coworker.runner import DocumentRunner
    from test_coworker import FakeModel

    owner, run_id, upload, msg = _v3_selected_source_run(container)

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        class DelayedPlanner:
            async def decide(self, _goal, _tools, _observations, **kwargs):
                assert kwargs["dependencies"]["context"]["items"][0]["sha256"] == upload["sha256"]
                entered.set()
                await release.wait()
                return AgentV3Decision(
                    decision="next_step", tool="email.draft",
                    objective="Draft an update about twelve completed reviews.",
                ), 24, 1, {
                    "model": "synthetic-planner", "prompt_sha256": "a" * 64,
                    "tool_schema_sha256": "b" * 64,
                }

        runtime = AgentRuntime(container, DocumentRunner(container, FakeModel()), planner=DelayedPlanner())
        pending = asyncio.create_task(runtime.decide_v3(run_id))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            if change == "deleted":
                container.repository.delete_document(owner, upload["id"])
            elif change != "unchanged":
                with container.repository.sessions.begin() as db:
                    version = db.get(DocumentVersion, upload["version_id"])
                    if change == "expired":
                        version.expires_at = utcnow() - timedelta(seconds=1)
                    elif change == "sha256":
                        version.sha256 = "f" * 64
                    elif change == "version":
                        version.version += 1
                    else:
                        db.get(ConversationMessage, msg["id"]).resource_links = []
            release.set()
            if change == "unchanged":
                assert await pending == {"decision": "next_step", "ordinal": 1}
            else:
                with pytest.raises(CoworkerError) as rejected:
                    await pending
                assert rejected.value.code == "context_sources_changed"
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    asyncio.run(scenario())
    with container.repository.sessions() as db:
        expected = 1 if change == "unchanged" else 0
        assert len(db.scalars(select(AgentDecision).where(AgentDecision.run_id == run_id)).all()) == expected
        assert len(db.scalars(select(ToolInvocation).where(ToolInvocation.run_id == run_id)).all()) == expected
        assert len(db.scalars(select(AgentCheckpoint).where(
            AgentCheckpoint.run_id == run_id, AgentCheckpoint.kind == "analysis_decision",
        )).all()) == expected
        assert db.scalars(select(MemoryProposal).where(MemoryProposal.run_id == run_id)).all() == []
        # The completed model call still consumes its actual budget on rejection.
        saved = db.get(AgentRun, run_id)
        assert saved.planner_calls == 1 and saved.planner_actual_tokens == 24
        assert saved.planner_tokens == 8000  # Conservative reservation is retained.


def test_committed_v3_decision_replays_after_source_deletion_without_new_decision(container):
    from services.coworker.agent_schemas import AgentV3Decision
    from services.coworker.models import AgentDecision

    owner, run_id, upload, _ = _v3_selected_source_run(container)
    decision = AgentV3Decision(decision="wait", wait_seconds=1)
    evidence = dict(
        planner_call=1, model="synthetic-planner", prompt_sha256="a" * 64,
        tool_schema_sha256="b" * 64, observation_count=0, total_tokens=24, cost_microusd=None,
    )
    container.agent.record_v3_decision(run_id, decision, **evidence)
    container.repository.delete_document(owner, upload["id"])
    container.agent.record_v3_decision(run_id, decision, **evidence)
    with pytest.raises(CoworkerError) as rejected:
        container.agent.record_v3_decision(run_id, decision, **(evidence | {"planner_call": 2}))
    assert rejected.value.code == "context_sources_changed"
    with container.repository.sessions() as db:
        rows = db.scalars(select(AgentDecision).where(AgentDecision.run_id == run_id)).all()
        assert len(rows) == 1 and rows[0].planner_call == 1



def setup_v3(container, *, key="cw-p2-v3"):
    """Enable the real v3/context path without changing rollout defaults."""
    settings = replace(
        container.settings,
        conversations_enabled=True,
        agent_runtime_enabled=True,
        agent_runtime_v3_enabled=True,
        intelligent_planner_enabled=True,
        agent_memory_enabled=True,
        context_retrieval_enabled=True,
        work_services_enabled=True,
        projects_enabled=True,
    )
    settings.validate()
    container.settings = settings
    container.repository.settings = settings
    container.agent.settings = settings
    container.memory.settings = settings
    container.context.settings = settings
    container.projects.settings = settings
    conversations = ConversationRepository(container.repository.sessions, settings)
    dispatch = ConversationDispatchService(container.repository.sessions, settings, container.agent)
    owner = account(container, key)
    conv, _ = conversations.create(owner, ConversationCreate(title="Project work"), f"{key}-conversation")
    return owner, conv, conversations, dispatch


def test_two_conversation_runs_progress_and_cancel_independently(container):
    owner, conv, conversations, dispatch = setup(container, key="p2-independent-runs")
    first_message = message(conversations, owner, conv, "Create a detailed report about quarterly sales")
    first, _ = dispatch.dispatch(owner, conv["id"], first_message["id"], expected_sequence=1)
    second_message, _ = conversations.append_message(
        owner, conv["id"], MessageCreate(text="Create a detailed report about quarterly expenses", client_request_key="second-run"),
    )
    second, _ = dispatch.dispatch(owner, conv["id"], second_message["id"], expected_sequence=2)

    activity = dispatch.activity(owner, conv["id"])["items"]
    assert {item["run_id"] for item in activity} == {first["run_id"], second["run_id"]}
    cancelled = dispatch.cancel(
        owner, conv["id"], first_message["id"], expected_sequence=2,
        expected_event_sequence=activity[0]["event_sequence"],
    )
    assert cancelled["state"] == "cancelled"
    with dispatch.sessions() as db:
        first_run = db.get(AgentRun, first["run_id"])
        second_run = db.get(AgentRun, second["run_id"])
        assert first_run.cancel_requested is True
        assert second_run.cancel_requested is False
        assert second_run.state == "queued"
        assert db.get(AgentOutbox, second_run.id).delivered is False


def test_project_instructions_are_snapshotted_for_conversation_run(container):
    from uuid import UUID
    from services.coworker.project_repository import ProjectRepository
    from services.coworker.project_schemas import ProjectCreate, ProjectLink

    owner, conv, conversations, dispatch = setup_v3(container, key="p2-project-snapshot")
    projects = ProjectRepository(dispatch.sessions, dispatch.settings)
    project, _ = projects.create(
        owner, ProjectCreate(name="Atlas", description="Use concise Bangla reports and preserve source provenance."),
        "p2-project",
    )
    projects.link(
        owner, project["id"],
        ProjectLink(resource_type="conversation", resource_id=UUID(conv["id"]), expected_revision=1),
    )
    msg = message(conversations, owner, conv)
    admitted, _ = dispatch.dispatch(
        owner, conv["id"], msg["id"], expected_sequence=1, project_id=project["id"],
    )
    with dispatch.sessions() as db:
        run = db.get(AgentRun, admitted["run_id"])
        assert run.project_context == {
            "project_id": project["id"],
            "name": "Atlas",
            "revision": 2,
            "instructions": "Use concise Bangla reports and preserve source provenance.",
        }


def test_dispatch_rejects_project_not_linked_to_conversation(container):
    from services.coworker.project_repository import ProjectRepository
    from services.coworker.project_schemas import ProjectCreate

    owner, conv, conversations, dispatch = setup_v3(container, key="p2-project-scope")
    projects = ProjectRepository(dispatch.sessions, dispatch.settings)
    project, _ = projects.create(owner, ProjectCreate(name="Unlinked project"), "p2-unlinked")
    msg = message(conversations, owner, conv)
    with pytest.raises(CoworkerError) as denied:
        dispatch.dispatch(owner, conv["id"], msg["id"], expected_sequence=1, project_id=project["id"])
    assert denied.value.code == "not_found"
    with dispatch.sessions() as db:
        assert db.scalars(select(AgentRun).where(AgentRun.owner_id == owner)).all() == []


def test_selected_artifact_is_pinned_and_revalidated_for_conversation_run(container):
    from datetime import timedelta
    from hashlib import sha256
    from uuid import UUID, uuid4
    from services.coworker.models import Artifact, utcnow

    owner, conv, conversations, dispatch = setup_v3(container, key="p2-artifact-pin")
    body = "The approved project milestone is 15 December.\n".encode("utf-8")
    artifact = Artifact(
        id=str(uuid4()), owner_id=owner, filename="milestones.txt", content_type="text/plain",
        object_key=f"{owner}/artifacts/milestones.txt", sha256=sha256(body).hexdigest(),
        byte_size=len(body), expires_at=utcnow() + timedelta(days=1),
    )
    with dispatch.sessions.begin() as db:
        db.add(artifact)
    container.storage.put(artifact.object_key, body, "text/plain")
    saved, _ = conversations.append_message(
        owner, conv["id"], MessageCreate(
            text="Use the generated milestone file for this report.",
            client_request_key="p2-artifact-message",
            selected_resource_ids=[UUID(artifact.id)],
        ),
    )
    admitted, _ = dispatch.dispatch(owner, conv["id"], saved["id"], expected_sequence=1)
    with dispatch.sessions() as db:
        run = db.get(AgentRun, admitted["run_id"])
        assert run.input_versions == []
        assert run.input_artifacts == [artifact.id]
    worker = container.agent.worker_run(admitted["run_id"])
    assert worker["artifact_ids"] == [artifact.id]
    context, sources = container.context.planner_context(owner, admitted["run_id"])
    assert any("15 December" in item["excerpt"] for item in context["items"])
    assert any(item["source_type"] == "workspace_artifact" for item in context["items"])
    assert any(value.get("type") == "workspace_artifact" for value in sources.values())

    with dispatch.sessions.begin() as db:
        db.delete(db.get(Artifact, artifact.id))
    with pytest.raises(CoworkerError) as invalidated:
        container.agent.worker_run(admitted["run_id"])
    assert invalidated.value.code == "context_sources_changed"


def test_dispatch_rejects_unsupported_selected_artifact(container):
    from datetime import timedelta
    from hashlib import sha256
    from uuid import UUID, uuid4
    from services.coworker.models import Artifact, utcnow

    owner, conv, conversations, dispatch = setup_v3(container, key="p2-artifact-type")
    body = b"not a supported source"
    artifact = Artifact(
        id=str(uuid4()), owner_id=owner, filename="payload.exe", content_type="application/octet-stream",
        object_key=f"{owner}/artifacts/payload.exe", sha256=sha256(body).hexdigest(),
        byte_size=len(body), expires_at=utcnow() + timedelta(days=1),
    )
    with dispatch.sessions.begin() as db:
        db.add(artifact)
    saved, _ = conversations.append_message(
        owner, conv["id"], MessageCreate(
            text="Create a detailed report about quarterly sales", client_request_key="p2-unsupported-artifact",
            selected_resource_ids=[UUID(artifact.id)],
        ),
    )
    with pytest.raises(CoworkerError) as denied:
        dispatch.dispatch(owner, conv["id"], saved["id"], expected_sequence=1)
    assert denied.value.code == "context_source_unsupported"


def test_active_v3_run_accepts_revision_checked_steering(container):
    owner, conv, conversations, dispatch = setup_v3(container, key="p2-steering")
    msg = message(conversations, owner, conv)
    admitted, _ = dispatch.dispatch(owner, conv["id"], msg["id"], expected_sequence=1)
    result = dispatch.steer(
        owner, conv["id"], msg["id"], expected_sequence=1,
        expected_steering_revision=0, instruction="Prioritize the Bangla summary and cite every source.",
    )
    assert result["run_id"] == admitted["run_id"]
    assert result["steering_revision"] == 1
    saved = container.agent.get(owner, admitted["run_id"])
    assert saved["steering_revision"] == 1
    assert saved["steering_instructions"][0]["instruction"] == "Prioritize the Bangla summary and cite every source."
    with pytest.raises(CoworkerError) as stale:
        dispatch.steer(
            owner, conv["id"], msg["id"], expected_sequence=1,
            expected_steering_revision=0, instruction="This stale instruction must not be stored.",
        )
    assert stale.value.code == "agent_steering_revision_conflict"
    assert len(container.agent.get(owner, admitted["run_id"])["steering_instructions"]) == 1


def test_steering_is_owner_scoped_and_rejected_for_terminal_runs(container):
    owner, conv, conversations, dispatch = setup_v3(container, key="p2-steering-scope")
    msg = message(conversations, owner, conv)
    admitted, _ = dispatch.dispatch(owner, conv["id"], msg["id"], expected_sequence=1)
    foreign = account(container, "p2-steering-foreign")
    with pytest.raises(CoworkerError) as hidden:
        dispatch.steer(
            foreign, conv["id"], msg["id"], expected_sequence=1,
            expected_steering_revision=0, instruction="Do not reveal this run.",
        )
    assert hidden.value.code == "not_found"
    with dispatch.sessions.begin() as db:
        db.get(AgentRun, admitted["run_id"]).state = "completed"
    with pytest.raises(CoworkerError) as terminal:
        dispatch.steer(
            owner, conv["id"], msg["id"], expected_sequence=1,
            expected_steering_revision=0, instruction="A terminal run cannot be steered.",
        )
    assert terminal.value.code == "agent_run_closed"


def test_legacy_conversation_run_rejects_unsupported_live_steering(container):
    owner, conv, conversations, dispatch = setup(container, key="p2-legacy-steering")
    msg = message(conversations, owner, conv)
    dispatch.dispatch(owner, conv["id"], msg["id"], expected_sequence=1)
    with pytest.raises(CoworkerError) as unavailable:
        dispatch.steer(
            owner, conv["id"], msg["id"], expected_sequence=1,
            expected_steering_revision=0, instruction="A legacy plan cannot be changed live.",
        )
    assert unavailable.value.code == "agent_steering_unavailable"


@pytest.mark.parametrize("operation", ["cancel", "steer", "cancel_child"])
def test_conversation_mutation_maps_only_row_lock_contention_and_rolls_back(container, operation):
    """SQLite fixture + PostgreSQL SQL compilation and injected lock exception.

    The separate PostgreSQL integration test exercises actual row contention.
    """
    from sqlalchemy import event, Select
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.exc import OperationalError
    from psycopg.errors import DeadlockDetected, LockNotAvailable
    from services.coworker.models import AgentStep, Task
    from services.coworker.schemas import TaskCreate

    owner, conv, conversations, dispatch = setup_v3(container, key="contention-" + operation)
    msg = message(conversations, owner, conv)
    admitted, _ = dispatch.dispatch(owner, conv["id"], msg["id"], expected_sequence=1)
    run_id = admitted["run_id"]
    child_id = None
    if operation == "cancel_child":
        ordinal = container.agent.append_v3_step(owner, run_id, "report.create", msg["text"])
        container.agent.begin_invocation(run_id, ordinal)
        invocation = container.agent.invocation_for_step(run_id, ordinal)
        task, _ = container.repository.create_task(
            owner, TaskCreate(instruction=msg["text"], notes=msg["text"]),
            "contention-child", enqueue=False, agent_run_id=run_id, agent_step_id=invocation["step_id"],
        )
        child_id = task["id"]
        container.agent.link_invocation_resource(run_id, ordinal, "task", child_id)
    before = container.agent.get(owner, run_id)
    engine = dispatch.sessions.kw["bind"]
    target_table = "cw_tasks" if child_id is not None else "cw_agent_runs"
    conflict_code = "agent_steering_revision_conflict" if operation == "steer" else "agent_revision_conflict"

    def mutate():
        if operation == "steer":
            return dispatch.steer(owner, conv["id"], msg["id"], expected_sequence=1,
                                  expected_steering_revision=0, instruction="Prioritize Bangla.")
        return dispatch.cancel(owner, conv["id"], msg["id"], expected_sequence=1,
                               expected_event_sequence=before["event_sequence"])

    # Simulate precisely SQLSTATE 55P03 and a different database failure.
    for injected in (LockNotAvailable("synthetic row contention"), DeadlockDetected("synthetic unrelated fault")):
        observed = []

        def inject(_conn, clause, _multiparams, _params, _execution_options):
            if not isinstance(clause, Select) or clause._for_update_arg is None:
                return
            statement = str(clause.compile(dialect=postgresql.dialect()))
            observed.append(statement)
            if target_table in statement:
                raise OperationalError(statement, {}, injected)

        event.listen(engine, "before_execute", inject)
        try:
            if isinstance(injected, LockNotAvailable):
                with pytest.raises(CoworkerError) as denied:
                    mutate()
                assert denied.value.code == conflict_code and denied.value.status_code == 409
            else:
                with pytest.raises(OperationalError) as denied:
                    mutate()
                assert denied.value.orig is injected
        finally:
            event.remove(engine, "before_execute", inject)
        assert "cw_accounts" in observed[0] and "FOR UPDATE" in observed[0]
        assert target_table in observed[-1] and "FOR UPDATE NOWAIT" in observed[-1]
        after = container.agent.get(owner, run_id)
        assert after["state"] == before["state"] and after["event_sequence"] == before["event_sequence"]
        assert after["steering_revision"] == 0
        with dispatch.sessions() as db:
            assert not db.get(AgentRun, run_id).cancel_requested
            assert not db.get(AgentOutbox, run_id).delivered
            if child_id is not None:
                assert not db.get(Task, child_id).cancel_requested
                assert db.get(AgentStep, invocation["step_id"]).state == "running"
    result = mutate()
    if operation == "steer":
        assert result["steering_revision"] == 1
    else:
        assert result["state"] == "cancelled"
        assert mutate()["state"] == "cancelled"  # Historical terminal replay.
