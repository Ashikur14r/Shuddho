from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
import time
from uuid import uuid4
import pytest
pytest.importorskip("sqlalchemy", reason="Install the coworker extra for CW-11 tests")
pytest.importorskip("temporalio", reason="Install the coworker extra for CW-11 tests")

from sqlalchemy import select

from services.coworker.agent_schemas import AgentPlanStep, AgentRunCreate
from services.coworker.auth import Principal
from services.coworker.config import Settings
from services.coworker.container import Container
from services.coworker.errors import CoworkerError
from services.coworker.migrate import upgrade
from services.coworker.models import (
    AgentOutbox, AgentRun, AgentStep, Outbox, ReviewedSkillPublication,
    ReviewedSkillRegistryEvent, Step, Task, ToolInvocation, ToolReceipt,
    WorkerClaim, WorkerInstance, utcnow,
)
from services.coworker.task_workflow_versions import PRE_FENCE_REVIEWED_RESEARCH_WORKFLOW_VERSION
from services.coworker.reviewed_skill_registry import (
    REVIEWED_RESEARCH_SKILL,
    REVIEWED_RESEARCH_TASK_WORKFLOW_VERSION,
    build_reviewed_publication,
)
from services.coworker.schemas import ResearchOptions, TaskCreate

ISSUER = "https://identity.example.test/auth/v1"
REV_A = "a" * 40
REV_B = "b" * 40


@pytest.fixture
def container(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'cw11.sqlite3'}",
        auth_issuer=ISSUER,
        environment="development",
        storage_backend="local",
        local_storage_path=tmp_path / "objects",
        source_revision=REV_A,
        task_queue="cw11-test-queue",
        agent_runtime_enabled=True,
        research_services_enabled=True,
        agent_reviewed_research_skill_enabled=True,
        search_provider="tavily",
        search_api_key="fixture-only-search-key",
    )
    upgrade(settings.database_url)
    value = Container.create(settings)
    yield value
    value.repository.sessions.kw["bind"].dispose()


def account(container, subject="alice"):
    return container.repository.ensure_account(
        Principal(ISSUER, subject, int(time.time()) + 3600)
    )["account_id"]


def worker(container, revision: str):
    if revision == (container.settings.source_revision or "unknown"):
        worker_id = container.repository.register_worker(
            task_queue=container.settings.task_queue,
            source_revision=revision,
        )
        assert container.repository.heartbeat_worker(worker_id) == "running"
        return worker_id

    # Model a pre-existing legacy worker row written by a binary that predates
    # the current registration attestation. Production PostgreSQL blocks new
    # inserts from such binaries; SQLite fixtures let fleet/drain logic inspect
    # the persisted legacy state directly.
    worker_id = str(uuid4())
    with container.repository.sessions.begin() as db:
        db.add(WorkerInstance(
            id=worker_id,
            task_queue=container.settings.task_queue,
            source_revision=revision,
            state="running",
            heartbeat_at=utcnow(),
        ))
    return worker_id


def publish(container, version: str, *, source_revision: str = REV_A, rollback_target: str | None = None):
    publication = build_reviewed_publication(
        skill_name=REVIEWED_RESEARCH_SKILL,
        publication_version=version,
        task_workflow_version=REVIEWED_RESEARCH_TASK_WORKFLOW_VERSION,
        source_revision=source_revision,
        rollback_target_version=rollback_target,
    )
    return container.repository.publish_reviewed_skill(
        publication,
        actor_reference="cw11-test-operator",
        reason="CW-11 registry regression fixture",
    )


def reviewed_task(container, owner: str, key: str):
    run, _ = container.agent.create(
        owner,
        AgentRunCreate(goal="Research public evidence.", output_language="en"),
        key + "-run",
        tool_allowlist=["research.search"],
    )
    plan = container.agent.save_plan(owner, run["id"], [AgentPlanStep(
        tool="research.search",
        arguments={
            "instruction": "Research public evidence.",
            "notes": "",
            "document_ids": [],
            "output_language": "en",
            "query": "reliable public sources",
            "time_range": "any",
        },
    )])
    task, _ = container.repository.create_task(
        owner,
        TaskCreate(
            skill_id="research",
            instruction="Research public evidence.",
            research=ResearchOptions(query="reliable public sources"),
        ),
        key,
        enqueue=False,
        agent_run_id=run["id"],
        agent_step_id=plan["tool_invocations"][0]["step_id"],
    )
    return task


def test_registry_event_maps_reserved_metadata_column_without_reserved_orm_attribute(container):
    """Keep the legacy SQL column while avoiding SQLAlchemy's reserved attribute name."""
    assert ReviewedSkillRegistryEvent.__table__.c.metadata.name == "metadata"
    with container.repository.sessions.begin() as db:
        db.add(
            ReviewedSkillRegistryEvent(
                id="registry-event-metadata-regression",
                skill_name=REVIEWED_RESEARCH_SKILL,
                event_type="test_metadata",
                actor_reference="cw11-test-operator",
                reason="reserved ORM name regression",
                event_metadata={"revision": REV_A},
            )
        )

    history = container.repository.reviewed_control_history(limit=1)
    assert history[0]["event_type"] == "test_metadata"
    assert history[0]["metadata"] == {"revision": REV_A}


