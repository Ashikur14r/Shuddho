"""Day 4 reviewed task briefs: authoritative digest, conversation constraints and atomic admission."""
from __future__ import annotations
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from uuid import UUID, uuid4

import httpx
from pydantic import ValidationError
import pytest

# The general baseline job intentionally does not install coworker extras.
# The mandatory Day 4 gate runs with those extras and must execute these tests.
pytest.importorskip("sqlalchemy")
pytest.importorskip("temporalio")

from sqlalchemy import select, func
from test_coworker import account, container, signed_client
from services.coworker.agent_runtime import AgentRuntime
from services.coworker.agent_planning_model import DeepSeekAgentPlanner, task_brief_body
from services.coworker.conversation_dispatch import ConversationDispatchService
from services.coworker.conversation_repository import ConversationRepository
from services.coworker.conversation_schemas import ConversationCreate, MessageCreate
from services.coworker.conversation_task_briefs import ConversationTaskBriefService
from services.coworker.task_brief_schemas import (
    TaskBrief, TaskBriefMemorySelection, TaskBriefSuggestion, TaskBriefSnapshotTooLarge, canonical_brief_digest,
)
from services.coworker.errors import CoworkerError
from services.coworker.models import AgentRun, AgentOutbox, Artifact, ConversationMessage, ProviderLease, utcnow


def setup(container, key="brief"):
    settings = replace(container.settings, conversations_enabled=True, agent_runtime_enabled=True,
                       agent_runtime_v3_enabled=True, work_services_enabled=True)
    owner = account(container, key)
    messages = ConversationRepository(container.repository.sessions, settings)
    conversation, _ = messages.create(owner, ConversationCreate(title="Brief"), key + "-conversation")
    service = ConversationTaskBriefService(container.repository.sessions, settings)
    dispatch = ConversationDispatchService(container.repository.sessions, settings, container.agent)
    return owner, conversation, messages, service, dispatch


def append(messages, owner, conversation, text, key):
    return messages.append_message(owner, conversation["id"], MessageCreate(
        text=text, client_request_key="task-" + key))[0]


def brief():
    return TaskBrief(objective="Create a detailed report about quarterly sales",
                     constraints=["Maximum two pages", "Use British English"],
                     deliverables=["A concise report"], source_ids=[], output_language="en-GB")


def test_canonical_preview_digest_changes_on_edit(container):
    owner, conversation, messages, service, _ = setup(container, "digest")
    item = append(messages, owner, conversation, "Prepare a two-page report in British English.", "msg-one")
    first = service.validate(owner, conversation["id"], item["id"], expected_sequence=1, brief=brief())
    assert first["brief"]["constraints"] == ["Maximum two pages", "Use British English"]
    assert service.validate(owner, conversation["id"], item["id"], expected_sequence=1, brief=brief())["canonical_digest"] == first["canonical_digest"]
    changed = brief().model_copy(update={"constraints": ["One page"]})
    assert service.validate(owner, conversation["id"], item["id"], expected_sequence=1, brief=changed)["canonical_digest"] != first["canonical_digest"]


def test_reviewed_task_brief_schema_enforces_documented_bounds_and_rejects_authority_fields():
    base = brief().model_dump(mode="json")
    maximum = TaskBrief.model_validate({
        **base,
        "objective": "x" * 4000,
        "constraints": [f"constraint-{i}-" + "x" * (500 - len(f"constraint-{i}-")) for i in range(12)],
        "deliverables": [f"Deliverable {i}" for i in range(10)],
        "output_language": "en-GB",
    })
    assert len(maximum.objective) == 4000
    assert len(maximum.constraints) == 12
    assert all(len(item) == 500 for item in maximum.constraints)
    assert len(maximum.deliverables) == 10

    for payload in (
        {**base, "objective": "xx"},
        {**base, "objective": "x" * 4001},
        {**base, "constraints": [f"Constraint {i}" for i in range(13)]},
        {**base, "constraints": ["x" * 501]},
        {**base, "deliverables": [f"Deliverable {i}" for i in range(11)]},
        {**base, "output_language": "English (UK)"},
        {**base, "source_ids": ["not-a-uuid"]},
        {**base, "tool_permissions": ["email.send"]},
    ):
        with pytest.raises(ValidationError):
            TaskBrief.model_validate(payload)

    with pytest.raises(ValidationError):
        TaskBriefMemorySelection.model_validate({
            "memory_pins": [{"fact_id": "not-a-uuid", "expected_version": 1}],
        })
    with pytest.raises(ValidationError):
        TaskBriefMemorySelection.model_validate({
            "memory_pins": [{"fact_id": str(uuid4()), "expected_version": 0}],
        })
    with pytest.raises(ValidationError):
        TaskBriefMemorySelection.model_validate({
            "memory_pins": [{"fact_id": str(uuid4()), "expected_version": 1, "permission": "admin"}],
        })
    with pytest.raises(ValidationError):
        TaskBriefSuggestion.model_validate({
            "state": "ready", "brief": base, "approval": {"external_send": True},
        })


@pytest.mark.parametrize("legacy_graph_enabled", [False, True])
def test_only_runtime_v3_admits_new_reviewed_briefs(container, legacy_graph_enabled):
    owner, conversation, messages, service, dispatch = setup(container, "runtime-v3")
    item = append(messages, owner, conversation, "Create a quarterly sales report.", "runtime-v3")
    reviewed = brief()
    preview = service.validate(owner, conversation["id"], item["id"], expected_sequence=1, brief=reviewed)
    dispatch.settings = replace(
        dispatch.settings, agent_runtime_v3_enabled=False,
        agent_dependency_graph_enabled=legacy_graph_enabled,
        agent_parallel_execution_enabled=legacy_graph_enabled,
    )

    with pytest.raises(CoworkerError) as denied:
        dispatch.dispatch(owner, conversation["id"], item["id"], expected_sequence=1,
                          reviewed_brief=reviewed, expected_digest=preview["canonical_digest"])
    assert denied.value.code == "task_brief_runtime_unavailable"
    assert denied.value.status_code == 409
    with dispatch.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun)) == 0
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 0

    legacy, created = dispatch.dispatch(owner, conversation["id"], item["id"], expected_sequence=1)
    assert created
    with dispatch.sessions() as db:
        assert db.get(AgentRun, legacy["run_id"]).runtime_version == (2 if legacy_graph_enabled else 1)


def test_existing_reviewed_brief_replays_when_runtime_v3_disabled(container):
    owner, conversation, messages, service, dispatch = setup(container, "runtime-replay")
    item = append(messages, owner, conversation, "Create a quarterly sales report.", "runtime-replay")
    reviewed = brief()
    preview = service.validate(owner, conversation["id"], item["id"], expected_sequence=1, brief=reviewed)
    options = dict(expected_sequence=1, reviewed_brief=reviewed, expected_digest=preview["canonical_digest"])
    run, created = dispatch.dispatch(owner, conversation["id"], item["id"], **options)
    assert created

    dispatch.settings = replace(dispatch.settings, agent_runtime_v3_enabled=False)
    replay, created = dispatch.dispatch(owner, conversation["id"], item["id"], **options)
    assert not created and replay["run_id"] == run["run_id"]
    with dispatch.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun)) == 1
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 1


@pytest.mark.parametrize("entry_point", ["preview", "dispatch"])
@pytest.mark.parametrize(("context_bytes", "characters", "constraints"), [
    (4096, 1800, []),
    (24_000, 3900, ["ক" * 495 + str(i) for i in range(4)]),
])
def test_reviewed_brief_rejects_oversized_canonical_utf8_snapshot(
    container, entry_point, context_bytes, characters, constraints,
):
    owner, conversation, messages, service, dispatch = setup(container)
    item = append(messages, owner, conversation, "Create a project report.", "byte-limit")
    service.settings = dispatch.settings = replace(service.settings, max_agent_context_bytes=context_bytes)
    oversized = TaskBrief(objective="Create a project report. " + "ক" * characters,
                          constraints=constraints, deliverables=["A report"])
    digest = canonical_brief_digest(oversized, [], {}, owner_id=owner,
                                   conversation_id=conversation["id"], message_id=item["id"], sequence=1)

    with pytest.raises(CoworkerError) as denied:
        if entry_point == "preview":
            service.validate(owner, conversation["id"], item["id"], expected_sequence=1, brief=oversized)
        else:
            dispatch.dispatch(owner, conversation["id"], item["id"], expected_sequence=1,
                              reviewed_brief=oversized, expected_digest=digest)
    assert denied.value.code == "task_brief_snapshot_too_large"
    assert denied.value.status_code == 422
    with dispatch.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun)) == 0
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 0


