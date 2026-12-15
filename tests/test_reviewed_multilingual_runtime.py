"""Regression for language-bound durable reviewed tasks, using actual repositories."""
from uuid import uuid4

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("temporalio")

from sqlalchemy import select

from services.coworker.agent_schemas import AgentRunCreate
from services.coworker.errors import CoworkerError
from services.coworker.models import AgentRun, AgentStep, Artifact, Task, ToolInvocation, ToolReceipt
from tests.test_context_memory import container, enable_pa04, owner


def test_reviewed_language_binding_is_authoritative_and_durable(container):
    enable_pa04(container)
    actor = owner(container)
    run, _ = container.agent.create(actor, AgentRunCreate(
        goal="Prepare decisions and an unsent team email", output_language="auto",
    ), "reviewed-language-regression")
    run_id = run["id"]
    with container.repository.sessions.begin() as db:
        db.get(AgentRun, run_id).reviewed_brief = {"brief": {
            "objective": "Prepare decisions and an unsent team email",
            "deliverables": ["Decision brief", "Team email"],
            "output_language": "auto",
            "deliverable_languages": {"Decision brief": "bn", "Team email": "en"},
        }}
    with pytest.raises(CoworkerError) as caught:
        container.agent.append_v3_step(actor, run_id, "document.create", "Decision brief",
                                       output_language="fr")
    assert caught.value.code == "reviewed_language_mismatch"
    first = container.agent.append_v3_step(actor, run_id, "document.create", "Decision brief")
    assert first == 1
    with pytest.raises(CoworkerError) as caught:
        container.agent.append_v3_step(actor, run_id, "meeting.prepare", "Decision brief")
    assert caught.value.code == "reviewed_deliverable_duplicate"
    second = container.agent.append_v3_step(actor, run_id, "email.draft", "Team email")
    assert second == 2
    with container.repository.sessions() as db:
        steps = db.scalars(select(AgentStep).where(AgentStep.run_id == run_id)
                           .order_by(AgentStep.ordinal)).all()
        assert [step.input["reviewed_deliverable"] for step in steps] == ["Decision brief", "Team email"]
        invocations = [db.scalar(select(ToolInvocation).where(ToolInvocation.step_id == step.id))
                       for step in steps]
        assert [item.arguments["output_language"] for item in invocations] == ["bn", "en"]
    assert not container.agent.v3_can_complete(run_id)


@pytest.mark.parametrize("summary,artifact_owners,expected", [
    ({"artifact_count": 1}, [], False),
    ({"artifact_count": 2}, ["owner"], False),
    ({"artifact_count": 1}, ["other"], False),
    ({"artifact_count": True}, ["owner"], False),
    ({"artifact_count": 1.0}, ["owner"], False),
    ({"artifact_count": "1"}, ["owner"], False),
    ([], ["owner"], False),
    ({"artifact_count": 1}, ["owner"], True),
    ({"artifact_count": 2}, ["owner", "owner"], True),
])
def test_reviewed_completion_requires_persisted_owner_bound_artifacts(
    container, summary, artifact_owners, expected,
):
    # Synthetic completion evidence isolates the repository invariant; no
    # provider, external send, or object-storage operation is performed.
    enable_pa04(container)
    actor = owner(container)
    foreign = owner(container, "other")
    run, _ = container.agent.create(actor, AgentRunCreate(
        goal="Prepare decisions and an unsent team email", output_language="auto",
    ), "reviewed-artifact-evidence")
    run_id = run["id"]
    with container.repository.sessions.begin() as db:
        db.get(AgentRun, run_id).reviewed_brief = {"brief": {
            "objective": "Prepare decisions and an unsent team email",
            "deliverables": ["Decision brief", "Team email"],
            "output_language": "auto",
            "deliverable_languages": {"Decision brief": "bn", "Team email": "en"},
        }}
    container.agent.append_v3_step(actor, run_id, "document.create", "Decision brief")
    container.agent.append_v3_step(actor, run_id, "email.draft", "Team email")
    with container.repository.sessions.begin() as db:
        saved = db.get(AgentRun, run_id)
        steps = db.scalars(select(AgentStep).where(
            AgentStep.run_id == run_id,
        ).order_by(AgentStep.ordinal)).all()
        for index, (step, language) in enumerate(zip(steps, ("bn", "en"), strict=True)):
            invocation = db.scalar(select(ToolInvocation).where(
                ToolInvocation.step_id == step.id,
            ))
            task_id = str(uuid4())
            db.add(Task(
                id=task_id, owner_id=actor, workspace_id=saved.workspace_id,
                idempotency_key=f"reviewed-artifact-{index}", fingerprint="a" * 64,
                instruction=step.input["reviewed_deliverable"], notes="",
                output_language=language, state="completed", phase="completed",
                agent_run_id=run_id, agent_step_id=step.id,
                deadline_at=saved.deadline_at,
            ))
            db.flush()
            step.state = invocation.state = "completed"
            db.add(ToolReceipt(
                invocation_id=invocation.id, run_id=run_id, owner_id=actor,
                tool_name=invocation.tool_name, status="completed",
                resource_type="task", resource_id=task_id,
                summary=summary if index == 0 else {"artifact_count": 1},
            ))
            for position, artifact_owner in enumerate(artifact_owners if index == 0 else ["owner"]):
                artifact_id = str(uuid4())
                db.add(Artifact(
                    id=artifact_id, owner_id=actor if artifact_owner == "owner" else foreign,
                    task_id=task_id, filename=f"output-{position}.txt",
                    content_type="text/plain", object_key=f"test/{artifact_id}",
                    sha256="b" * 64, byte_size=1,
                ))
    assert container.agent.v3_can_complete(run_id) is expected