def test_publication_is_source_bound_and_not_auto_selected(container):
    mismatched = build_reviewed_publication(
        skill_name=REVIEWED_RESEARCH_SKILL,
        publication_version="research_reviewed_mismatch",
        task_workflow_version=REVIEWED_RESEARCH_TASK_WORKFLOW_VERSION,
        source_revision=REV_B,
    )
    with pytest.raises(CoworkerError) as blocked:
        container.repository.publish_reviewed_skill(
            mismatched,
            actor_reference="cw11-test-operator",
            reason="must reject source mismatch",
        )
    assert blocked.value.code == "skill_worker_revision_mismatch"

    worker(container, REV_A)
    publish(container, "research_reviewed_unselected", source_revision=REV_A)
    assert container.repository.selected_reviewed_skill(REVIEWED_RESEARCH_SKILL) is None
    publications = container.repository.list_reviewed_publications()
    assert publications[0]["publication_version"] == "research_reviewed_unselected"
    assert publications[0]["state"] == "published"
    with container.repository.sessions() as db:
        events = db.scalars(select(ReviewedSkillRegistryEvent)).all()
        assert [event.event_type for event in events] == ["publication_published"]


def test_selection_requires_compatible_fleet_and_never_auto_selects(container):
    old = worker(container, REV_B)
    publish(container, "research_reviewed_v0", source_revision=REV_A)
    with pytest.raises(CoworkerError) as blocked:
        container.repository.select_reviewed_skill(
            REVIEWED_RESEARCH_SKILL,
            "research_reviewed_v0",
            actor_reference="cw11-test-operator",
            reason="blocked mixed-version selection",
            worker_source_revision=REV_A,
        )
    assert blocked.value.code == "worker_fleet_incompatible"

    container.repository.mark_worker_drained(old)
    new = worker(container, REV_A)
    selected = container.repository.select_reviewed_skill(
        REVIEWED_RESEARCH_SKILL,
        "research_reviewed_v0",
        actor_reference="cw11-test-operator",
        reason="initial compatible selection",
        worker_source_revision=REV_A,
    )
    assert selected["publication_version"] == "research_reviewed_v0"
    assert container.repository.selected_reviewed_skill(REVIEWED_RESEARCH_SKILL)["publication_version"] == "research_reviewed_v0"
    with container.repository.sessions() as db:
        events = db.scalars(select(ReviewedSkillRegistryEvent).order_by(ReviewedSkillRegistryEvent.created_at)).all()
        assert [event.event_type for event in events] == [
            "publication_published", "worker_drained", "publication_selected",
        ]
    assert new


def test_worker_registration_fences_legacy_revision_and_allows_candidate_rollout(container):
    old_worker = worker(container, REV_A)
    publish(container, "research_registration_fence_v0", source_revision=REV_A)
    container.repository.select_reviewed_skill(
        REVIEWED_RESEARCH_SKILL,
        "research_registration_fence_v0",
        actor_reference="cw11-test-operator",
        reason="seed the currently selected release",
        worker_source_revision=REV_A,
    )

    # A legacy revision cannot be introduced through the current runtime's
    # registration path after selection.
    with pytest.raises(CoworkerError) as blocked:
        container.repository.register_worker(
            task_queue=container.settings.task_queue,
            source_revision=REV_B,
        )
    assert blocked.value.code == "worker_fleet_incompatible"
    assert {
        row["source_revision"]
        for row in container.repository.worker_inventory(
            task_queue=container.settings.task_queue,
        )
    } == {REV_A}

    # A candidate deployment must be able to start while the old publication
    # remains selected; selection is the later gate that requires old workers
    # to finish draining before the new revision can be selected.
    container.settings = replace(container.settings, source_revision=REV_B)
    container.repository.settings = container.settings
    candidate_worker = container.repository.register_worker(
        task_queue=container.settings.task_queue,
        source_revision=REV_B,
    )
    assert container.repository.heartbeat_worker(candidate_worker) == "running"
    publish(container, "research_registration_fence_v1", source_revision=REV_B)

    with pytest.raises(CoworkerError) as mixed_fleet:
        container.repository.select_reviewed_skill(
            REVIEWED_RESEARCH_SKILL,
            "research_registration_fence_v1",
            actor_reference="cw11-test-operator",
            reason="candidate must wait for old worker drain",
            worker_source_revision=REV_B,
        )
    assert mixed_fleet.value.code == "worker_fleet_incompatible"
    assert (
        container.repository.selected_reviewed_skill(REVIEWED_RESEARCH_SKILL)["publication_version"]
        == "research_registration_fence_v0"
    )

    container.repository.request_worker_drain(
        task_queue=container.settings.task_queue,
        source_revision=REV_A,
        actor_reference="cw11-test-operator",
        reason="Drain the old revision before switching the selected publication",
    )
    container.repository.mark_worker_drained(old_worker)
    selected = container.repository.select_reviewed_skill(
        REVIEWED_RESEARCH_SKILL,
        "research_registration_fence_v1",
        actor_reference="cw11-test-operator",
        reason="select after explicit old worker drain",
        worker_source_revision=REV_B,
    )
    assert selected["publication_version"] == "research_registration_fence_v1"

    # The deployment-attested source revision is global, even for queues
    # without a reviewed selection.
    queue = "cw11-unrelated-queue"
    before = container.repository.worker_inventory(task_queue=queue)
    with pytest.raises(CoworkerError) as blocked:
        container.repository.register_worker(task_queue=queue, source_revision=REV_A)
    assert blocked.value.code == "worker_fleet_incompatible"
    assert container.repository.worker_inventory(task_queue=queue) == before

    unrelated = container.repository.register_worker(task_queue=queue, source_revision=REV_B)
    assert container.repository.heartbeat_worker(unrelated) == "running"
    assert any(
        row["id"] == unrelated and row["source_revision"] == REV_B
        for row in container.repository.worker_inventory(task_queue=queue)
    )