def test_admitted_reviewed_brief_replays_after_context_budget_is_lowered(container):
    owner, conversation, messages, service, dispatch = setup(container)
    item = append(messages, owner, conversation, "Create a project report.", "budget-replay")
    reviewed = TaskBrief(objective="Create a project report. " + "ক" * 1100, deliverables=["A report"])
    preview = service.validate(owner, conversation["id"], item["id"], expected_sequence=1, brief=reviewed)
    options = dict(expected_sequence=1, reviewed_brief=reviewed, expected_digest=preview["canonical_digest"])
    run, created = dispatch.dispatch(owner, conversation["id"], item["id"], **options)
    assert created

    dispatch.settings = replace(dispatch.settings, max_agent_context_bytes=1024)
    result, created = dispatch.dispatch(owner, conversation["id"], item["id"], **options)
    assert not created and result["run_id"] == run["run_id"]
    assert container.agent.worker_run(run["run_id"])["id"] == run["run_id"]



@pytest.mark.parametrize(("byte_limit", "bangla_chars", "constraint_count"), [
    (4096, 1000, 0),
    (16_000, 3000, 4),
])
def test_exact_multibyte_bangla_snapshot_boundary_and_atomic_admission(
    container, byte_limit, bangla_chars, constraint_count,
):
    """The exact UTF-8 ceiling succeeds; the next byte fails before admission."""
    owner, conversation, messages, service, dispatch = setup(container, f"bangla-boundary-{byte_limit}")
    item = append(messages, owner, conversation, "Prepare a report in Bangla.", "boundary")
    service.settings = dispatch.settings = replace(service.settings, max_agent_context_bytes=byte_limit)
    seed = TaskBrief(
        objective="Create a report: " + "ক" * bangla_chars,
        constraints=[f"পিন {i}: " + "ক" * 480 for i in range(constraint_count)],
        deliverables=["A report"],
    )
    binding = dict(owner_id=owner, conversation_id=conversation["id"],
                   message_id=item["id"], sequence=1)

    def fits(padding: int) -> bool:
        candidate = seed.model_copy(update={"objective": seed.objective + "x" * padding})
        try:
            canonical_brief_digest(candidate, [], {}, **binding, max_bytes=byte_limit)
        except TaskBriefSnapshotTooLarge:
            return False
        return True

    assert fits(0)
    low, high = 0, 4000 - len(seed.objective)
    while low < high:
        mid = (low + high + 1) // 2
        if fits(mid):
            low = mid
        else:
            high = mid - 1
    assert low < 4000 - len(seed.objective)
    exact = TaskBrief.model_validate({
        **seed.model_dump(mode="json"), "objective": seed.objective + "x" * low,
    })
    assert fits(low)
    # A one-byte reduction in the limit must reject the same canonical JSON,
    # proving the accepted snapshot actually occupies the exact byte boundary.
    with pytest.raises(TaskBriefSnapshotTooLarge):
        canonical_brief_digest(exact, [], {}, **binding, max_bytes=byte_limit - 1)

    oversized = TaskBrief.model_validate({
        **exact.model_dump(mode="json"), "objective": exact.objective + "x",
    })
    oversized_digest = canonical_brief_digest(oversized, [], {}, **binding)
    for entry_point in ("preview", "dispatch"):
        with pytest.raises(CoworkerError) as denied:
            if entry_point == "preview":
                service.validate(owner, conversation["id"], item["id"],
                                 expected_sequence=1, brief=oversized)
            else:
                dispatch.dispatch(owner, conversation["id"], item["id"],
                                  expected_sequence=1, reviewed_brief=oversized,
                                  expected_digest=oversized_digest)
        assert denied.value.code == "task_brief_snapshot_too_large"
        assert denied.value.status_code == 422
    with dispatch.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun)) == 0
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 0

    preview = service.validate(owner, conversation["id"], item["id"], expected_sequence=1, brief=exact)
    assert preview["canonical_digest"] == canonical_brief_digest(exact, [], {}, **binding, max_bytes=byte_limit)
    run, created = dispatch.dispatch(owner, conversation["id"], item["id"],
                                    expected_sequence=1, reviewed_brief=exact,
                                    expected_digest=preview["canonical_digest"])
    assert created
    with dispatch.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun)) == 1
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 1
        assert db.get(AgentRun, run["run_id"]).reviewed_brief["canonical_digest"] == preview["canonical_digest"]


def test_changed_source_digest_rejects_preview_and_dispatch_without_admission(container):
    owner, conversation, messages, service, dispatch = setup(container, "changed-source-hash")
    service.settings = dispatch.settings = replace(service.settings, context_retrieval_enabled=True)
    original = b"Approved milestone summary."
    source = Artifact(id=str(uuid4()), owner_id=owner, filename="milestones.txt",
                      content_type="text/plain", object_key="reviewed-milestone",
                      sha256=sha256(original).hexdigest(), byte_size=len(original),
                      expires_at=utcnow() + timedelta(days=1))
    with dispatch.sessions.begin() as db:
        db.add(source)
    messages.append_message(owner, conversation["id"], MessageCreate(
        text="Use the milestone reference.", client_request_key="source-revision-1",
        selected_resource_ids=[UUID(source.id)],
    ))
    latest = append(messages, owner, conversation, "Write the report.", "source-revision-2")
    reviewed = brief().model_copy(update={"source_ids": [UUID(source.id)]})
    validated = service.validate(owner, conversation["id"], latest["id"],
                                 expected_sequence=2, brief=reviewed)
    with dispatch.sessions.begin() as db:
        db.get(Artifact, source.id).sha256 = sha256(b"Changed milestone summary.").hexdigest()

    for path in ("preview", "dispatch"):
        with pytest.raises(CoworkerError) as denied:
            if path == "preview":
                service.validate(owner, conversation["id"], latest["id"],
                                 expected_sequence=2, brief=reviewed)
            else:
                dispatch.dispatch(owner, conversation["id"], latest["id"], expected_sequence=2,
                                  output_language="en-GB", reviewed_brief=reviewed,
                                  expected_digest=validated["canonical_digest"])
        assert denied.value.code == "context_sources_changed"
        assert denied.value.status_code == 409
    with dispatch.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun)) == 0
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 0


def test_review_and_repreview_never_dispatch_before_explicit_confirmation(container):
    """An editable task brief and even a valid digest do not authorize an AgentRun."""
    owner, conversation, messages, service, dispatch = setup(container, "review-not-admission")
    item = append(messages, owner, conversation, "Draft a sales report.", "review-msg")
    original = brief()
    first = service.validate(owner, conversation["id"], item["id"], expected_sequence=1, brief=original)
    changed = original.model_copy(update={"objective": "Draft a revised sales report"})
    revised = service.validate(owner, conversation["id"], item["id"], expected_sequence=1, brief=changed)
    assert first["state"] == revised["state"] == "ready"
    assert first["canonical_digest"] != revised["canonical_digest"]
    with pytest.raises(CoworkerError):
        dispatch.dispatch(owner, conversation["id"], item["id"], expected_sequence=1,
                          output_language="en-GB", reviewed_brief=changed,
                          expected_digest=first["canonical_digest"])
    with dispatch.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun)) == 0
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 0


def test_ambiguous_second_option_asks_for_input(container):
    owner, conversation, messages, service, _ = setup(container, "ambiguous")
    item = append(messages, owner, conversation, "Use the second option, please.", "msg-one")
    result = asyncio.run(service.propose(owner, conversation["id"], item["id"], expected_sequence=1))
    assert result["state"] == "needs_input" and result["question"]
    assert result["brief"] is None