def test_selected_publication_remains_the_agent_gate_after_feature_flag_off(container):
    worker(container, REV_A)
    publish(container, "research_reviewed_flag_off", source_revision=REV_A)
    container.repository.select_reviewed_skill(
        REVIEWED_RESEARCH_SKILL,
        "research_reviewed_flag_off",
        actor_reference="cw11-test-operator",
        reason="registry replaces mutable admission flag",
        worker_source_revision=REV_A,
    )
    disabled = replace(
        container.settings,
        agent_reviewed_research_skill_enabled=False,
    )
    container.settings = disabled
    container.repository.settings = disabled
    container.agent.settings = disabled
    owner = account(container, "flag-off")
    task = reviewed_task(container, owner, "flag-off-research")
    assert task["workflow_version"] == "work_research_reviewed_v2"
    container.repository.worker_task(task["id"], False)


def test_normal_selection_preserves_old_publication_but_rollback_revokes_it(container):
    worker(container, REV_A)
    publish(container, "research_reviewed_v0", source_revision=REV_A)
    publish(container, "research_reviewed_v1", source_revision=REV_A, rollback_target="research_reviewed_v0")

    container.repository.select_reviewed_skill(
        REVIEWED_RESEARCH_SKILL, "research_reviewed_v0",
        actor_reference="cw11-test-operator", reason="select baseline",
        worker_source_revision=REV_A,
    )
    container.repository.select_reviewed_skill(
        REVIEWED_RESEARCH_SKILL, "research_reviewed_v1",
        actor_reference="cw11-test-operator", reason="select candidate",
        worker_source_revision=REV_A,
    )
    with container.repository.sessions() as db:
        assert db.scalar(select(ReviewedSkillPublication).where(
            ReviewedSkillPublication.publication_version == "research_reviewed_v0"
        )).state == "published"

    owner = account(container)
    task = reviewed_task(container, owner, "rollback-bound-task")
    with container.repository.sessions() as db:
        pinned = db.get(Step, (task["id"], "reviewed_skill_identity")).output
    assert pinned["publication_version"] == "research_reviewed_v1"

    container.repository.rollback_reviewed_skill(
        REVIEWED_RESEARCH_SKILL,
        "research_reviewed_v0",
        actor_reference="cw11-test-operator",
        reason="candidate rollback",
        worker_source_revision=REV_A,
    )
    with container.repository.sessions() as db:
        v1 = db.scalar(select(ReviewedSkillPublication).where(
            ReviewedSkillPublication.publication_version == "research_reviewed_v1"
        ))
        assert v1.state == "rolled_back"
    with pytest.raises(CoworkerError) as denied:
        container.repository.worker_task(task["id"], False)
    assert denied.value.code == "skill_manifest_unreviewed"


def test_selected_publication_revocation_fails_closed_until_explicit_reselection(container):
    worker(container, REV_A)
    publish(container, "research_revoke_baseline", source_revision=REV_A)
    publish(
        container,
        "research_revoke_candidate",
        source_revision=REV_A,
        rollback_target="research_revoke_baseline",
    )
    container.repository.select_reviewed_skill(
        REVIEWED_RESEARCH_SKILL,
        "research_revoke_candidate",
        actor_reference="cw11-test-operator",
        reason="select candidate before revocation",
        worker_source_revision=REV_A,
    )

    owner = account(container, "selected-revocation")
    pinned_task = reviewed_task(container, owner, "selected-revocation-task")
    with container.repository.sessions() as db:
        pinned = db.get(
            Step, (pinned_task["id"], "reviewed_skill_identity"),
        ).output
    assert pinned["publication_version"] == "research_revoke_candidate"

    revoked = container.repository.revoke_reviewed_skill(
        REVIEWED_RESEARCH_SKILL,
        "research_revoke_candidate",
        actor_reference="cw11-emergency-operator",
        reason="review evidence withdrawn",
    )
    assert revoked["state"] == "revoked"
    assert revoked["was_selected"] is True
    assert revoked["selection_generation"] == 2
    assert container.repository.selected_reviewed_skill(REVIEWED_RESEARCH_SKILL) is None

    # Revocation blocks a previously pinned task before paid-search credits
    # can be reserved, not merely when the next artifact is written.
    with pytest.raises(CoworkerError) as denied:
        container.repository.reserve_search(pinned_task["id"])
    assert denied.value.code == "skill_manifest_unreviewed"
    assert container.repository.step(pinned_task["id"], "search_attempt") is None

    # There is no automatic fallback. The operator must explicitly select
    # the previously declared baseline before new reviewed work can be admitted.
    blocked_owner = account(container, "blocked-admission")
    with pytest.raises(CoworkerError) as admission_blocked:
        reviewed_task(container, blocked_owner, "must-not-auto-fallback")
    assert admission_blocked.value.code == "skill_publication_unavailable"

    selected = container.repository.select_reviewed_skill(
        REVIEWED_RESEARCH_SKILL,
        "research_revoke_baseline",
        actor_reference="cw11-test-operator",
        reason="explicit recovery after revocation",
        worker_source_revision=REV_A,
    )
    assert selected["publication_version"] == "research_revoke_baseline"
    resumed_owner = account(container, "explicit-reselection-recovery")
    resumed_task = reviewed_task(container, resumed_owner, "explicit-reselection-task")
    with container.repository.sessions() as db:
        resumed_pin = db.get(
            Step, (resumed_task["id"], "reviewed_skill_identity"),
        ).output
    assert resumed_pin["publication_version"] == "research_revoke_baseline"

    with pytest.raises(CoworkerError) as old_task_denied:
        container.repository.worker_task(pinned_task["id"], False)
    assert old_task_denied.value.code == "skill_manifest_unreviewed"

    events = container.repository.reviewed_control_history(limit=20)
    revoked_events = [
        event for event in events
        if event["event_type"] == "publication_revoked"
    ]
    assert len(revoked_events) == 1
    assert revoked_events[0]["metadata"]["was_selected"] is True
    assert revoked_events[0]["reason"] == "review evidence withdrawn"