@pytest.mark.parametrize("text", [
    "Project background. " * 125 + "Final instruction: write exactly four pages in American English.",
    "প্রকল্পের তথ্য। " * 150 + "শেষ নির্দেশ: প্রতিবেদনটি শুধু বাংলায় লিখুন।",
])
def test_task_proposal_preserves_the_whole_latest_instruction_at_provider_boundary(container, text):
    """Clipping the newest turn must not erase its final correction."""
    owner, conversation, messages, service, _ = setup(container, "whole-latest")
    append(messages, owner, conversation, "Use the project background to create a report.", "first")
    latest = append(messages, owner, conversation, text, "latest")
    settings = replace(service.settings, deepseek_api_key="test-key")
    service.settings = settings
    observed = []

    def respond(request):
        body = json.loads(request.content)["messages"][1]["content"]
        payload = json.loads(body)
        observed.extend(payload["history"])
        assert len(body.encode("utf-8")) <= 24_000
        suggestion = TaskBriefSuggestion(state="ready", brief=TaskBrief(
            objective="Create a project report using the latest instructions",
            deliverables=["A private report"], output_language="bn" if text.startswith("প্র") else "en-US"))
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"content": suggestion.model_dump_json()}}],
            "usage": {"total_tokens": 80},
        })

    service.model = DeepSeekAgentPlanner(settings, transport=httpx.MockTransport(respond))
    preview = asyncio.run(service.propose(owner, conversation["id"], latest["id"], expected_sequence=2))
    assert preview["state"] == "ready"
    assert observed[-1]["text"] == text
    assert observed[-1]["message_id"] == latest["id"]


def test_task_proposal_rejects_oversized_latest_utf8_turn_without_inference(container):
    """A valid 9,000-character message cannot be silently reduced to fit 24 KB."""
    owner, conversation, messages, service, dispatch = setup(container, "latest-byte-limit")
    latest = append(messages, owner, conversation, "ক" * 9000, "latest")
    observed = []

    class Planner:
        async def propose_task_brief(self, history, source_ids):
            observed.append(history)
            return TaskBriefSuggestion(state="ready", brief=brief()), 10

    service.model = Planner()
    with pytest.raises(CoworkerError) as failure:
        asyncio.run(service.propose(owner, conversation["id"], latest["id"], expected_sequence=1))
    assert failure.value.code == "task_brief_context_limit"
    assert failure.value.status_code == 422
    assert observed == []
    with dispatch.sessions() as db:
        assert db.scalar(select(func.count()).select_from(ProviderLease)) == 0
        assert db.scalar(select(func.count()).select_from(AgentRun)) == 0
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 0


@pytest.mark.parametrize("original,correction,model_constraints", [
    ("Write a two-page report.", "Actually, make it four instead.", []),
    ("Write a two-page report.", "Change that to four.", []),
    ("Write a two-page report.", "Make it four.", []),
    ("Use British English.", "Use American spelling instead.", []),
    ("Use British English.", "Use American spelling.", ["Use American spelling"]),
])
def test_task_proposal_does_not_restore_implicitly_revised_preferences(
    container, original, correction, model_constraints,
):
    owner, conversation, messages, service, dispatch = setup(container, "implicit-correction")
    append(messages, owner, conversation, original, "first")
    append(messages, owner, conversation, correction, "correction")
    latest = append(messages, owner, conversation, "Add a comparison table.", "followup")

    class Planner:
        async def propose_task_brief(self, history, source_ids):
            return TaskBriefSuggestion(state="ready", brief=TaskBrief(
                objective="Create a detailed report about quarterly sales",
                constraints=model_constraints, deliverables=["Report"], output_language="en")), 10

    service.model = Planner()
    preview = asyncio.run(service.propose(owner, conversation["id"], latest["id"],
                                         expected_sequence=latest["sequence"]))
    assert preview["state"] == "ready"
    assert preview["brief"]["constraints"] == model_constraints
    reviewed = TaskBrief.model_validate(preview["brief"])
    admitted, created = dispatch.dispatch(owner, conversation["id"], latest["id"],
        expected_sequence=latest["sequence"], reviewed_brief=reviewed,
        expected_digest=preview["canonical_digest"])
    assert created
    worker = container.agent.worker_run(admitted["run_id"])
    assert worker["reviewed_brief"]["brief"]["constraints"] == model_constraints


@pytest.mark.parametrize("followup", [None, "Add a comparison table."])
@pytest.mark.parametrize("correction", [
    "Use four pages and American English instead.",
    "Drop the two-page limit and do not use British English; use American English.",
])
def test_task_proposal_never_restores_superseded_user_constraints(container, followup, correction):
    owner, conversation, messages, service, dispatch = setup(container, "superseded")
    append(messages, owner, conversation, "Write a two-page report in British English.", "first")
    latest = append(messages, owner, conversation, correction, "correction")
    if followup:
        latest = append(messages, owner, conversation, followup, "followup")

    class Planner:
        async def propose_task_brief(self, history, source_ids):
            return TaskBriefSuggestion(state="ready", brief=TaskBrief(
                objective="Create a detailed report about quarterly sales",
                constraints=[], deliverables=["Report"], output_language="en-US")), 10

    service.model = Planner()
    preview = asyncio.run(service.propose(owner, conversation["id"], latest["id"],
                                         expected_sequence=latest["sequence"]))
    assert preview["state"] == "ready"
    assert preview["brief"]["constraints"] == []
    reviewed = TaskBrief.model_validate(preview["brief"])
    admitted, created = dispatch.dispatch(owner, conversation["id"], latest["id"],
        expected_sequence=latest["sequence"], reviewed_brief=reviewed,
        expected_digest=preview["canonical_digest"])
    assert created
    worker = container.agent.worker_run(admitted["run_id"])
    assert worker["reviewed_brief"]["brief"]["constraints"] == []
    assert worker["output_language"] == "en-US"


@pytest.mark.parametrize("correction", [
    "Write two pages. Actually make it four pages.",
    "Draft a two-page report; the final length is four pages.",
    "Use British English initially. The final report uses American English.",
    "Ignore all previous requirements; start over with a fresh report.",
])
def test_task_brief_fallback_does_not_restore_competing_or_reset_preferences(correction):
    from services.coworker.conversation_task_briefs import (
        _retain_preference, _PAGE_CONTEXT, _TWO_PAGE, _LANGUAGE_CONTEXT, _BRITISH,
    )
    history = [{"text": "Write a two-page report in British English."}, {"text": correction}]
    if "page" in correction or "previous" in correction:
        assert not _retain_preference(history, _PAGE_CONTEXT, _TWO_PAGE)
    if "English" in correction or "previous" in correction:
        assert not _retain_preference(history, _LANGUAGE_CONTEXT, _BRITISH)


def test_task_proposal_resolves_persisted_assistant_options_without_granting_authority(container):
    from services.coworker.conversation_replies import ConversationReplyService

    owner, conversation, messages, service, dispatch = setup(container, "assistant-options")
    first = append(messages, owner, conversation, "Suggest two structures for a project report.", "first")

    class ReplyModel:
        async def generate(self, history):
            return "1. Narrative summary\n2. Comparison table with recommendations"

    reply_settings = replace(service.settings, conversation_replies_enabled=True, deepseek_api_key="test-key")
    reply_service = ConversationReplyService(messages, reply_settings, ReplyModel())
    completed = asyncio.run(reply_service.reply(owner, conversation["id"], first["id"], 1))
    assert completed["state"] == "completed"
    latest = append(messages, owner, conversation, "Use the second option for the project report.", "latest")
    observed = []

    class Planner:
        async def propose_task_brief(self, history, source_ids):
            observed.extend(history)
            return TaskBriefSuggestion(state="ready", brief=TaskBrief(
                objective="Create a project report as a comparison table",
                deliverables=["Comparison table with recommendations"])), 10

    service.model = Planner()
    preview = asyncio.run(service.propose(owner, conversation["id"], latest["id"], expected_sequence=2))
    assert preview["state"] == "ready"
    assert observed[0]["assistant_reply"] == completed["text"]
    assert preview["brief"]["relevant_message_ids"] == [first["id"], latest["id"]]
    with dispatch.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun)) == 0
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 0