def test_task_version_pin_survives_selection_change_but_revocation_invalidates_only_that_version(container):
    worker(container, REV_A)
    publish(container, "research_pin_v0", source_revision=REV_A)
    publish(container, "research_pin_v1", source_revision=REV_A)
    container.repository.select_reviewed_skill(
        REVIEWED_RESEARCH_SKILL,
        "research_pin_v0",
        actor_reference="cw11-test-operator",
        reason="select first reviewed version",
        worker_source_revision=REV_A,
    )

    owner = account(container, "version-pinning")
    old_task = reviewed_task(container, owner, "version-pin-old-task")
    with container.repository.sessions() as db:
        old_pin = db.get(
            Step, (old_task["id"], "reviewed_skill_identity"),
        ).output
    assert old_pin["publication_version"] == "research_pin_v0"

    container.repository.select_reviewed_skill(
        REVIEWED_RESEARCH_SKILL,
        "research_pin_v1",
        actor_reference="cw11-test-operator",
        reason="select newer reviewed version",
        worker_source_revision=REV_A,
    )
    # A normal selection change must not rewrite the old task's immutable pin.
    with container.repository.sessions() as db:
        assert db.get(
            Step, (old_task["id"], "reviewed_skill_identity"),
        ).output == old_pin
    assert container.repository.worker_task(old_task["id"], False)["id"] == old_task["id"]
    assert container.repository.selected_reviewed_skill(
        REVIEWED_RESEARCH_SKILL,
    )["publication_version"] == "research_pin_v1"

    revoked = container.repository.revoke_reviewed_skill(
        REVIEWED_RESEARCH_SKILL,
        "research_pin_v0",
        actor_reference="cw11-emergency-operator",
        reason="old release review withdrawn",
    )
    assert revoked["was_selected"] is False
    assert container.repository.selected_reviewed_skill(
        REVIEWED_RESEARCH_SKILL,
    )["publication_version"] == "research_pin_v1"

    with pytest.raises(CoworkerError) as old_task_denied:
        container.repository.worker_task(old_task["id"], False)
    assert old_task_denied.value.code == "skill_manifest_unreviewed"


def test_worker_drain_stops_new_claims_and_requires_explicit_drained_state(container):
    old = worker(container, REV_B)
    new = worker(container, REV_A)
    assert container.repository.request_worker_drain(
        task_queue=container.settings.task_queue,
        source_revision=REV_B,
        actor_reference="cw11-test-operator",
        reason="mixed-version drain qualification",
    ) == 1
    assert container.repository.heartbeat_worker(old) == "draining"
    assert container.repository.claim_outbox(worker_id=old) == []
    with pytest.raises(CoworkerError) as incomplete:
        container.repository.assert_worker_drain_complete(
            task_queue=container.settings.task_queue,
            old_source_revision=REV_B,
        )
    assert incomplete.value.code == "worker_drain_incomplete"

    container.repository.mark_worker_drained(old)
    evidence = container.repository.assert_worker_drain_complete(
        task_queue=container.settings.task_queue,
        old_source_revision=REV_B,
    )
    assert evidence["verified"] is True
    with container.repository.sessions() as db:
        assert db.get(WorkerInstance, old).state == "drained"
        assert db.get(WorkerInstance, new).state == "running"


def test_registry_selection_and_rollback_block_claims_on_drained_rows(container):
    worker_id = worker(container, REV_A)
    worker(container, REV_A)  # Keep a fresh compatible worker in the fleet.
    target_version = "research_reviewed_claim_target"
    current_version = "research_reviewed_claim_current"
    publish(container, target_version)
    publish(
        container,
        current_version,
        rollback_target=target_version,
    )
    container.repository.select_reviewed_skill(
        REVIEWED_RESEARCH_SKILL,
        current_version,
        actor_reference="cw11-test-operator",
        reason="select current version before claim-fence regression",
        worker_source_revision=REV_A,
    )

    with container.repository.sessions.begin() as db:
        db.add(WorkerClaim(
            id=str(uuid4()),
            worker_id=worker_id,
            task_queue=container.settings.task_queue,
            claim_type="agent_dispatch",
            resource_id="active-claim-on-falsely-drained-worker",
            state="active",
            claimed_at=utcnow(),
        ))
        # Simulate a legacy worker binary bypassing the new repository guard.
        row = db.get(WorkerInstance, worker_id)
        assert row is not None
        row.state = "drained"
        row.drained_at = utcnow()

    with pytest.raises(CoworkerError) as selection_blocked:
        container.repository.select_reviewed_skill(
            REVIEWED_RESEARCH_SKILL,
            target_version,
            actor_reference="cw11-test-operator",
            reason="active claims must block selection even on drained rows",
            worker_source_revision=REV_A,
        )
    assert selection_blocked.value.code == "worker_claims_active"

    with pytest.raises(CoworkerError) as rollback_blocked:
        container.repository.rollback_reviewed_skill(
            REVIEWED_RESEARCH_SKILL,
            target_version,
            actor_reference="cw11-test-operator",
            reason="active claims must block rollback even on drained rows",
            worker_source_revision=REV_A,
        )
    assert rollback_blocked.value.code == "worker_claims_active"
    assert container.repository.selected_reviewed_skill(
        REVIEWED_RESEARCH_SKILL,
    )["publication_version"] == current_version


def test_active_task_dispatch_claim_blocks_drain_certification(container):
    worker_id = worker(container, REV_A)
    publication_version = "research_reviewed_claim_drain"
    publish(container, publication_version)
    container.repository.select_reviewed_skill(
        REVIEWED_RESEARCH_SKILL,
        publication_version,
        actor_reference="cw11-test-operator",
        reason="select publication for dispatch claim regression",
        worker_source_revision=REV_A,
    )
    owner = account(container)
    task = reviewed_task(container, owner, "active-dispatch-claim")
    with container.repository.sessions.begin() as db:
        db.add(Outbox(task_id=task["id"], delivered=False))

    assert container.repository.claim_outbox() == []
    assert container.repository.claim_outbox(worker_id=worker_id) == [task["id"]]
    assert container.repository.request_worker_drain(
        task_queue=container.settings.task_queue,
        source_revision=REV_A,
        actor_reference="cw11-test-operator",
        reason="verify active task dispatch is fenced by drain",
    ) == 1
    with pytest.raises(CoworkerError) as blocked:
        container.repository.mark_worker_drained(worker_id)
    assert blocked.value.code == "worker_claims_active"
    with pytest.raises(CoworkerError) as incomplete:
        container.repository.assert_worker_drain_complete(
            task_queue=container.settings.task_queue,
            old_source_revision=REV_A,
        )
    assert incomplete.value.code == "worker_drain_incomplete"
    with container.repository.sessions() as db:
        claims = db.scalars(select(WorkerClaim).where(
            WorkerClaim.worker_id == worker_id,
            WorkerClaim.state == "active",
        )).all()
        assert [(claim.claim_type, claim.resource_id) for claim in claims] == [
            ("task_dispatch", task["id"]),
        ]

    assert container.repository.complete_worker_claim(
        worker_id=worker_id, claim_type="task_dispatch", resource_id=task["id"],
    ) is True
    container.repository.mark_worker_drained(worker_id)
    evidence = container.repository.assert_worker_drain_complete(
        task_queue=container.settings.task_queue,
        old_source_revision=REV_A,
    )
    assert evidence["verified"] is True
    assert evidence["workers"][0]["active_claim_count"] == 0


def test_legacy_migration_is_atomic_and_requires_no_search_attempt(container):
    old = worker(container, REV_B)
    worker(container, REV_A)
    container.repository.mark_worker_drained(old)
    publish(container, "research_reviewed_v0", source_revision=REV_A)
    publish(container, "research_reviewed_v1", source_revision=REV_A, rollback_target="research_reviewed_v0")
    container.repository.select_reviewed_skill(
        REVIEWED_RESEARCH_SKILL, "research_reviewed_v1",
        actor_reference="cw11-test-operator", reason="migration target",
        worker_source_revision=REV_A,
    )
    owner = account(container)
    safe = reviewed_task(container, owner, "legacy-safe")
    blocked = reviewed_task(container, owner, "legacy-blocked")
    with container.repository.sessions.begin() as db:
        for task_id in (safe["id"], blocked["id"]):
            task = db.get(Task, task_id)
            task.workflow_version = PRE_FENCE_REVIEWED_RESEARCH_WORKFLOW_VERSION
            identity = db.get(Step, (task_id, "reviewed_skill_identity"))
            publication_id = identity.output["publication_id"]
            publication = db.get(ReviewedSkillPublication, publication_id)
            identity.output = {
                "name": "research",
                "version": "work_research_v1",
                "tool": "research.search",
                "tool_version": "1",
                "review_sha256": publication.review_sha256,
            }
        db.add(Step(task_id=blocked["id"], phase="search_attempt", output={"state": "prepared"}))

    container.repository.mark_worker_drained(old)
    with pytest.raises(CoworkerError) as atomic_block:
        container.repository.migrate_legacy_reviewed_tasks(
            task_queue=container.settings.task_queue,
            old_source_revision=REV_B,
            publication_version="research_reviewed_v1",
            actor_reference="cw11-test-operator",
            reason="atomic legacy migration",
        )
    assert atomic_block.value.code == "skill_migration_blocked"
    with container.repository.sessions() as db:
        assert db.get(Task, safe["id"]).workflow_version == PRE_FENCE_REVIEWED_RESEARCH_WORKFLOW_VERSION
        assert db.get(Task, blocked["id"]).workflow_version == PRE_FENCE_REVIEWED_RESEARCH_WORKFLOW_VERSION