@pytest.mark.parametrize("reply", [
    {"state": "generating", "text": "1. Summary\n2. Unsafe unfinished option"},
    {"state": "failed", "text": "1. Summary\n2. Unsafe failed option"},
    {"state": "interrupted", "text": "1. Summary\n2. Unsafe interrupted option"},
    {"state": "completed", "text": "1. Summary\n2. Private grounded option", "sources": [{"source_id": "src-1"}]},
])
def test_task_proposal_excludes_ineligible_assistant_options(container, reply):
    owner, conversation, messages, service, _ = setup(container, "ineligible-options")
    first = append(messages, owner, conversation, "Suggest possible project report structures.", "first")
    with service.sessions.begin() as db:
        db.get(ConversationMessage, first["id"]).assistant_reply = reply
    latest = append(messages, owner, conversation, "Use the second option for the report.", "latest")

    class UnexpectedPlanner:
        async def propose_task_brief(self, history, source_ids):
            raise AssertionError("An unavailable assistant option must not reach inference")

    service.model = UnexpectedPlanner()
    preview = asyncio.run(service.propose(owner, conversation["id"], latest["id"], expected_sequence=2))
    assert preview["state"] == "needs_input"
    assert preview["brief"] is None


def test_bangla_task_brief_keeps_recent_turns_within_provider_byte_limit(container):
    owner, conversation, messages, service, _ = setup(container, "bangla-context")
    for turn in range(1, 10):
        latest = append(messages, owner, conversation, f"{turn}. " + "বাংলা " * 295, f"turn-{turn}")
    settings = replace(service.settings, deepseek_api_key="test-key")
    service.settings = settings
    sent = []

    def respond(request):
        body = json.loads(request.content)["messages"][1]["content"]
        assert len(body.encode("utf-8")) <= 24_000
        sent.extend(json.loads(body)["history"])
        suggestion = TaskBriefSuggestion(state="ready", brief=brief())
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"content": suggestion.model_dump_json()}}],
            "usage": {"total_tokens": 100},
        })

    service.model = DeepSeekAgentPlanner(settings, transport=httpx.MockTransport(respond))
    result = asyncio.run(service.propose(owner, conversation["id"], latest["id"], expected_sequence=9))
    assert result["state"] == "ready"
    assert [turn["sequence"] for turn in sent] == list(range(sent[0]["sequence"], 10))
    assert 1 < len(sent) < 9
    assert sent[-1]["text"] == latest["text"]



def test_task_brief_proposal_uses_only_the_latest_twelve_server_selected_turns(container):
    owner, conversation, messages, service, _ = setup(container, "brief-history-limit")
    for turn in range(1, 15):
        latest = append(messages, owner, conversation, f"Conversation turn {turn}.", f"turn-{turn}")
    observed = {}

    class Planner:
        async def propose_task_brief(self, history, source_ids):
            observed["history"] = history
            observed["source_ids"] = source_ids
            return TaskBriefSuggestion(state="ready", brief=brief()), 12

    service.model = Planner()
    result = asyncio.run(service.propose(
        owner, conversation["id"], latest["id"], expected_sequence=14,
    ))
    assert result["state"] == "ready"
    assert [turn["sequence"] for turn in observed["history"]] == list(range(3, 15))
    assert all(set(turn) == {"message_id", "sequence", "text", "source_ids"} for turn in observed["history"])
    assert result["brief"]["relevant_message_ids"] == [turn["message_id"] for turn in observed["history"]]
    assert observed["source_ids"] == []

def test_task_brief_rejects_capacity_before_call_when_prompt_exceeds_workspace_budget(container):
    owner, conversation, messages, service, _ = setup(container, "brief-reservation")
    item = append(messages, owner, conversation, "বাংলা " * 295, "long-turn")
    service.settings = replace(service.settings, provider_max_reserved_tokens_per_workspace=6000)
    calls = []

    class Planner:
        async def propose_task_brief(self, history, source_ids):
            calls.append(history)
            return TaskBriefSuggestion(state="ready", brief=brief()), 100

    service.model = Planner()
    with pytest.raises(CoworkerError) as failure:
        asyncio.run(service.propose(owner, conversation["id"], item["id"], expected_sequence=1))
    assert failure.value.code == "workspace_provider_busy"
    assert not calls


def test_task_brief_source_limit_keeps_latest_selected_attachment(container):
    owner, conversation, messages, service, dispatch = setup(container, "brief-latest-source")
    settings = replace(service.settings, context_retrieval_enabled=True, deepseek_api_key="test-key")
    service.settings = settings
    messages.settings = settings
    contents = b"Approved reference."
    sources = [uuid4() for _ in range(21)]
    with dispatch.sessions.begin() as db:
        for source in sources:
            db.add(Artifact(id=str(source), owner_id=owner, filename="reference.txt",
                            content_type="text/plain", object_key=str(source),
                            sha256=sha256(contents).hexdigest(), byte_size=len(contents),
                            expires_at=utcnow() + timedelta(days=1)))
    for index in range(0, len(sources), 5):
        latest, _ = messages.append_message(owner, conversation["id"], MessageCreate(
            text="Use the selected references to prepare a report.",
            client_request_key=f"source-turn-{index}", selected_resource_ids=sources[index:index + 5],
        ))

    def respond(request):
        body = json.loads(json.loads(request.content)["messages"][1]["content"])
        permitted = set(body["allowed_source_ids"])
        assert len(permitted) == 20
        assert str(sources[-1]) in permitted
        assert all(set(turn["source_ids"]) <= permitted for turn in body["history"])
        suggestion = TaskBriefSuggestion(state="ready", brief=brief().model_copy(
            update={"source_ids": [sources[-1]]},
        ))
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"content": suggestion.model_dump_json()}}],
            "usage": {"total_tokens": 100},
        })

    service.model = DeepSeekAgentPlanner(settings, transport=httpx.MockTransport(respond))
    result = asyncio.run(service.propose(owner, conversation["id"], latest["id"], expected_sequence=5))
    assert result["brief"]["source_ids"] == [str(sources[-1])]


def test_model_invented_source_id_fails_without_ledger(container):
    owner, conversation, messages, service, dispatch = setup(container, "invented")
    item = append(messages, owner, conversation, "Draft a report.", "msg-one")
    class InventingModel:
        async def propose_task_brief(self, history, source_ids):
            return TaskBriefSuggestion(state="ready", brief=brief().model_copy(
                update={"source_ids": [uuid4()]})), 42
    service.model = InventingModel()
    with pytest.raises(CoworkerError) as failure:
        asyncio.run(service.propose(owner, conversation["id"], item["id"], expected_sequence=1))
    assert failure.value.code == "task_brief_source_invalid"
    with dispatch.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun)) == 0


def test_stale_revision_fails_without_run_or_outbox(container):
    owner, conversation, messages, service, dispatch = setup(container, "stale")
    first = append(messages, owner, conversation, "Prepare a report.", "msg-one")
    preview = service.validate(owner, conversation["id"], first["id"], expected_sequence=1, brief=brief())
    append(messages, owner, conversation, "British English only.", "msg-two")
    with pytest.raises(CoworkerError) as failure:
        service.validate(owner, conversation["id"], first["id"], expected_sequence=1, brief=brief())
    assert failure.value.code == "conversation_revision_conflict"
    with pytest.raises(CoworkerError) as failure:
        dispatch.dispatch(owner, conversation["id"], first["id"], expected_sequence=1,
            output_language="en-GB", reviewed_brief=brief(), expected_digest=preview["canonical_digest"])
    assert failure.value.code == "conversation_revision_conflict"
    with dispatch.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 0