@pytest.mark.parametrize(
    "unsafe_state",
    [
        "parent_outbox_delivered",
        "parent_outbox_attempted",
        "parent_outbox_leased",
        "missing_parent_outbox",
        "parent_run_running",
        "task_running",
        "invocation_started",
        "step_started",
        "step_already_linked",
        "receipt_exists",
    ],
)
def test_legacy_migration_blocks_tasks_that_may_have_been_dispatched(
    container, unsafe_state,
):
    old = worker(container, REV_B)
    worker(container, REV_A)
    container.repository.mark_worker_drained(old)
    publish(container, "research_reviewed_v0", source_revision=REV_A)
    publish(
        container, "research_reviewed_v1",
        source_revision=REV_A, rollback_target="research_reviewed_v0",
    )
    container.repository.select_reviewed_skill(
        REVIEWED_RESEARCH_SKILL, "research_reviewed_v1",
        actor_reference="cw11-test-operator", reason="migration target",
        worker_source_revision=REV_A,
    )
    owner = account(container)
    task = reviewed_task(container, owner, "legacy-dispatch-" + unsafe_state)

    with container.repository.sessions.begin() as db:
        task_row = db.get(Task, task["id"])
        task_row.workflow_version = PRE_FENCE_REVIEWED_RESEARCH_WORKFLOW_VERSION
        identity = db.get(Step, (task["id"], "reviewed_skill_identity"))
        publication = db.get(
            ReviewedSkillPublication, identity.output["publication_id"],
        )
        legacy_review_sha = publication.review_sha256
        identity.output = {
            "name": "research",
            "version": "work_research_v1",
            "tool": "research.search",
            "tool_version": "1",
            "review_sha256": legacy_review_sha,
        }
        run = db.get(AgentRun, task_row.agent_run_id)
        step = db.get(AgentStep, task_row.agent_step_id)
        invocation = db.scalar(select(ToolInvocation).where(
            ToolInvocation.run_id == run.id,
            ToolInvocation.step_id == step.id,
        ))
        outbox = db.get(AgentOutbox, run.id)

        if unsafe_state == "parent_outbox_delivered":
            outbox.delivered = True
        elif unsafe_state == "parent_outbox_attempted":
            outbox.attempts = 1
        elif unsafe_state == "parent_outbox_leased":
            outbox.lease_until = utcnow() + timedelta(minutes=1)
        elif unsafe_state == "missing_parent_outbox":
            db.delete(outbox)
        elif unsafe_state == "parent_run_running":
            run.state = "running"
        elif unsafe_state == "task_running":
            task_row.state = "running"
        elif unsafe_state == "invocation_started":
            # Isolate the invocation-state guard even if other persisted state
            # is stale or contradictory.
            invocation.state = "running"
            invocation.started_at = utcnow()
        elif unsafe_state == "step_started":
            step.started_at = utcnow()
        elif unsafe_state == "step_already_linked":
            step.output = {"resource_type": "task", "resource_id": task["id"]}
        elif unsafe_state == "receipt_exists":
            db.add(ToolReceipt(
                invocation_id=invocation.id,
                run_id=run.id,
                owner_id=owner,
                tool_name="research.search",
                status="completed",
                resource_type="task",
                resource_id=task["id"],
                summary={"status": "completed"},
            ))

    with pytest.raises(CoworkerError) as blocked:
        container.repository.migrate_legacy_reviewed_tasks(
            task_queue=container.settings.task_queue,
            old_source_revision=REV_B,
            publication_version="research_reviewed_v1",
            actor_reference="cw11-test-operator",
            reason="must not rebind possibly dispatched workflow",
        )
    assert blocked.value.code == "skill_migration_blocked"

    with container.repository.sessions() as db:
        unchanged = db.get(Task, task["id"])
        identity = db.get(Step, (task["id"], "reviewed_skill_identity"))
        assert unchanged.workflow_version == PRE_FENCE_REVIEWED_RESEARCH_WORKFLOW_VERSION
        assert identity.output == {
            "name": "research",
            "version": "work_research_v1",
            "tool": "research.search",
            "tool_version": "1",
            "review_sha256": legacy_review_sha,
        }
        migration_events = db.scalars(select(ReviewedSkillRegistryEvent).where(
            ReviewedSkillRegistryEvent.event_type == "legacy_task_migrated",
        )).all()
        assert not any(
            event.event_metadata.get("task_id") == task["id"]
            for event in migration_events
        )


def test_legacy_migration_moves_only_reviewed_rows_after_drain(container):
    old = worker(container, REV_B)
    worker(container, REV_A)
    container.repository.mark_worker_drained(old)
    publish(container, "research_reviewed_v0", source_revision=REV_A)
    publish(container, "research_reviewed_v1", source_revision=REV_A, rollback_target="research_reviewed_v0")
    container.repository.select_reviewed_skill(
        REVIEWED_RESEARCH_SKILL, "research_reviewed_v1",
        actor_reference="cw11-test-operator", reason="migration target",
        worker_source_revision=REV_A,
    )
    owner = account(container)
    reviewed = reviewed_task(container, owner, "legacy-reviewed")
    with container.repository.sessions.begin() as db:
        task = db.get(Task, reviewed["id"])
        task.workflow_version = PRE_FENCE_REVIEWED_RESEARCH_WORKFLOW_VERSION
        identity = db.get(Step, (reviewed["id"], "reviewed_skill_identity"))
        publication_id = identity.output["publication_id"]
        publication = db.get(ReviewedSkillPublication, publication_id)
        identity.output = {
            "name": "research",
            "version": "work_research_v1",
            "tool": "research.search",
            "tool_version": "1",
            "review_sha256": publication.review_sha256,
        }
    container.repository.mark_worker_drained(old)
    result = container.repository.migrate_legacy_reviewed_tasks(
        task_queue=container.settings.task_queue,
        old_source_revision=REV_B,
        publication_version="research_reviewed_v1",
        actor_reference="cw11-test-operator",
        reason="safe historical migration",
    )
    assert result["verified"] is True
    assert result["migrated"] == 1
    with container.repository.sessions() as db:
        task = db.get(Task, reviewed["id"])
        assert task.workflow_version == "work_research_reviewed_v2"
        identity = db.get(Step, (reviewed["id"], "reviewed_skill_identity")).output
        assert identity["publication_version"] == "research_reviewed_v1"


@pytest.mark.parametrize("state,stale", [
    ("lost", False),
    ("unknown", False),
    ("drained", False),  # A lifecycle label without a completion timestamp.
    ("starting", True),
    ("running", True),
    ("draining", True),
])
@pytest.mark.parametrize("operation", ["select", "admit", "rollback"])
def test_uncertain_worker_cannot_authorize_reviewed_controls(container, state, stale, operation):
    worker(container, REV_A)
    publish(container, "baseline")
    publish(container, "candidate", rollback_target="baseline")
    repository = container.repository
    repository.select_reviewed_skill(
        REVIEWED_RESEARCH_SKILL, "candidate",
        actor_reference="operator", reason="establish selection",
        worker_source_revision=REV_A,
    )
    uncertain_id = worker(container, REV_A)
    with repository.sessions.begin() as db:
        row = db.get(WorkerInstance, uncertain_id)
        row.state = state
        if stale:
            row.heartbeat_at = utcnow() - timedelta(minutes=1)
    before = repository.selected_reviewed_skill(REVIEWED_RESEARCH_SKILL)
    events_before = repository.reviewed_control_history()
    owner = account(container, "uncertain-fleet")
    with pytest.raises(CoworkerError) as blocked:
        if operation == "admit":
            reviewed_task(container, owner, "uncertain-admission")
        elif operation == "rollback":
            repository.rollback_reviewed_skill(
                REVIEWED_RESEARCH_SKILL, "baseline",
                actor_reference="operator", reason="must fail closed",
                worker_source_revision=REV_A,
            )
        else:
            repository.select_reviewed_skill(
                REVIEWED_RESEARCH_SKILL, "baseline",
                actor_reference="operator", reason="must fail closed",
                worker_source_revision=REV_A,
            )
    assert blocked.value.code == "worker_fleet_uncertain"
    assert repository.selected_reviewed_skill(REVIEWED_RESEARCH_SKILL) == before
    assert repository.reviewed_control_history() == events_before
    with repository.sessions() as db:
        assert db.scalar(select(Task.id).where(Task.owner_id == owner)) is None
        assert all(row.state == "published" for row in db.scalars(select(ReviewedSkillPublication)))


@pytest.mark.parametrize("state", ["lost", "unknown", "drained", "running", "draining", "starting"])
@pytest.mark.parametrize("operation", ["verify", "migrate"])
def test_uncertain_legacy_worker_never_proves_drain(container, state, operation):
    old = worker(container, REV_B)
    worker(container, REV_A)
    with container.repository.sessions.begin() as db:
        row = db.get(WorkerInstance, old)
        row.state = state
        row.heartbeat_at = utcnow() - timedelta(minutes=1)
    with pytest.raises(CoworkerError) as blocked:
        if operation == "verify":
            container.repository.assert_worker_drain_complete(
                task_queue=container.settings.task_queue, old_source_revision=REV_B,
            )
        else:
            container.repository.migrate_legacy_reviewed_tasks(
                task_queue=container.settings.task_queue, old_source_revision=REV_B,
                publication_version="nonexistent",
                actor_reference="operator", reason="must fail before migration",
            )
    assert blocked.value.code == "worker_drain_incomplete"


def test_uncertain_worker_in_other_queue_does_not_block_selection(container):
    worker(container, REV_A)
    other = container.repository.register_worker(task_queue="other-queue", source_revision=REV_A)
    with container.repository.sessions.begin() as db:
        db.get(WorkerInstance, other).state = "lost"
    publish(container, "isolated-queue")
    selected = container.repository.select_reviewed_skill(
        REVIEWED_RESEARCH_SKILL, "isolated-queue",
        actor_reference="operator", reason="queue isolation",
        worker_source_revision=REV_A,
    )
    assert selected["publication_version"] == "isolated-queue"


def test_direct_worker_startup_rejects_stale_schema_before_connecting(tmp_path, monkeypatch):
    from alembic import command
    from services.coworker import worker as worker_module
    from services.coworker.migrate import DatabaseReadinessError, migration_config

    database = tmp_path / "stale.sqlite3"
    settings = Settings(
        database_url=f"sqlite:///{database}", auth_issuer=ISSUER,
        environment="development", storage_backend="local",
        local_storage_path=tmp_path / "objects", source_revision=REV_A,
    )
    command.upgrade(migration_config(settings.database_url), "0072_merge_0071_heads")
    before = database.read_bytes()

    monkeypatch.setattr(worker_module.Settings, "from_env", lambda: settings)
    monkeypatch.setattr(
        worker_module.Container, "create",
        lambda *_: pytest.fail("Worker created its container before checking the schema"),
    )

    async def unexpected_connect(*args, **kwargs):
        pytest.fail("Worker connected to Temporal with an incompatible schema")

    monkeypatch.setattr(worker_module.Client, "connect", unexpected_connect)
    with pytest.raises(DatabaseReadinessError, match="required migration revision"):
        asyncio.run(worker_module.main())
    assert database.read_bytes() == before, "Worker readiness must not migrate or write stale data"