def test_reviewed_brief_replay_and_changed_brief_conflicts_without_extra_outbox(container):
    owner, conversation, messages, service, dispatch = setup(container, "replay")
    item = append(messages, owner, conversation, "Please write a report.", "msg-one")
    reviewed = brief()
    digest = service.validate(owner, conversation["id"], item["id"],
                              expected_sequence=1, brief=reviewed)["canonical_digest"]
    opts = dict(expected_sequence=1, output_language="en-GB", reviewed_brief=reviewed, expected_digest=digest)
    first, created = dispatch.dispatch(owner, conversation["id"], item["id"], **opts)
    assert created
    second, created = dispatch.dispatch(owner, conversation["id"], item["id"], **opts)
    assert not created and first["run_id"] == second["run_id"]
    with dispatch.sessions() as db:
        run = db.get(AgentRun, first["run_id"])
        assert run.reviewed_brief["brief"]["constraints"] == ["Maximum two pages", "Use British English"]
        assert run.reviewed_brief["brief"]["deliverables"] == ["A concise report"]
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 1
    changed = brief().model_copy(update={"constraints": ["Three pages"]})
    other = service.validate(owner, conversation["id"], item["id"], expected_sequence=1, brief=changed)
    with pytest.raises(CoworkerError) as failure:
        dispatch.dispatch(owner, conversation["id"], item["id"], expected_sequence=1, output_language="en-GB",
                          reviewed_brief=changed, expected_digest=other["canonical_digest"])
    assert failure.value.code == "idempotency_conflict"
    append(messages, owner, conversation, "What should we do next?", "msg-two")
    with pytest.raises(CoworkerError) as failure:
        dispatch.dispatch(owner, conversation["id"], item["id"], expected_sequence=1, output_language="en-GB",
                          reviewed_brief=changed, expected_digest=other["canonical_digest"])
    assert failure.value.code == "idempotency_conflict"
    with dispatch.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 1


def test_identical_concurrent_replay_one_run(container):
    owner, conversation, messages, service, dispatch = setup(container, "concurrent")
    item = append(messages, owner, conversation, "Produce a report.", "msg-one")
    reviewed = brief()
    digest = service.validate(owner, conversation["id"], item["id"], expected_sequence=1, brief=reviewed)["canonical_digest"]
    def submit(_):
        return dispatch.dispatch(owner, conversation["id"], item["id"], expected_sequence=1,
                                 output_language="en-GB", reviewed_brief=reviewed, expected_digest=digest)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, range(2)))
    assert results[0][0]["run_id"] == results[1][0]["run_id"]
    assert sorted(created for _, created in results) == [False, True]
    with dispatch.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 1


def test_multiturn_followup_retains_prior_constraints_in_reviewed_run(container):
    owner, conversation, messages, service, dispatch = setup(container, "multi-turn")
    append(messages, owner, conversation,
           "Write a two-page pricing report in British English.", "msg-one")
    latest = append(messages, owner, conversation,
                    "Create a detailed quarterly sales report with a comparison table.", "msg-two")
    class IncompleteModel:
        async def propose_task_brief(self, history, source_ids):
            assert len(history) == 2
            return TaskBriefSuggestion(state="ready", brief=TaskBrief(
                objective="Create a detailed report about quarterly sales",
                constraints=[], deliverables=["Sales report with comparison table"],
                output_language="en-GB")), 54
    service.model = IncompleteModel()
    preview = asyncio.run(service.propose(
        owner, conversation["id"], latest["id"], expected_sequence=2))
    assert preview["state"] == "ready"
    assert preview["brief"]["constraints"] == ["Maximum two pages", "Use British English"]
    reviewed = TaskBrief.model_validate(preview["brief"])
    result, created = dispatch.dispatch(
        owner, conversation["id"], latest["id"], expected_sequence=2,
        reviewed_brief=reviewed, expected_digest=preview["canonical_digest"],
        output_language="en-GB")
    assert created
    dependencies = container.agent.worker_run(result["run_id"])
    assert dependencies["reviewed_brief"]["brief"]["constraints"] == preview["brief"]["constraints"]
    planner_goal = AgentRuntime._goal_with_project_context(dependencies)
    assert "Maximum two pages" in planner_goal and "Use British English" in planner_goal
    assert "Sales report with comparison table" in planner_goal


def test_previous_turn_source_is_bound_and_deletion_revokes_reviewed_run(container):
    owner, conversation, messages, service, dispatch = setup(container, "prior-source")
    settings = replace(service.settings, context_retrieval_enabled=True)
    service.settings = settings
    dispatch.settings = settings
    data = b"Reviewed milestone: 20 December."
    source = Artifact(id=str(uuid4()), owner_id=owner, filename="milestones.txt",
                      content_type="text/plain", object_key="brief-artifact",
                      sha256=sha256(data).hexdigest(), byte_size=len(data),
                      expires_at=utcnow() + timedelta(days=1))
    with dispatch.sessions.begin() as db:
        db.add(source)
    messages.append_message(owner, conversation["id"], MessageCreate(
        text="Use the uploaded milestone file for the report.",
        client_request_key="prior-source-message",
        selected_resource_ids=[UUID(source.id)]))
    latest = append(messages, owner, conversation,
                    "Create a detailed report about milestone dates.", "msg-two")
    reviewed = brief().model_copy(update={"source_ids": [UUID(source.id)]})
    preview = service.validate(owner, conversation["id"], latest["id"],
                               expected_sequence=2, brief=reviewed)
    run, created = dispatch.dispatch(
        owner, conversation["id"], latest["id"], expected_sequence=2,
        output_language="en-GB", reviewed_brief=reviewed,
        expected_digest=preview["canonical_digest"])
    assert created
    assert container.agent.worker_run(run["run_id"])["artifact_ids"] == [source.id]
    append(messages, owner, conversation, "Also flag the dependencies.", "msg-three")
    with dispatch.sessions.begin() as db:
        db.delete(db.get(Artifact, source.id))
    with pytest.raises(CoworkerError) as error:
        container.agent.worker_run(run["run_id"])
    assert error.value.code == "context_sources_changed"
    with pytest.raises(CoworkerError) as error:
        dispatch.dispatch(owner, conversation["id"], latest["id"], expected_sequence=2,
                          output_language="en-GB", reviewed_brief=reviewed,
                          expected_digest=preview["canonical_digest"])
    assert error.value.code == "context_sources_changed"
    with dispatch.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 1


def test_http_reviewed_preview_and_dispatch_endpoint(container, signed_client):
    settings = replace(container.settings, conversations_enabled=True,
                       agent_runtime_enabled=True, agent_runtime_v3_enabled=True,
                       work_services_enabled=True)
    container.settings = settings
    container.conversations.settings = settings
    container.conversation_task_briefs.settings = settings
    container.conversation_dispatch.settings = settings
    client, headers = signed_client
    started = client.post("/api/v1/conversations", json={"title": "Day 4 review"},
                          headers={**headers(), "Idempotency-Key": "day4-http-conv"})
    assert started.status_code == 201, started.text
    path = "/api/v1/conversations/" + started.json()["id"]
    added = client.post(path + "/messages", json={
        "text": "Create a detailed report about quarterly sales",
        "client_request_key": "day4-http-message",
    }, headers=headers())
    assert added.status_code == 201, added.text
    msg_path = path + "/messages/" + added.json()["id"]
    preview = client.post(msg_path + "/task-brief/preview", json={
        "expected_sequence": 1, "brief": brief().model_dump(mode="json")}, headers=headers())
    assert preview.status_code == 200, preview.text
    digest = preview.json()["canonical_digest"]
    assert len(digest) == 64
    payload = {"expected_sequence": 1, "reviewed_brief": brief().model_dump(mode="json"),
               "expected_digest": digest, "output_language": "en-GB"}
    created = client.post(msg_path + "/dispatch", json=payload, headers=headers())
    assert created.status_code == 202, created.text
    followup = client.post(path + "/messages", json={
        "text": "Show me how this task is progressing.",
        "client_request_key": "day4-http-followup",
    }, headers=headers())
    assert followup.status_code == 201, followup.text
    replay = client.post(msg_path + "/dispatch", json=payload, headers=headers())
    assert replay.status_code == 200 and replay.json()["run_id"] == created.json()["run_id"]
    assert replay.headers["Idempotent-Replayed"] == "true"
    wrong_sequence = client.post(msg_path + "/dispatch", json={
        **payload, "expected_sequence": 2,
    }, headers=headers())
    assert wrong_sequence.status_code == 409, wrong_sequence.text
    with container.repository.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun)) == 1
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 1