def test_direct_worker_startup_redacts_database_connection_failure(tmp_path, monkeypatch):
    from services.coworker import migrate, worker as worker_module

    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'unused.sqlite3'}", auth_issuer=ISSUER,
        environment="development", storage_backend="local", source_revision=REV_A,
    )
    monkeypatch.setattr(worker_module.Settings, "from_env", lambda: settings)

    def failed_connection(_url):
        raise RuntimeError("private fixture credential")

    monkeypatch.setattr(migrate, "session_factory", failed_connection)
    monkeypatch.setattr(
        worker_module.Container, "create",
        lambda *_: pytest.fail("Worker continued after the database connection failed"),
    )
    with pytest.raises(migrate.DatabaseReadinessError, match=r"^Coworker database readiness failed \(RuntimeError\)\.$") as captured:
        asyncio.run(worker_module.main())
    assert captured.value.__suppress_context__


@pytest.mark.parametrize("outcome", ["success", "shutdown_error", "shutdown_cancelled", "dispatcher_error", "heartbeat_error"])
def test_worker_publishes_drain_only_after_successful_temporal_shutdown(container, monkeypatch, outcome):
    from services.coworker import worker as worker_module

    events = []
    repository = container.repository
    mark_drained = repository.mark_worker_drained
    engine = repository.sessions.kw["bind"]
    dispose_engine = engine.dispose

    def publish_drain(worker_id):
        events.append("drained")
        mark_drained(worker_id)

    def dispose():
        events.append("disposed")
        dispose_engine()

    class ControlledWorker:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            events.append("polling")
            return self

        async def __aexit__(self, *args):
            events.append("shutdown_started")
            assert "drained" not in events, "Registry advertised drain before Temporal shutdown"
            if outcome == "shutdown_error":
                raise RuntimeError("shutdown failed")
            if outcome == "shutdown_cancelled":
                raise asyncio.CancelledError()
            events.append("shutdown_complete")

    async def connect(*args, **kwargs):
        return object()

    async def dispatch(self, stop):
        if outcome == "dispatcher_error":
            raise RuntimeError("dispatcher failed")
        if outcome == "heartbeat_error":
            await stop.wait()
        stop.set()

    async def heartbeat(container, worker_id, stop):
        if outcome == "heartbeat_error":
            stop.set()
            raise RuntimeError("heartbeat failed")
        await stop.wait()

    monkeypatch.setattr(worker_module.Settings, "from_env", lambda: container.settings)
    monkeypatch.setattr(worker_module.Container, "create", lambda settings: container)
    monkeypatch.setattr(worker_module.Client, "connect", connect)
    monkeypatch.setattr(worker_module, "Worker", ControlledWorker)
    monkeypatch.setattr(worker_module.Dispatcher, "run", dispatch)
    monkeypatch.setattr(worker_module, "_worker_registry_heartbeat", heartbeat)
    monkeypatch.setattr(repository, "mark_worker_drained", publish_drain)
    monkeypatch.setattr(engine, "dispose", dispose)

    async def run():
        # Avoid changing process-wide SIGTERM/SIGINT handlers in a unit test.
        monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", lambda *args: None)
        await worker_module.main()

    if outcome == "success":
        asyncio.run(run())
        assert events == ["polling", "shutdown_started", "shutdown_complete", "drained", "disposed"]
        assert repository.worker_inventory()[0]["state"] == "drained"
    else:
        expected_error = asyncio.CancelledError if outcome == "shutdown_cancelled" else RuntimeError
        with pytest.raises(expected_error):
            asyncio.run(run())
        assert "drained" not in events
        assert repository.worker_inventory()[0]["state"] != "drained"
        assert "disposed" in events


def test_failed_registry_heartbeat_stops_dispatch_without_claiming_drain(container, monkeypatch):
    from services.coworker import worker as worker_module

    def unavailable(worker_id):
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr(container.repository, "heartbeat_worker", unavailable)

    async def run():
        stop = asyncio.Event()
        with pytest.raises(RuntimeError, match="registry unavailable"):
            await worker_module._worker_registry_heartbeat(container, "unavailable", stop)
        assert stop.is_set()

    asyncio.run(run())


@pytest.mark.parametrize("state", ["lost", "unknown"])
def test_worker_heartbeat_and_drain_do_not_rehabilitate_uncertain_state(container, state):
    worker_id = worker(container, REV_B)
    with container.repository.sessions.begin() as db:
        db.get(WorkerInstance, worker_id).state = state
    assert container.repository.heartbeat_worker(worker_id) == "lost"
    container.repository.mark_worker_drained(worker_id)
    row = container.repository.worker_inventory()[0]
    assert row["state"] == state
    assert row["drained_at"] is None


def test_worker_registration_persists_complete_release_identity(container):
    worker_id = container.repository.register_worker(
        task_queue=container.settings.task_queue,
        source_revision=container.settings.source_revision,
    )
    row = next(
        item for item in container.repository.worker_inventory(task_queue=container.settings.task_queue)
        if item["id"] == worker_id
    )
    assert len(row["build_digest"]) == 64
    assert row["schema_revision"] == "0073_worker_runtime_identity"
    assert row["model_provider"] == container.settings.chat_provider
    assert row["model_id"] == container.settings.deepseek_model
    assert len(row["runtime_identity_sha256"]) == 64


def test_worker_cannot_attest_another_source_revision_on_a_different_queue(container):
    from services.coworker.errors import CoworkerError

    with pytest.raises(CoworkerError, match="source revision"):
        container.repository.register_worker(
            task_queue="unreviewed-secondary-queue",
            source_revision="b" * 40,
        )