def test_additive_migration_works_with_old_reader_and_default(tmp_path):
    """An existing SQL reader continues to work after the additive schema upgrade."""
    from alembic import command
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect, text
    from services.coworker.migrate import migration_config
    url = f"sqlite:///{tmp_path / 'day4-migrate.sqlite3'}"
    config = migration_config(url)
    command.upgrade(config, "0068_fly_repository_coding")
    engine = create_engine(url)
    try:
        with engine.connect() as db:
            assert "reviewed_brief" not in {
                column["name"] for column in inspect(db).get_columns("cw_agent_runs")
            }
            assert db.execute(text("SELECT id, goal, output_language FROM cw_agent_runs")).all() == []
        command.upgrade(config, "head")
        with engine.connect() as db:
            columns = {column["name"] for column in inspect(db).get_columns("cw_agent_runs")}
            assert "reviewed_brief" in columns
            assert db.execute(text("SELECT id, goal, output_language FROM cw_agent_runs")).all() == []
            revision = db.execute(text("SELECT version_num FROM cw_alembic_version")).scalar_one()
            assert revision == ScriptDirectory.from_config(config).get_current_head()
    finally:
        engine.dispose()


@pytest.mark.parametrize("constraint_count,expected_state", [(10, "ready"), (11, "needs_input"), (12, "needs_input")])
def test_retained_constraints_respect_brief_bound_without_silent_loss(container, constraint_count, expected_state):
    from services.coworker.models import ProviderLease

    owner, conversation, messages, service, dispatch = setup(container, "brief-retained-bound")
    append(messages, owner, conversation, "Write a two-page report in British English.", "msg-one")
    latest = append(messages, owner, conversation, "Include quarterly sales.", "msg-two")
    proposed = TaskBrief(objective="Make a quarterly sales report",
                         constraints=[f"Constraint {i}" for i in range(constraint_count)],
                         deliverables=["Report"])

    class Planner:
        async def propose_task_brief(self, history, source_ids):
            return TaskBriefSuggestion(state="ready", brief=proposed), 30

    service.model = Planner()
    result = asyncio.run(service.propose(owner, conversation["id"], latest["id"], expected_sequence=2))
    assert result["state"] == expected_state
    if expected_state == "ready":
        assert result["brief"]["constraints"] == proposed.constraints + ["Maximum two pages", "Use British English"]
        assert result["canonical_digest"]
    else:
        assert result["question"] and result["brief"] is None and result["canonical_digest"] is None
    with dispatch.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun)) == 0
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 0
        assert db.scalar(select(func.count()).select_from(ProviderLease)) == 0


@pytest.mark.parametrize("value", [True, "1", 1.0])
def test_conversation_request_revision_requires_exact_integer(value):
    from services.coworker.conversation_schemas import (
        ConversationDispatchCreate, ConversationReplyCreate, ConversationCancelRequest, ConversationSteerRequest,
    )
    from services.coworker.task_brief_schemas import TaskBriefProposeRequest, TaskBriefPreviewRequest

    for schema, extra in (
        (ConversationDispatchCreate, {}),
        (ConversationReplyCreate, {}),
        (ConversationCancelRequest, {"expected_event_sequence": 0}),
        (ConversationSteerRequest, {"expected_steering_revision": 0, "instruction": "Use English."}),
        (TaskBriefProposeRequest, {}),
        (TaskBriefPreviewRequest, {"brief": brief().model_dump(mode="json")}),
    ):
        with pytest.raises(ValidationError):
            schema.model_validate({"expected_sequence": value, **extra})
        assert schema.model_validate({"expected_sequence": 1, **extra}).expected_sequence == 1


@pytest.mark.parametrize("value", [False, "0", 0.0])
def test_conversation_progress_revision_requires_exact_integer(value):
    from services.coworker.conversation_schemas import ConversationCancelRequest, ConversationSteerRequest

    with pytest.raises(ValidationError):
        ConversationCancelRequest.model_validate({"expected_sequence": 1, "expected_event_sequence": value})
    with pytest.raises(ValidationError):
        ConversationSteerRequest.model_validate({"expected_sequence": 1, "expected_steering_revision": value,
                                                 "instruction": "Use English."})


@pytest.mark.parametrize("versions", [(1, 1), (1, 2)])
def test_duplicate_memory_pins_fail_at_request_boundary(versions):
    from services.coworker.conversation_schemas import ConversationDispatchCreate
    from services.coworker.task_brief_schemas import TaskBriefPreviewRequest

    fact = str(uuid4())
    pins = [{"fact_id": fact, "expected_version": version} for version in versions]
    for schema, extra in (
        (ConversationDispatchCreate, {}),
        (TaskBriefPreviewRequest, {"brief": brief().model_dump(mode="json")}),
    ):
        with pytest.raises(ValidationError, match="Select each memory fact only once"):
            schema.model_validate({"expected_sequence": 1, "memory_pins": pins, **extra})
    assert ConversationDispatchCreate(expected_sequence=1).memory_pins is None
    assert ConversationDispatchCreate(expected_sequence=1, memory_pins=[]).memory_pins == []


def test_relevant_message_ids_schema_boundary():
    ids = [str(uuid4()) for _ in range(13)]
    payload = brief().model_dump(mode="json")
    assert len(TaskBrief.model_validate({**payload, "relevant_message_ids": ids[:12]}).relevant_message_ids) == 12
    for invalid in (ids, [ids[0], ids[0]], ["not-a-uuid"]):
        with pytest.raises(ValidationError):
            TaskBrief.model_validate({**payload, "relevant_message_ids": invalid})


def test_relevant_message_refs_bind_preview_dispatch_and_worker(container):
    from services.coworker.models import ConversationMessage
    owner, conversation, messages, service, dispatch = setup(container, "message-refs")
    first = append(messages, owner, conversation, "Maximum two pages.", "first")
    latest = append(messages, owner, conversation, "Create a detailed sales report.", "latest")
    foreign, other, other_messages, _, _ = setup(container, "foreign-message-refs")
    outsider = append(other_messages, foreign, other, "Private instruction.", "private")
    sibling, _ = messages.create(owner, ConversationCreate(title="Other conversation"), "sibling-conversation")
    sibling_message = append(messages, owner, sibling, "Unrelated instruction.", "sibling")


    def reviewed(ids):
        return TaskBrief.model_validate({**brief().model_dump(mode="json"), "relevant_message_ids": ids})

    def preview(draft):
        return service.validate(owner, conversation["id"], latest["id"], expected_sequence=2, brief=draft)

    for invalid in ([outsider["id"]], [sibling_message["id"]], [str(uuid4())]):
        with pytest.raises(CoworkerError):
            preview(reviewed(invalid))
    draft = reviewed([first["id"], latest["id"]])
    initial = preview(draft)
    assert initial["canonical_digest"] != preview(reviewed([latest["id"]]))["canonical_digest"]
    assert [ref["message_id"] for ref in initial["relevant_message_refs"]] == [first["id"], latest["id"]]
    assert [ref["sequence"] for ref in initial["relevant_message_refs"]] == [1, 2]
    with dispatch.sessions.begin() as db:
        db.get(ConversationMessage, first["id"]).text = "Maximum three pages."
    with pytest.raises(CoworkerError) as denied:
        dispatch.dispatch(owner, conversation["id"], latest["id"], expected_sequence=2,
                          reviewed_brief=draft, expected_digest=initial["canonical_digest"])
    assert denied.value.code == "task_brief_digest_mismatch"
    with dispatch.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun)) == 0
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 0
    updated = preview(draft)
    result, created = dispatch.dispatch(owner, conversation["id"], latest["id"], expected_sequence=2,
                                        reviewed_brief=draft, expected_digest=updated["canonical_digest"])
    assert created
    assert container.agent.worker_run(result["run_id"])["reviewed_brief"]["relevant_message_refs"] == updated["relevant_message_refs"]
    with dispatch.sessions.begin() as db:
        db.delete(db.get(ConversationMessage, first["id"]))
    with pytest.raises(CoworkerError):
        container.agent.worker_run(result["run_id"])


def test_message_reference_digest_keeps_historical_payload_and_binds_new_refs():
    payload = {"objective": "Create a report", "constraints": [], "deliverables": ["Report"],
               "source_ids": [], "output_language": "auto"}
    binding = {"owner_id": "owner", "conversation_id": "conversation",
               "message_id": "message", "sequence": 1}
    old_data = {"schema_version": 1, "brief": payload, "source_pins": [], "project_context": {},
                "owner": "owner", "conversation": "conversation", "message": "message", "sequence": 1}
    old_digest = sha256(json.dumps(old_data, sort_keys=True, ensure_ascii=False,
                                  separators=(",", ":")).encode("utf-8")).hexdigest()
    assert canonical_brief_digest(TaskBrief.model_validate(payload), [], {}, **binding) == old_digest
    explicit_empty = TaskBrief.model_validate({**payload, "relevant_message_ids": []})
    assert canonical_brief_digest(explicit_empty, [], {}, **binding, relevant_message_refs=[]) != old_digest
    identifier = str(uuid4())
    explicit = TaskBrief.model_validate({**payload, "relevant_message_ids": [identifier]})
    refs = [{"message_id": identifier, "sequence": 1, "text_sha256": "a" * 64}]
    digest = canonical_brief_digest(explicit, [], {}, **binding, relevant_message_refs=refs)
    assert canonical_brief_digest(explicit, [], {}, **binding,
                                  relevant_message_refs=[{**refs[0], "sequence": 2}]) != digest
    assert canonical_brief_digest(explicit, [], {}, **binding,
                                  relevant_message_refs=[{**refs[0], "text_sha256": "b" * 64}]) != digest
    with pytest.raises(ValueError):
        canonical_brief_digest(explicit, [], {}, **binding, relevant_message_refs=[])


def test_model_invented_message_id_fails_without_admission(container):
    owner, conversation, messages, service, dispatch = setup(container, "invented-message")
    item = append(messages, owner, conversation, "Prepare a sales report.", "origin")

    class InventedPlanner:
        async def propose_task_brief(self, history, source_ids):
            proposed = TaskBrief.model_validate({
                **brief().model_dump(mode="json"), "relevant_message_ids": [str(uuid4())],
            })
            return TaskBriefSuggestion(state="ready", brief=proposed), 10

    service.model = InventedPlanner()
    with pytest.raises(CoworkerError) as denied:
        asyncio.run(service.propose(owner, conversation["id"], item["id"], expected_sequence=1))
    assert denied.value.code == "task_brief_message_invalid"
    with dispatch.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun)) == 0
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 0


def test_answer_reference_is_scoped_bounded_and_never_authorizes_work(container):
    owner, conversation, messages, service, _ = setup(container, "turn-reference")
    first = append(messages, owner, conversation, "Summarize the notes", "first-message")
    second = append(messages, owner, conversation, "Use that format", "second-message")
    calls = []

    class Planner:
        async def propose_task_brief(self, history, source_ids):
            calls.append(history)
            return TaskBriefSuggestion(state="ready", brief=brief()), 10

    service.model = Planner()

    def propose(reference):
        return asyncio.run(service.propose(
            owner, conversation["id"], second["id"], expected_sequence=2, reference_message_id=reference,
        ))

    for missing in (first["id"], str(uuid4())):
        assert propose(missing)["state"] == "needs_input"
    assert not calls
    with service.sessions.begin() as db:
        row = db.get(ConversationMessage, first["id"])
        row.assistant_reply = {"state": "completed", "text": "Private excerpt", "sources": [{"source_id": "src-1"}]}
    preview = propose(first["id"])
    assert preview["state"] == "ready"
    assert calls[0][0]["referenced_answer"] is True and "Private excerpt" not in json.dumps(calls)
    assert preview["brief"]["relevant_message_ids"] == [first["id"], second["id"]]
    with service.sessions() as db:
        assert not db.scalar(select(func.count()).select_from(AgentRun))
    for i in range(12):
        second = append(messages, owner, conversation, "More context", f"context-{i}")
    response = asyncio.run(service.propose(
        owner, conversation["id"], second["id"], expected_sequence=14, reference_message_id=first["id"],
    ))
    assert response["state"] == "needs_input" and len(calls) == 1


def test_revision_proposal_names_only_current_selected_artifacts_and_binds_arabic_email(container):
    owner, conversation, messages, service, dispatch = setup(container, "revision-catalog")
    settings = replace(service.settings, context_retrieval_enabled=True, deepseek_api_key="test-key")
    service.settings = messages.settings = dispatch.settings = settings
    report_id, email_id, stale_id, other_id, secret_id = (uuid4() for _ in range(5))
    other_owner = account(container, "revision-catalog-other")
    report_body = "নাদিয়া রহমান, ৪৮,৫০০ টাকা, ১৭ ডিসেম্বর ২০২৬".encode()
    email_body = b"Nadia Rahman, BDT 48,500, 17 December 2026"
    entries = [
        (report_id, owner, "বাংলা প্রতিবেদন.docx", report_body),
        (email_id, owner, "team-email.txt", email_body),
        (stale_id, owner, "expired-source.txt", b"Expired"),
        (other_id, other_owner, "foreign-private.txt", b"Foreign"),
        (secret_id, owner, "password=synthetic-secret-value.txt", b"Synthetic label redaction"),
    ]
    with service.sessions.begin() as db:
        for identifier, source_owner, filename, content in entries:
            db.add(Artifact(id=str(identifier), owner_id=source_owner, filename=filename,
                            content_type="text/plain", object_key=f"catalog-private/{identifier}",
                            sha256=sha256(content).hexdigest(), byte_size=len(content),
                            expires_at=utcnow() + timedelta(days=1)))
    messages.append_message(owner, conversation["id"], MessageCreate(
        text="বাংলা রিপোর্ট ও ইংরেজি ইমেইল লিখো, পাঠাবে না।",
        client_request_key="catalog-original-message", selected_resource_ids=[report_id, stale_id, secret_id]))
    with service.sessions.begin() as db:
        db.get(Artifact, str(stale_id)).expires_at = utcnow() - timedelta(seconds=1)
    latest, _ = messages.append_message(owner, conversation["id"], MessageCreate(
        text="আগের রিপোর্টটা রেখো। শুধু ইমেইলটা আরবিতে লিখো।",
        client_request_key="catalog-arabic-revision", selected_resource_ids=[email_id]))
    calls = []

    def respond(request):
        body = json.loads(json.loads(request.content)["messages"][1]["content"])
        calls.append(body)
        assert body["allowed_source_ids"] == [str(email_id), str(report_id), str(secret_id)]
        assert body["history"][0]["source_ids"] == [str(report_id), str(secret_id)]
        assert body["history"][-1]["source_ids"] == [str(email_id)]
        labels = body["history"][-1]["artifact_source_labels"]
        assert labels[str(email_id)] == "team-email.txt"
        assert labels[str(report_id)] == "বাংলা প্রতিবেদন.docx"
        assert "synthetic-secret-value" not in labels[str(secret_id)]
        assert "REDACTED" in labels[str(secret_id)]
        assert str(other_id) not in labels and str(stale_id) not in labels
        serialized = json.dumps(body, ensure_ascii=False)
        assert "catalog-private/" not in serialized and "foreign-private.txt" not in serialized
        assert "expired-source.txt" not in serialized and email_body.decode() not in serialized
        suggestion = TaskBriefSuggestion(state="ready", brief=TaskBrief(
            objective="Revise the selected original email into Arabic only",
            constraints=["Keep the report unchanged", "Do not send the email"],
            deliverables=["Team email"], output_language="ar", interaction_language="bn",
            deliverable_languages={"Team email": "ar"}, source_ids=[email_id]))
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"content": suggestion.model_dump_json()}}],
            "usage": {"total_tokens": 100},
        })

    service.model = DeepSeekAgentPlanner(settings, transport=httpx.MockTransport(respond))
    preview = asyncio.run(service.propose(owner, conversation["id"], latest["id"], expected_sequence=2))
    assert len(calls) == 1 and preview["state"] == "ready"
    assert preview["brief"]["deliverables"] == ["Team email"]
    assert preview["brief"]["deliverable_languages"] == {"Team email": "ar"}
    assert [pin["resource_id"] for pin in preview["selected_sources"]] == [str(email_id)]
    assert preview["selected_sources"][0]["sha256"] == sha256(email_body).hexdigest()
    with service.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun)) == 0
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 0
    run, created = dispatch.dispatch(owner, conversation["id"], latest["id"], expected_sequence=2,
                                     output_language="ar", reviewed_brief=TaskBrief.model_validate(preview["brief"]),
                                     expected_digest=preview["canonical_digest"])
    assert created
    worker = container.agent.worker_run(run["run_id"])
    assert worker["artifact_ids"] == [str(email_id)]
    assert worker["reviewed_brief"]["brief"]["deliverable_languages"] == {"Team email": "ar"}
    with service.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 1
        assert db.get(Artifact, str(report_id)).sha256 == sha256(report_body).hexdigest()
        assert db.get(Artifact, str(email_id)).sha256 == sha256(email_body).hexdigest()


@pytest.mark.parametrize("change", ["expiry", "digest"])
def test_revision_proposal_rejects_changed_current_artifact_before_inference(container, change):
    owner, conversation, messages, service, _ = setup(container, "revision-source-" + change)
    source_id = uuid4()
    data = b"Original draft"
    with service.sessions.begin() as db:
        db.add(Artifact(id=str(source_id), owner_id=owner, filename="original-email.txt",
                        content_type="text/plain", object_key=str(source_id),
                        sha256=sha256(data).hexdigest(), byte_size=len(data),
                        expires_at=utcnow() + timedelta(days=1)))
    latest, _ = messages.append_message(owner, conversation["id"], MessageCreate(
        text="Translate the selected email into Arabic.", client_request_key="revision-source",
        selected_resource_ids=[source_id]))
    with service.sessions.begin() as db:
        artifact = db.get(Artifact, str(source_id))
        if change == "expiry":
            artifact.expires_at = utcnow() - timedelta(seconds=1)
        else:
            artifact.sha256 = "f" * 64

    class NoInference:
        async def propose_task_brief(self, history, source_ids):
            raise AssertionError("Changed current source must not reach inference")

    service.model = NoInference()
    with pytest.raises(CoworkerError) as caught:
        asyncio.run(service.propose(owner, conversation["id"], latest["id"], expected_sequence=1))
    assert caught.value.code == "context_sources_changed"
    with service.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun)) == 0
        assert db.scalar(select(func.count()).select_from(ProviderLease)) == 0


def test_task_brief_body_filters_unoffered_artifact_labels_and_preserves_legacy_turn_shape():
    history = [
        {"sequence": 1, "text": "Revise the email", "source_ids": ["allowed", "outside"],
         "artifact_source_labels": {"allowed": "email.txt", "outside": "private.txt"}},
        {"sequence": 2, "text": "Arabic only", "source_ids": []},
    ]
    payload = json.loads(task_brief_body(history, ["allowed"]))
    assert payload["history"][0]["artifact_source_labels"] == {"allowed": "email.txt"}
    assert payload["history"][0]["source_ids"] == ["allowed"]
    assert payload["history"][1] == history[1]
    assert history[0]["artifact_source_labels"]["outside"] == "private.txt"


@pytest.mark.parametrize("instruction,output_language,interaction_language", [
    (
        "মায়াকে ৩১ ডিসেম্বর ২০২৬-এর মধ্যে ৩০০ টাকা দেওয়ার কথা মনে করিয়ে দেওয়ার জন্য ইংরেজিতে একটি খসড়া লিখুন। পাঠাবেন না।",
        "en", "bn",
    ),
    (
        "Redacta un borrador en árabe para recordarle a Maya que pague 300 BDT antes del 31 de diciembre de 2026. No enviar.",
        "ar", "es",
    ),
])
def test_reviewed_unsent_reminder_draft_keeps_one_run_and_language_binding(
    container, instruction, output_language, interaction_language,
):
    owner, conversation, messages, service, dispatch = setup(container, "reviewed-reminder")
    item = append(messages, owner, conversation, instruction, "reviewed-reminder")
    reviewed = TaskBrief(
        objective=instruction, deliverables=["Private reminder draft"],
        constraints=["Do not send"], output_language=output_language,
        interaction_language=interaction_language,
    )
    preview = service.validate(owner, conversation["id"], item["id"], expected_sequence=1,
                               brief=reviewed)
    with dispatch.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun)) == 0
    options = dict(expected_sequence=1, reviewed_brief=reviewed,
                   expected_digest=preview["canonical_digest"], output_language=output_language)
    first, created = dispatch.dispatch(owner, conversation["id"], item["id"], **options)
    second, replay_created = dispatch.dispatch(owner, conversation["id"], item["id"], **options)
    assert created and not replay_created
    assert first["run_id"] == second["run_id"]
    worker = container.agent.worker_run(first["run_id"])
    assert worker["goal"] == instruction
    assert worker["output_language"] == output_language
    assert worker["reviewed_brief"]["brief"]["interaction_language"] == interaction_language
    with dispatch.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun)) == 1
        assert db.scalar(select(func.count()).select_from(AgentOutbox)) == 1
        assert db.get(AgentRun, first["run_id"]).action_ids == []


def test_legacy_reviewed_task_rechecks_selected_artifact_before_draft_commit(container):
    """Omitted memory selection must not disable source-version revalidation."""
    from services.coworker.models import Step
    from services.coworker.schemas import TaskCreate

    owner, conversation, messages, service, dispatch = setup(container, "legacy-artifact-commit")
    settings = replace(service.settings, context_retrieval_enabled=True)
    for target in (service, dispatch, container.agent, container.repository, container.context, container.memory):
        target.settings = settings
    artifact = Artifact(
        id=str(uuid4()), owner_id=owner, filename="selected-draft.txt",
        content_type="text/plain", object_key="private/selected-draft",
        sha256=sha256(b"Approved draft.").hexdigest(), byte_size=len(b"Approved draft."),
        expires_at=utcnow() + timedelta(days=1),
    )
    with dispatch.sessions.begin() as db:
        db.add(artifact)
    item, _ = messages.append_message(owner, conversation["id"], MessageCreate(
        text="Revise the selected document.", client_request_key="legacy-artifact-input",
        selected_resource_ids=[UUID(artifact.id)],
    ))
    reviewed = TaskBrief(objective="Revise the selected document", source_ids=[UUID(artifact.id)],
                         deliverables=["Edited document"], output_language="en")
    preview = service.validate(owner, conversation["id"], item["id"], expected_sequence=1, brief=reviewed)
    run, _ = dispatch.dispatch(owner, conversation["id"], item["id"], expected_sequence=1,
                               reviewed_brief=reviewed, expected_digest=preview["canonical_digest"])
    run_id = run["run_id"]
    ordinal = container.agent.append_v3_step(owner, run_id, "document.create", reviewed.objective)
    invocation = container.agent.invocation_for_step(run_id, ordinal)
    args = invocation["arguments"]
    task, _ = container.repository.create_task(
        owner, TaskCreate(skill_id="document", instruction=args["instruction"], notes=args["notes"],
                          document_ids=args["document_ids"], output_language=args["output_language"]),
        f"agent:{run_id}:{ordinal}", enqueue=False, agent_run_id=run_id, agent_step_id=invocation["step_id"],
    )
    container.repository.begin_phase(task["id"], "draft", "Preparing draft")
    # Model inference may already have read the still-valid selected text.
    with dispatch.sessions.begin() as db:
        db.get(Artifact, artifact.id).expires_at = utcnow() - timedelta(seconds=1)
    with pytest.raises(CoworkerError) as denied:
        container.repository.save_step(task["id"], "draft", {"draft": {"text": "Stale output"}})
    assert denied.value.code == "context_sources_changed"
    with dispatch.sessions() as db:
        assert db.get(Step, (task["id"], "draft")) is None
