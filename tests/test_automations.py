from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

jwt = pytest.importorskip("jwt")
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, inspect, select

pytest.importorskip("sqlalchemy")
pytest.importorskip("temporalio")

from services.coworker.api import mount
from services.coworker.auth import JwtVerifier
from services.coworker.config import Settings
from services.coworker.container import Container
from services.coworker.errors import CoworkerError
from services.coworker.migrate import upgrade
from services.coworker.models import AuditEvent, AutomationRevision, ExternalAction, PersonalGoalRevision
from services.coworker.models import Account, AgentOutbox, AgentRun, Automation, AutomationOccurrence, AutomationScheduleOutbox, BrowserPushDelivery, BrowserPushSubscription, Document, DocumentVersion, Notification, NotificationOutbox, PersonalGoal, Project, ProjectResource, Workspace, utcnow
from services.coworker.web_push import WebPushSender, WebPushSubscriptionVault, b64url_encode, endpoint_fingerprint

ISSUER = "https://identity.example.test/auth/v1"


@pytest.fixture
def automation_container(tmp_path: Path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'automations.sqlite3'}",
        auth_issuer=ISSUER,
        environment="development",
        storage_backend="local",
        local_storage_path=tmp_path / "objects",
        personal_goals_enabled=True,
        agent_runtime_enabled=True,
        automations_enabled=True,
    )
    upgrade(settings.database_url)
    result = Container.create(settings)
    yield result
    result.repository.sessions.kw["bind"].dispose()


@pytest.fixture
def automation_client(automation_container):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True) | {
        "kid": "test-key", "alg": "RS256", "use": "sig"
    }
    automation_container.verifier = JwtVerifier(
        ISSUER, "authenticated",
        httpx.MockTransport(lambda _request: httpx.Response(200, json={"keys": [jwk]})),
    )
    app = FastAPI(); mount(app, automation_container)

    def headers(subject="alice"):
        claims = {
            "iss": ISSUER, "sub": subject, "aud": "authenticated", "role": "authenticated",
            "iat": int(time.time()) - 1, "exp": int(time.time()) + 3600,
        }
        token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test-key"})
        return {"Authorization": "Bearer " + token}

    with TestClient(app) as client:
        yield client, headers


def goal_payload():
    return {
        "objective": "Prepare a short daily study briefing.",
        "success_criteria": ["Produce one useful bounded briefing."],
        "constraints": ["Do not send anything externally."],
        "deadline_at": None, "timezone": "Asia/Dhaka", "state": "active",
        "milestones": [], "budget": {"max_runs": 10, "max_planner_tokens": 50000},
        "authorized_resources": [], "next_review_at": None,
    }


def create_delivered_digest(client, headers, container):
    auth = headers()
    for index in range(2):
        body = goal_payload()
        body["next_review_at"] = (utcnow() - timedelta(minutes=5)).isoformat()
        response = client.post("/api/v1/goals", headers=auth | {"Idempotency-Key": f"digest-goal-{index}"}, json=body)
        assert response.status_code == 201
    response = client.put("/api/v1/personal-suggestion-preferences", headers=auth,
                          json={"enabled": True, "delivery_enabled": True})
    assert response.status_code == 200
    with container.repository.sessions.begin() as db:
        owner = db.scalar(select(Account).where(Account.subject == "alice")).id
        now = utcnow()
        visible = now.replace(hour=now.hour // 6 * 6, minute=0, second=0, microsecond=0)
        rows = db.scalars(select(Notification).where(Notification.owner_id == owner)).all()
        assert len(rows) == 2
        for row in rows:
            row.visible_at = visible
    claimed = container.notifications.claim_notifications()
    assert len(claimed) == 2
    for notification_id in claimed:
        container.notifications.deliver_notification(notification_id)
    response = client.get("/api/v1/notification-digests", headers=auth)
    assert response.status_code == 200
    assert len(response.json()["digests"]) == 1
    return auth, owner, response.json()["digests"][0]


def test_notification_digest_restart_exact_read_and_owner_isolation(automation_client, automation_container):
    client, headers = automation_client
    auth, owner, digest = create_delivered_digest(client, headers, automation_container)
    ids = [item["id"] for item in digest["notifications"]]
    assert digest["count"] == digest["unread_count"] == 2
    assert len(client.get("/api/v1/notifications", headers=auth).json()["notifications"]) == 2
    restarted = Container.create(automation_container.settings)
    try:
        assert restarted.notifications.notification_digests(owner) == [digest]
    finally:
        restarted.repository.sessions.kw["bind"].dispose()
    bob = headers("bob")
    assert client.get("/api/v1/notification-digests", headers=bob).json()["digests"] == []
    route = f'/api/v1/notification-digests/{digest["id"]}/read'
    assert client.post(route, headers=bob, json={"notification_ids": ids}).status_code == 404
    # A previously read member retains its original read receipt when the group is read.
    single = digest["notifications"][0]
    first_response = client.post(f'/api/v1/notification-digests/{single["read_digest_id"]}/read',
                                 headers=auth, json={"notification_ids": [single["id"]]})
    assert first_response.status_code == 200
    first = first_response.json()["notifications"][0]
    result = client.post(route, headers=auth, json={"notification_ids": list(reversed(ids))})
    assert result.status_code == 200
    read_members = {item["id"]: item for item in result.json()["notifications"]}
    assert read_members[ids[0]]["read_at"] == first["read_at"]
    replay = client.post(route, headers=auth, json={"notification_ids": ids})
    assert replay.json() == result.json()
    legacy_replay = client.post(f'/api/v1/notifications/{ids[0]}/read', headers=auth)
    assert legacy_replay.status_code == 200 and legacy_replay.json() == first
    assert client.post(f'/api/v1/notifications/{ids[0]}/read', headers=bob).status_code == 404
    assert client.get("/api/v1/notification-digests", headers=auth).json()["digests"][0]["unread_count"] == 0
    with automation_container.repository.sessions() as db:
        assert len(db.scalars(select(Notification).where(Notification.owner_id == owner)).all()) == 2
        assert len(db.scalars(select(NotificationOutbox)).all()) == 2
        assert db.scalars(select(AgentRun).where(AgentRun.owner_id == owner)).all() == []
        assert db.scalars(select(Automation).where(Automation.owner_id == owner)).all() == []


@pytest.mark.parametrize("change", ["expired", "pending", "suppressed", "deferred", "revised", "dismissed", "opt_out", "delivery_opt_out", "unknown_source", "missing_source"])
def test_notification_digest_rechecks_every_member_atomically(automation_client, automation_container, change):
    client, headers = automation_client
    auth, owner, digest = create_delivered_digest(client, headers, automation_container)
    ids = [item["id"] for item in digest["notifications"]]
    if change == "opt_out":
        response = client.put("/api/v1/notification-preferences", headers=auth,
                              json={"in_app_enabled": False, "automation_updates_enabled": True})
        assert response.status_code == 200
    elif change == "delivery_opt_out":
        response = client.put("/api/v1/personal-suggestion-preferences", headers=auth,
                              json={"enabled": True, "delivery_enabled": False})
        assert response.status_code == 200
    else:
        with automation_container.repository.sessions.begin() as db:
            row = db.get(Notification, ids[0])
            if change == "expired":
                row.expires_at = utcnow() - timedelta(seconds=1)
            elif change == "pending":
                row.state = "pending"
            elif change == "suppressed":
                row.state = "suppressed"
            elif change == "deferred":
                row.visible_at = utcnow() + timedelta(hours=1)
            elif change == "revised":
                goal = db.scalar(select(PersonalGoal).where(PersonalGoal.owner_id == owner))
                goal.revision += 1
            elif change == "dismissed":
                account = db.get(Account, owner)
                prefs = dict(account.preferences)
                prefs["personal_suggestions"] = dict(prefs["personal_suggestions"], dismissed_ids=[row.source_id])
                account.preferences = prefs
            elif change == "unknown_source":
                row.source_kind = "unregistered_source"
            elif change == "missing_source":
                row.source_kind = None
                row.source_id = None
    route = f'/api/v1/notification-digests/{digest["id"]}/read'
    response = client.post(route, headers=auth, json={"notification_ids": ids})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "notification_digest_changed"
    with automation_container.repository.sessions() as db:
        assert all(db.get(Notification, value).read_at is None for value in ids)
        assert all(db.get(Notification, value).state != "read" for value in ids)
    remaining = client.get("/api/v1/notification-digests", headers=auth).json()["digests"]
    assert sum(item["count"] for item in remaining) < 2
    valid_ids = {member["id"] for item in remaining for member in item["notifications"]}
    if change in {"opt_out", "delivery_opt_out"}:
        assert valid_ids == set()
    elif change == "revised":
        # The fixture revises one of the owner's two goals.
        assert len(valid_ids) == 1
    else:
        assert valid_ids == {ids[1]}
    # Ungrouping the inbox cannot bypass the same consent, source, or time fence.
    legacy = client.get("/api/v1/notifications", headers=auth)
    assert legacy.status_code == 200
    legacy_ids = {item["id"] for item in legacy.json()["notifications"]}
    invalid_ids = set(ids) - valid_ids
    with automation_container.repository.sessions() as db:
        before = {value: (db.get(Notification, value).state,
                          db.get(Notification, value).read_at,
                          db.get(NotificationOutbox, value).delivered,
                          db.get(NotificationOutbox, value).lease_until) for value in invalid_ids}
    statuses = [client.post(f'/api/v1/notifications/{value}/read', headers=auth).status_code
                for value in invalid_ids]
    assert (legacy_ids, statuses) == (valid_ids, [404] * len(invalid_ids))
    with automation_container.repository.sessions() as db:
        assert {value: (db.get(Notification, value).state,
                        db.get(Notification, value).read_at,
                        db.get(NotificationOutbox, value).delivered,
                        db.get(NotificationOutbox, value).lease_until) for value in invalid_ids} == before
    for item in digest["notifications"]:
        member_response = client.post(f'/api/v1/notification-digests/{item["read_digest_id"]}/read',
                                      headers=auth, json={"notification_ids": [item["id"]]})
        assert member_response.status_code == (200 if item["id"] in valid_ids else 409)


def test_notification_digest_requests_are_strict_bounded_and_identity_bound(automation_client, automation_container):
    client, headers = automation_client
    auth, _, digest = create_delivered_digest(client, headers, automation_container)
    ids = [item["id"] for item in digest["notifications"]]
    route = f'/api/v1/notification-digests/{digest["id"]}/read'
    for payload in [{"notification_ids": []}, {"notification_ids": ids * 6},
                    {"notification_ids": [ids[0], ids[0]]}, {"notification_ids": ["invalid"]},
                    {"notification_ids": ids, "owner_id": "bob"}]:
        assert client.post(route, headers=auth, json=payload).status_code == 422
    assert client.post("/api/v1/notification-digests/not-a-digest/read", headers=auth,
                       json={"notification_ids": ids}).status_code == 422
    assert client.post(route, headers=auth, json={"notification_ids": ids[:1]}).status_code == 409
    assert client.post(f'/api/v1/notification-digests/{"0" * 64}/read', headers=auth,
                       json={"notification_ids": ids}).status_code == 409
    disabled = replace(automation_container.settings, automations_enabled=False)
    automation_container.settings = disabled
    automation_container.notifications.settings = disabled
    assert client.get("/api/v1/notification-digests", headers=auth).json() == {"enabled": False, "digests": []}
    assert client.post(route, headers=auth, json={"notification_ids": ids}).status_code == 409


def automation_payload(goal):
    return {
        "goal_id": goal["id"], "goal_revision": goal["revision"], "timezone": "Asia/Dhaka",
        "schedule": {"kind": "daily", "hour": 8, "minute": 30, "weekdays": []},
        "output_language": "en", "overlap_policy": "skip", "catchup_window_seconds": 3600,
        "quiet_hours": None, "expires_at": None,
    }


def briefing_automation_payload(goal):
    payload = automation_payload(goal)
    payload["run_profile"] = "briefing"
    payload["expires_at"] = (utcnow() + timedelta(days=3)).isoformat()
    return payload


def create_project_document_goal(client, auth, container, *, key="day7-project-goal"):
    """Create a real owner/project/document scope for controlled briefing tests."""
    assert client.get("/api/v1/goals", headers=auth).status_code == 200
    project_id, document_id, version_id = (str(uuid4()) for _ in range(3))
    with container.repository.sessions.begin() as db:
        owner = db.scalar(select(Account).where(Account.subject == "alice"))
        workspace = db.scalar(select(Workspace).where(Workspace.owner_id == owner.id))
        now = utcnow()
        db.add(Project(
            id=project_id, owner_id=owner.id, idempotency_key=f"{key}-project",
            fingerprint="f" * 64, name="Day 7 pilot", description="",
            revision=1, deleted=False, created_at=now, updated_at=now,
        ))
        db.add(Document(
            id=document_id, owner_id=owner.id, workspace_id=workspace.id,
            filename="project-briefing.txt",
        ))
        db.flush()
        db.add(ProjectResource(
            project_id=project_id, owner_id=owner.id,
            resource_type="document", resource_id=document_id,
        ))
        db.add(DocumentVersion(
            id=version_id, document_id=document_id, owner_id=owner.id, version=1,
            kind="txt", byte_size=10, sha256="a" * 64,
            object_key=f"inputs/{key}-v1", state="uploaded",
            expires_at=now + timedelta(days=7),
        ))
    payload = goal_payload()
    payload["project_id"] = project_id
    payload["authorized_resources"] = [{"kind": "document", "reference": document_id}]
    response = client.post(
        "/api/v1/goals", headers=auth | {"Idempotency-Key": key}, json=payload,
    )
    assert response.status_code == 201, response.text
    return response.json(), project_id, document_id, version_id


def create_goal_and_automation(client, auth):
    goal = client.post(
        "/api/v1/goals", headers=auth | {"Idempotency-Key": "automation-goal"},
        json=goal_payload(),
    ).json()
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "automation-create"},
        json=automation_payload(goal),
    )
    assert response.status_code == 201
    return goal, response.json()


def test_automation_crud_is_owner_scoped_revisioned_and_reconciled(automation_client, automation_container):
    client, headers = automation_client
    alice, bob = headers(), headers("bob")
    goal, automation = create_goal_and_automation(client, alice)

    replay = client.post(
        "/api/v1/automations",
        headers=alice | {"Idempotency-Key": "automation-create"},
        json=automation_payload(goal),
    )
    assert replay.status_code == 201
    assert replay.json()["id"] == automation["id"]
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert client.get(f'/api/v1/automations/{automation["id"]}', headers=bob).status_code == 404

    stale = client.patch(
        f'/api/v1/automations/{automation["id"]}', headers=alice,
        json={"expected_revision": 99, "catchup_window_seconds": 7200},
    )
    assert stale.status_code == 409

    paused = client.post(
        f'/api/v1/automations/{automation["id"]}/pause', headers=alice,
        json={"expected_revision": 1},
    )
    assert paused.status_code == 200
    assert paused.json()["state"] == "paused" and paused.json()["revision"] == 2

    claims = automation_container.automations.claim_reconciliation()
    assert len(claims) == 1 and claims[0]["desired_revision"] == 2
    assert automation_container.automations.claim_reconciliation() == []
    with automation_container.repository.sessions.begin() as db:
        outbox = db.get(AutomationScheduleOutbox, automation["id"])
        outbox.lease_until = utcnow() - timedelta(seconds=1)
    reclaimed = automation_container.automations.claim_reconciliation()
    assert [item["id"] for item in reclaimed] == [automation["id"]]

    resumed = client.post(
        f'/api/v1/automations/{automation["id"]}/resume', headers=alice,
        json={"expected_revision": 2},
    )
    assert resumed.status_code == 200 and resumed.json()["state"] == "active"

    automation_container.automations.settings = replace(
        automation_container.settings, max_automations=1
    )
    limited = client.post(
        "/api/v1/automations",
        headers=alice | {"Idempotency-Key": "automation-limit-second"},
        json=automation_payload(goal),
    )
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == "automation_limit"


def test_automation_edit_and_history_are_revisioned_and_owner_scoped(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    alice, bob = headers(), headers("bob")
    _goal, automation = create_goal_and_automation(client, alice)

    edited = client.patch(
        f'/api/v1/automations/{automation["id"]}',
        headers=alice,
        json={
            "expected_revision": automation["revision"],
            "schedule": {"kind": "daily", "hour": 9, "minute": 15, "weekdays": []},
        },
    )
    assert edited.status_code == 200
    value = edited.json()
    assert value["revision"] == 2
    assert value["schedule"]["hour"] == 9
    assert value["schedule"]["minute"] == 15

    stale = client.patch(
        f'/api/v1/automations/{automation["id"]}',
        headers=alice,
        json={
            "expected_revision": automation["revision"],
            "quiet_hours": {"start": "22:00", "end": "07:00"},
        },
    )
    assert stale.status_code == 409

    due = utcnow().replace(microsecond=0)
    result = automation_container.automations.accept_occurrence(
        automation["id"], value["revision"], due
    )
    assert result["state"] == "accepted"

    later_edit = client.patch(
        f'/api/v1/automations/{automation["id"]}',
        headers=alice,
        json={
            "expected_revision": value["revision"],
            "schedule": {"kind": "daily", "hour": 10, "minute": 15, "weekdays": []},
        },
    )
    assert later_edit.status_code == 200
    assert later_edit.json()["revision"] == 3

    history = client.get(
        f'/api/v1/automations/{automation["id"]}/history',
        headers=alice,
    )
    assert history.status_code == 200
    items = history.json()["history"]
    assert len(items) == 1
    assert items[0]["occurrence_id"] == result["occurrence_id"]
    assert items[0]["automation_revision"] == 2
    assert items[0]["run_id"] == result["run_id"]
    assert items[0]["trigger_type"] == "schedule"
    assert items[0]["trigger_event_id"] is None
    assert items[0]["trigger_snapshot_id"] is None
    assert items[0]["occurrence_state"] == "accepted"

    assert client.get(
        f'/api/v1/automations/{automation["id"]}/history',
        headers=bob,
    ).status_code == 404


def test_kill_switch_reconciliation_pauses_and_restores_persisted_desired_state(automation_client, automation_container):
    client, headers = automation_client
    auth = headers()
    _, automation = create_goal_and_automation(client, auth)

    initial = automation_container.automations.claim_reconciliation()
    assert len(initial) == 1 and initial[0]["state"] == "active"
    automation_container.automations.reconciliation_applied(
        automation["id"], automation["revision"], True
    )

    disabled = replace(automation_container.settings, automations_enabled=False)
    automation_container.automations.settings = disabled
    paused = automation_container.automations.claim_reconciliation()
    assert len(paused) == 1 and paused[0]["state"] == "paused"
    automation_container.automations.reconciliation_applied(
        automation["id"], automation["revision"], False
    )

    automation_container.automations.settings = automation_container.settings
    restored = automation_container.automations.claim_reconciliation()
    assert len(restored) == 1 and restored[0]["state"] == "active"


def test_occurrence_dedupes_to_one_bounded_run_and_one_notification(automation_client, automation_container):
    client, headers = automation_client
    auth = headers()
    _, automation = create_goal_and_automation(client, auth)
    due_at = utcnow().replace(microsecond=0)

    first = automation_container.automations.accept_occurrence(automation["id"], 1, due_at)
    assert first["state"] == "accepted"

    restarted = Container.create(automation_container.settings)
    try:
        second = restarted.automations.accept_occurrence(automation["id"], 1, due_at)
    finally:
        restarted.repository.sessions.kw["bind"].dispose()
    assert second["replayed"] is True
    assert second["run_id"] == first["run_id"]

    overlap_due = due_at + timedelta(minutes=1)
    overlap = automation_container.automations.accept_occurrence(
        automation["id"], 1, overlap_due
    )
    assert overlap["state"] == "skipped" and overlap["reason"] == "overlap"
    with automation_container.repository.sessions.begin() as db:
        db.get(AgentRun, first["run_id"]).state = "completed"
    duplicate_overlap = automation_container.automations.accept_occurrence(
        automation["id"], 1, overlap_due
    )
    assert duplicate_overlap["state"] == "skipped"
    assert duplicate_overlap["reason"] == "overlap"
    assert duplicate_overlap["replayed"] is True

    goal_view = client.get(f'/api/v1/goals/{automation["goal_id"]}', headers=auth).json()
    matching = [item for item in goal_view["run_links"] if item["run_id"] == first["run_id"]]
    assert len(matching) == 1 and matching[0]["goal_revision"] == automation["goal_revision"]

    notification_ids = automation_container.notifications.claim_notifications()
    assert len(notification_ids) == 1
    with automation_container.repository.sessions() as db:
        assert db.get(Notification, notification_ids[0]).kind == "automation_started"
    assert automation_container.notifications.claim_notifications() == []
    with automation_container.repository.sessions.begin() as db:
        outbox = db.get(NotificationOutbox, notification_ids[0])
        outbox.lease_until = utcnow() - timedelta(seconds=1)
    assert automation_container.notifications.claim_notifications() == notification_ids
    automation_container.notifications.deliver_notification(notification_ids[0])
    assert automation_container.notifications.claim_notifications() == []
    inbox = client.get("/api/v1/notifications", headers=auth).json()
    assert len(inbox["notifications"]) == 1

    read = client.post(f'/api/v1/notifications/{notification_ids[0]}/read', headers=auth)
    assert read.status_code == 200 and read.json()["state"] == "read"


@pytest.mark.parametrize("policy", ["skip", "buffer_one"])
def test_distinct_scheduled_occurrence_respects_inflight_admission(
    automation_client, automation_container, monkeypatch, policy,
):
    client, headers = automation_client
    auth = headers()
    _, automation = create_goal_and_automation(client, auth)
    if policy == "buffer_one":
        reviewed = client.patch(f'/api/v1/automations/{automation["id"]}', headers=auth, json={
            "expected_revision": automation["revision"], "overlap_policy": policy,
        })
        assert reviewed.status_code == 200, reviewed.text
        automation = reviewed.json()
    schedules = automation_container.automations
    due = utcnow().replace(microsecond=0)
    original_create = schedules.agent.create
    overlapping = []

    def create_with_interleaved_occurrence(*args, **kwargs):
        # Deterministic interleaving of two distinct occurrence transactions:
        # the first admission has committed its reservation, but has not yet
        # committed or linked an Agent run. The second can enter that gap.
        if not overlapping:
            overlapping.append(None)
            overlapping[0] = schedules.accept_occurrence(
                automation["id"], automation["revision"], due + timedelta(seconds=1),
            )
            # A buffer may not be promoted while A still owns its accepting slot.
            if policy == "buffer_one":
                assert schedules.claim_buffered_occurrences() == []
        return original_create(*args, **kwargs)

    monkeypatch.setattr(schedules.agent, "create", create_with_interleaved_occurrence)
    first = schedules.accept_occurrence(automation["id"], automation["revision"], due)
    assert first["state"] == "accepted"
    assert overlapping[0]["state"] == ("buffered" if policy == "buffer_one" else "skipped")
    assert overlapping[0]["reason"] == "overlap"
    with automation_container.repository.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun).where(
            AgentRun.goal_id == automation["goal_id"],
        )) == 1


@pytest.mark.parametrize("change", ["pause", "revise"])
def test_scheduled_admission_revalidates_automation_before_agent_run_commit(
    automation_client, automation_container, monkeypatch, change,
):
    client, headers = automation_client
    auth = headers()
    _, automation = create_goal_and_automation(client, auth)
    schedules = automation_container.automations
    due = utcnow().replace(microsecond=0)
    original_create = schedules.agent.create

    def create_after_automation_change(*args, **kwargs):
        # The original scheduled admission transaction already committed its
        # accepting occurrence, but no Agent run or dispatch outbox exists yet.
        url = f'/api/v1/automations/{automation["id"]}'
        if change == "pause":
            response = client.post(url + "/pause", headers=auth,
                                   json={"expected_revision": automation["revision"]})
        else:
            response = client.patch(url, headers=auth, json={
                "expected_revision": automation["revision"], "output_language": "es",
            })
        assert response.status_code == 200, response.text
        assert response.json()["revision"] == automation["revision"] + 1
        return original_create(*args, **kwargs)

    monkeypatch.setattr(schedules.agent, "create", create_after_automation_change)
    result = schedules.accept_occurrence(automation["id"], automation["revision"], due)
    assert result["state"] == "skipped" and result["reason"] == "stale_revision"
    assert result["run_id"] is None
    with automation_container.repository.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun).where(
            AgentRun.goal_id == automation["goal_id"],
        )) == 0
        assert db.scalar(select(func.count()).select_from(Notification).where(
            Notification.automation_id == automation["id"],
        )) == 0


def test_briefing_occurrence_emits_one_completion_notification_only(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    # Briefing dependencies are default-off in production and in this fixture.
    # Enable the reviewed v3 stack only for the successful-notification test.
    _enable_briefings(automation_container)
    auth = headers()
    goal, _, _, _ = create_project_document_goal(
        client, auth, automation_container, key="day7-single-completion-notice",
    )
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "day7-single-completion-automation"},
        json=briefing_automation_payload(goal),
    )
    assert response.status_code == 201, response.text
    automation = response.json()
    due_at = utcnow().replace(microsecond=0)

    accepted = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], due_at,
    )
    assert accepted["state"] == "accepted"
    occurrence_id = accepted["occurrence_id"]
    run_id = accepted["run_id"]
    replayed = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], due_at,
    )
    assert replayed["replayed"] is True
    assert replayed["occurrence_id"] == occurrence_id
    assert replayed["run_id"] == run_id

    # A briefing should not notify the owner before there is a completed result.
    with automation_container.repository.sessions() as db:
        assert db.scalar(
            select(Notification).where(Notification.occurrence_id == occurrence_id)
        ) is None

    with automation_container.repository.sessions.begin() as db:
        run = db.get(AgentRun, run_id)
        assert run is not None
        run.state = "completed"

    automation_container.automations.notify_run_completed(run_id)
    automation_container.automations.notify_run_completed(run_id)

    with automation_container.repository.sessions() as db:
        notices = db.scalars(
            select(Notification).where(Notification.occurrence_id == occurrence_id)
        ).all()
        assert len(notices) == 1
        assert notices[0].kind == "automation_completed"
        notification_id = notices[0].id
        outboxes = db.scalars(
            select(NotificationOutbox).where(
                NotificationOutbox.notification_id == notification_id,
            )
        ).all()
        assert len(outboxes) == 1

    claimed = automation_container.notifications.claim_notifications()
    assert claimed == [notification_id]
    automation_container.notifications.deliver_notification(notification_id)
    assert automation_container.notifications.claim_notifications() == []
    inbox = client.get("/api/v1/notifications", headers=auth).json()
    assert len(inbox["notifications"]) == 1
    assert inbox["notifications"][0]["kind"] == "automation_completed"


def test_legacy_briefing_started_notice_is_not_mislabeled_as_completion(
    automation_client, automation_container,
):
    """An old start-notice row cannot be silently counted as a new completion."""
    client, headers = automation_client
    _enable_briefings(automation_container)
    auth = headers()
    goal, _, _, _ = create_project_document_goal(
        client, auth, automation_container, key="day7-legacy-start-notice",
    )
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "day7-legacy-briefing"},
        json=briefing_automation_payload(goal),
    )
    assert response.status_code == 201, response.text
    automation = response.json()
    accepted = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], utcnow().replace(microsecond=0),
    )
    assert accepted["state"] == "accepted"
    with automation_container.repository.sessions.begin() as db:
        row = db.get(Automation, automation["id"])
        assert row is not None
        automation_container.notifications.enqueue_pending(
            db, owner=row.owner_id, workspace_id=row.workspace_id,
            automation_id=row.id, occurrence_id=accepted["occurrence_id"],
            kind="automation_started", title="Legacy start",
            message="Synthetic pre-fix start notification.",
            visible_at=utcnow(), expires_at=utcnow() + timedelta(days=1),
        )
        db.get(AgentRun, accepted["run_id"]).state = "completed"
    automation_container.automations.notify_run_completed(accepted["run_id"])
    automation_container.automations.notify_run_completed(accepted["run_id"])
    with automation_container.repository.sessions() as db:
        notices = db.scalars(
            select(Notification).where(
                Notification.automation_id == automation["id"],
            )
        ).all()
        assert len(notices) == 1
        assert notices[0].occurrence_id == accepted["occurrence_id"]
        assert notices[0].kind == "automation_started"


def test_transient_agent_capacity_rejection_keeps_occurrence_reclaimable(
    automation_client,
    automation_container,
    monkeypatch,
):
    client, headers = automation_client
    auth = headers()
    goal, automation = create_goal_and_automation(client, auth)
    due_at = utcnow().replace(microsecond=0)

    agent = automation_container.automations.agent
    original_create = agent.create
    attempts = 0

    def reject_once_for_capacity(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise CoworkerError(
                "active_agent_limit",
                "The owner has reached the active run limit.",
                429,
            )
        return original_create(*args, **kwargs)

    monkeypatch.setattr(agent, "create", reject_once_for_capacity)

    first = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], due_at
    )
    assert first["state"] == "accepting"
    assert first["reason"] == "active_agent_limit"
    assert first["run_id"] is None

    with automation_container.repository.sessions() as db:
        occurrence = db.get(AutomationOccurrence, first["occurrence_id"])
        assert occurrence is not None
        assert occurrence.state == "accepting"
        assert occurrence.reason == "active_agent_limit"
        assert db.scalars(
            select(AgentRun).where(AgentRun.goal_id == goal["id"])
        ).all() == []

    with automation_container.repository.sessions.begin() as db:
        occurrence = db.get(AutomationOccurrence, first["occurrence_id"])
        occurrence.updated_at = utcnow() - timedelta(seconds=31)

    reclaimed = automation_container.automations.claim_buffered_occurrences()
    assert len(reclaimed) == 1
    assert reclaimed[0]["automation_id"] == automation["id"]
    assert reclaimed[0]["revision"] == automation["revision"]
    retry_due_at = datetime.fromisoformat(
        reclaimed[0]["due_at"].replace("Z", "+00:00")
    )
    assert retry_due_at == due_at

    second = automation_container.automations.accept_occurrence(
        reclaimed[0]["automation_id"], reclaimed[0]["revision"], retry_due_at
    )
    assert second["state"] == "accepted"
    assert second["occurrence_id"] == first["occurrence_id"]
    assert second["run_id"]
    assert attempts == 2

    with automation_container.repository.sessions() as db:
        occurrences = db.scalars(
            select(AutomationOccurrence).where(
                AutomationOccurrence.automation_id == automation["id"]
            )
        ).all()
        runs = db.scalars(
            select(AgentRun).where(AgentRun.goal_id == goal["id"])
        ).all()
        notices = db.scalars(
            select(Notification).where(
                Notification.automation_id == automation["id"],
                Notification.kind == "automation_started",
            )
        ).all()
        assert len(occurrences) == 1
        assert occurrences[0].run_id == second["run_id"]
        assert len(runs) == 1
        assert runs[0].id == second["run_id"]
        assert len(notices) == 1


def test_permanent_agent_admission_error_remains_blocked(
    automation_client,
    automation_container,
    monkeypatch,
):
    client, headers = automation_client
    goal, automation = create_goal_and_automation(client, headers())
    due_at = utcnow().replace(microsecond=0)

    agent = automation_container.automations.agent
    attempts = 0

    def reject_permanently(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        raise CoworkerError(
            "goal_run_budget",
            "This goal reached its configured bounded-run budget.",
            409,
        )

    monkeypatch.setattr(agent, "create", reject_permanently)

    first = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], due_at
    )
    assert first["state"] == "blocked"
    assert first["reason"] == "goal_run_budget"

    replay = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], due_at
    )
    assert replay["state"] == "blocked"
    assert replay["replayed"] is True
    assert attempts == 1

    with automation_container.repository.sessions() as db:
        occurrence = db.get(AutomationOccurrence, first["occurrence_id"])
        assert occurrence is not None and occurrence.state == "blocked"
        assert db.scalars(
            select(AgentRun).where(AgentRun.goal_id == goal["id"])
        ).all() == []


def test_notification_service_is_first_class_and_automation_keeps_compatibility(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    auth = headers()
    assert automation_container.notifications is not None
    assert automation_container.automations.notifications is automation_container.notifications

    direct = automation_container.notifications.notification_preferences(
        client.get("/api/v1/me", headers=auth).json()["account_id"]
    )
    compat = automation_container.automations.notification_preferences(
        client.get("/api/v1/me", headers=auth).json()["account_id"]
    )
    assert direct == compat == {
        "in_app_enabled": True,
        "automation_updates_enabled": True,
        "browser_push_enabled": False,
    }


def test_notification_preferences_are_owner_scoped_and_preserve_writing_preferences(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    alice, bob = headers(), headers("bob")

    assert client.get("/api/v1/notification-preferences", headers=alice).json() == {
        "in_app_enabled": True,
        "automation_updates_enabled": True,
        "browser_push_enabled": False,
    }
    assert client.get("/api/v1/notification-preferences", headers=bob).json() == {
        "in_app_enabled": True,
        "automation_updates_enabled": True,
        "browser_push_enabled": False,
    }

    writing = client.put(
        "/api/v1/preferences",
        headers=alice,
        json={"language": "bn"},
    )
    assert writing.status_code == 200

    saved = client.put(
        "/api/v1/notification-preferences",
        headers=alice,
        json={
            "in_app_enabled": False,
            "automation_updates_enabled": False,
        "browser_push_enabled": False,
        },
    )
    assert saved.status_code == 200
    assert saved.json()["in_app_enabled"] is False

    with automation_container.repository.sessions() as db:
        owner = db.scalar(select(Account).where(Account.subject == "alice"))
        assert owner is not None
        assert owner.preferences["language"] == "bn"
        assert owner.preferences["notifications"] == {
            "in_app_enabled": False,
            "automation_updates_enabled": False,
        "browser_push_enabled": False,
        }

    rewritten = client.put(
        "/api/v1/preferences",
        headers=alice,
        json={"language": "en", "tone_goal": "concise"},
    )
    assert rewritten.status_code == 200
    assert client.get("/api/v1/notification-preferences", headers=alice).json() == {
        "in_app_enabled": False,
        "automation_updates_enabled": False,
        "browser_push_enabled": False,
    }
    assert client.get("/api/v1/notification-preferences", headers=bob).json() == {
        "in_app_enabled": True,
        "automation_updates_enabled": True,
        "browser_push_enabled": False,
    }


def test_notification_opt_out_suppresses_before_claim(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    auth = headers()
    _, automation = create_goal_and_automation(client, auth)
    accepted = automation_container.automations.accept_occurrence(
        automation["id"],
        1,
        utcnow().replace(microsecond=0),
    )
    assert accepted["state"] == "accepted"

    saved = client.put(
        "/api/v1/notification-preferences",
        headers=auth,
        json={
            "in_app_enabled": False,
            "automation_updates_enabled": True,
        "browser_push_enabled": False,
        },
    )
    assert saved.status_code == 200
    assert automation_container.notifications.claim_notifications() == []

    with automation_container.repository.sessions() as db:
        notification = db.scalar(
            select(Notification).where(
                Notification.occurrence_id == accepted["occurrence_id"]
            )
        )
        assert notification is not None
        outbox = db.get(NotificationOutbox, notification.id)
        assert notification.state == "suppressed"
        assert outbox is not None and outbox.delivered is True
    assert client.get("/api/v1/notifications", headers=auth).json()["notifications"] == []


def test_notification_revocation_after_claim_is_rechecked_at_delivery(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    auth = headers()
    _, automation = create_goal_and_automation(client, auth)
    accepted = automation_container.automations.accept_occurrence(
        automation["id"],
        1,
        utcnow().replace(microsecond=0),
    )
    assert accepted["state"] == "accepted"

    claimed = automation_container.notifications.claim_notifications()
    assert len(claimed) == 1

    saved = client.put(
        "/api/v1/notification-preferences",
        headers=auth,
        json={
            "in_app_enabled": True,
            "automation_updates_enabled": False,
        "browser_push_enabled": False,
        },
    )
    assert saved.status_code == 200
    automation_container.notifications.deliver_notification(claimed[0])

    with automation_container.repository.sessions() as db:
        notification = db.get(Notification, claimed[0])
        outbox = db.get(NotificationOutbox, claimed[0])
        assert notification is not None and notification.state == "suppressed"
        assert outbox is not None and outbox.delivered is True
        assert outbox.lease_until is None
    assert client.get("/api/v1/notifications", headers=auth).json()["notifications"] == []


def test_notification_preferences_reject_unreviewed_fields(automation_client):
    client, headers = automation_client
    response = client.put(
        "/api/v1/notification-preferences",
        headers=headers(),
        json={
            "in_app_enabled": True,
            "automation_updates_enabled": True,
        "browser_push_enabled": False,
            "email_enabled": True,
        },
    )
    assert response.status_code == 422


def test_browser_push_is_explicit_durable_generic_and_rechecks_consent(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    auth = headers()
    settings = replace(
        automation_container.settings,
        browser_push_enabled=True,
        web_push_vapid_private_key=b64url_encode((1).to_bytes(32, "big")),
        web_push_vapid_subject="mailto:ops@example.test",
        web_push_encryption_key=b64url_encode(b"3" * 32),
    )
    sent = []

    class Response:
        status_code = 201

    def requester(url, **kwargs):
        sent.append((url, kwargs))
        return Response()

    automation_container.settings = settings
    automation_container.notifications.settings = settings
    automation_container.notifications.web_push_sender = WebPushSender(
        settings, requester=requester
    )
    automation_container.notifications.web_push_vault = WebPushSubscriptionVault(settings)

    config = client.get("/api/v1/browser-push/config", headers=auth)
    assert config.status_code == 200
    assert config.json()["enabled"] is True
    assert config.json()["application_server_key"]

    ua_private = ec.generate_private_key(ec.SECP256R1())
    ua_public = ua_private.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    endpoint = "https://fcm.googleapis.com/fcm/send/test-subscription"
    subscription = client.put(
        "/api/v1/browser-push/subscriptions",
        headers=auth,
        json={
            "endpoint": endpoint,
            "p256dh": b64url_encode(ua_public),
            "auth": b64url_encode(b"a" * 16),
            "expiration_time": None,
        },
    )
    assert subscription.status_code == 200
    assert subscription.json()["active"] is True

    preferences = client.put(
        "/api/v1/notification-preferences",
        headers=auth,
        json={
            "in_app_enabled": True,
            "automation_updates_enabled": True,
            "browser_push_enabled": True,
        },
    )
    assert preferences.status_code == 200

    _, automation = create_goal_and_automation(client, auth)
    automation_container.automations.accept_occurrence(
        automation["id"], 1, utcnow().replace(microsecond=0)
    )
    notice_id = automation_container.notifications.claim_notifications()[0]
    automation_container.notifications.deliver_notification(notice_id)
    assert client.post(f"/api/v1/notifications/{notice_id}/read", headers=auth).status_code == 200

    with automation_container.repository.sessions() as db:
        owner = db.scalar(select(Account).where(Account.subject == "alice"))
        assert owner is not None
        before_runs = len(db.scalars(select(AgentRun).where(AgentRun.owner_id == owner.id)).all())

    claimed = automation_container.notifications.claim_browser_push_deliveries()
    assert len(claimed) == 1
    automation_container.notifications.deliver_browser_push(claimed[0])
    assert len(sent) == 1
    assert sent[0][0] == endpoint
    assert b"You have a new Shuddho update." not in sent[0][1]["content"]
    assert sent[0][1]["headers"]["Content-Encoding"] == "aes128gcm"

    with automation_container.repository.sessions() as db:
        delivery = db.get(BrowserPushDelivery, claimed[0])
        assert delivery is not None
        assert delivery.state == "provider_accepted"
        assert delivery.provider_status == 201
        subscription_row = db.scalar(select(BrowserPushSubscription).where(
            BrowserPushSubscription.owner_id == delivery.owner_id
        ))
        assert subscription_row is not None and subscription_row.active is True
        assert len(db.scalars(select(AgentRun).where(AgentRun.owner_id == delivery.owner_id)).all()) == before_runs

    receipts = client.get("/api/v1/browser-push/deliveries", headers=auth)
    assert receipts.status_code == 200
    assert receipts.json()["enabled"] is True
    receipt = next(item for item in receipts.json()["deliveries"] if item["id"] == claimed[0])
    assert receipt["notification_id"] == notice_id
    assert receipt["state"] == "provider_accepted"
    assert receipt["provider_status"] == 201
    assert receipt["attempts"] == 1
    assert receipt["accepted_at"]
    assert "subscription_id" not in receipt

    bob_receipts = client.get("/api/v1/browser-push/deliveries", headers=headers("bob"))
    assert bob_receipts.status_code == 200
    assert claimed[0] not in {item["id"] for item in bob_receipts.json()["deliveries"]}

    with automation_container.repository.sessions() as db:
        delivered = db.get(Notification, notice_id)
        assert delivered is not None
        workspace_id = delivered.workspace_id
        owner_id = delivered.owner_id
    with automation_container.repository.sessions.begin() as db:
        expired_id = automation_container.notifications.enqueue_pending(
            db,
            owner=owner_id,
            workspace_id=workspace_id,
            kind="automation_update",
            title="Expiring update",
            message="Do not push this after expiry.",
            visible_at=utcnow(),
            expires_at=utcnow() + timedelta(hours=1),
        )
    assert expired_id in automation_container.notifications.claim_notifications()
    automation_container.notifications.deliver_notification(expired_id)
    with automation_container.repository.sessions.begin() as db:
        expired_notice = db.get(Notification, expired_id)
        assert expired_notice is not None
        expired_notice.expires_at = utcnow() - timedelta(seconds=1)
    assert automation_container.notifications.claim_browser_push_deliveries() == []
    with automation_container.repository.sessions() as db:
        expired_delivery = db.scalar(select(BrowserPushDelivery).where(
            BrowserPushDelivery.notification_id == expired_id
        ))
        assert expired_delivery is not None
        assert expired_delivery.state == "suppressed"

    with automation_container.repository.sessions.begin() as db:
        second_id = automation_container.notifications.enqueue_pending(
            db,
            owner=owner_id,
            workspace_id=workspace_id,
            kind="automation_update",
            title="Private schedule detail",
            message="This content must stay inside Shuddho.",
            visible_at=utcnow(),
            expires_at=utcnow() + timedelta(hours=1),
        )
    assert second_id in automation_container.notifications.claim_notifications()
    automation_container.notifications.deliver_notification(second_id)
    push_id = automation_container.notifications.claim_browser_push_deliveries()[0]
    opted_out = client.put(
        "/api/v1/notification-preferences",
        headers=auth,
        json={
            "in_app_enabled": True,
            "automation_updates_enabled": True,
            "browser_push_enabled": False,
        },
    )
    assert opted_out.status_code == 200
    automation_container.notifications.deliver_browser_push(push_id)
    with automation_container.repository.sessions() as db:
        delivery = db.get(BrowserPushDelivery, push_id)
        assert delivery is not None
        assert delivery.state == "suppressed"
        assert delivery.error_code == "browser_push_opted_out"
    assert len(sent) == 1

    bob_auth = headers("bob")
    rebound = client.put(
        "/api/v1/browser-push/subscriptions",
        headers=bob_auth,
        json={
            "endpoint": endpoint,
            "p256dh": b64url_encode(ua_public),
            "auth": b64url_encode(b"a" * 16),
            "expiration_time": None,
        },
    )
    assert rebound.status_code == 200
    with automation_container.repository.sessions() as db:
        alice = db.scalar(select(Account).where(Account.subject == "alice"))
        bob = db.scalar(select(Account).where(Account.subject == "bob"))
        assert alice is not None and bob is not None
        active = db.scalars(select(BrowserPushSubscription).where(
            BrowserPushSubscription.endpoint_hash == endpoint_fingerprint(endpoint),
            BrowserPushSubscription.active.is_(True),
        )).all()
        assert len(active) == 1
        assert active[0].owner_id == bob.id


def test_browser_push_device_status_limit_and_pending_index(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    auth = headers()
    settings = replace(
        automation_container.settings,
        browser_push_enabled=True,
        max_browser_push_subscriptions=2,
        web_push_vapid_private_key=b64url_encode((1).to_bytes(32, "big")),
        web_push_vapid_subject="mailto:ops@example.test",
        web_push_encryption_key=b64url_encode(b"4" * 32),
    )
    automation_container.settings = settings
    automation_container.notifications.settings = settings
    automation_container.notifications.web_push_sender = WebPushSender(settings, requester=lambda *_args, **_kwargs: None)
    automation_container.notifications.web_push_vault = WebPushSubscriptionVault(settings)

    ua_private = ec.generate_private_key(ec.SECP256R1())
    ua_public = b64url_encode(ua_private.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    ))
    auth_secret = b64url_encode(b"b" * 16)

    endpoints = [
        f"https://fcm.googleapis.com/fcm/send/device-{index}"
        for index in range(3)
    ]
    for endpoint in endpoints[:2]:
        response = client.put(
            "/api/v1/browser-push/subscriptions",
            headers=auth,
            json={"endpoint": endpoint, "p256dh": ua_public, "auth": auth_secret, "expiration_time": None},
        )
        assert response.status_code == 200
        status = client.post(
            "/api/v1/browser-push/subscriptions/status",
            headers=auth,
            json={"endpoint": endpoint},
        )
        assert status.status_code == 200 and status.json() == {"active": True}
        other_owner_status = client.post(
            "/api/v1/browser-push/subscriptions/status",
            headers=headers("bob"),
            json={"endpoint": endpoint},
        )
        assert other_owner_status.status_code == 200
        assert other_owner_status.json() == {"active": False}

    limited = client.put(
        "/api/v1/browser-push/subscriptions",
        headers=auth,
        json={"endpoint": endpoints[2], "p256dh": ua_public, "auth": auth_secret, "expiration_time": None},
    )
    assert limited.status_code == 409
    assert limited.json()["error"]["code"] == "browser_push_subscription_limit"

    # Updating an existing device remains allowed at the active-device limit.
    replay = client.put(
        "/api/v1/browser-push/subscriptions",
        headers=auth,
        json={"endpoint": endpoints[0], "p256dh": ua_public, "auth": auth_secret, "expiration_time": None},
    )
    assert replay.status_code == 200

    with automation_container.repository.sessions() as db:
        indexes = {item["name"] for item in inspect(db.bind).get_indexes("cw_browser_push_deliveries")}
        assert "ix_cw_browser_push_delivery_pending_created" in indexes


def test_browser_push_local_secret_failure_is_not_unknown_transport(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    auth = headers()
    settings = replace(
        automation_container.settings,
        browser_push_enabled=True,
        web_push_vapid_private_key=b64url_encode((1).to_bytes(32, "big")),
        web_push_vapid_subject="mailto:ops@example.test",
        web_push_encryption_key=b64url_encode(b"5" * 32),
    )

    class Response:
        status_code = 201

    automation_container.settings = settings
    automation_container.notifications.settings = settings
    automation_container.notifications.web_push_sender = WebPushSender(
        settings, requester=lambda *_args, **_kwargs: Response()
    )
    automation_container.notifications.web_push_vault = WebPushSubscriptionVault(settings)

    ua_private = ec.generate_private_key(ec.SECP256R1())
    endpoint = "https://fcm.googleapis.com/fcm/send/unreadable-device"
    registered = client.put(
        "/api/v1/browser-push/subscriptions",
        headers=auth,
        json={
            "endpoint": endpoint,
            "p256dh": b64url_encode(ua_private.public_key().public_bytes(
                serialization.Encoding.X962,
                serialization.PublicFormat.UncompressedPoint,
            )),
            "auth": b64url_encode(b"c" * 16),
            "expiration_time": None,
        },
    )
    assert registered.status_code == 200
    assert client.put(
        "/api/v1/notification-preferences",
        headers=auth,
        json={"in_app_enabled": True, "automation_updates_enabled": True, "browser_push_enabled": True},
    ).status_code == 200

    _, automation = create_goal_and_automation(client, auth)
    automation_container.automations.accept_occurrence(
        automation["id"], 1, utcnow().replace(microsecond=0)
    )
    notice_id = automation_container.notifications.claim_notifications()[0]
    automation_container.notifications.deliver_notification(notice_id)
    delivery_id = automation_container.notifications.claim_browser_push_deliveries()[0]
    with automation_container.repository.sessions.begin() as db:
        subscription = db.scalar(select(BrowserPushSubscription).where(
            BrowserPushSubscription.endpoint_hash == endpoint_fingerprint(endpoint)
        ))
        assert subscription is not None
        subscription.subscription_ciphertext = "corrupted"

    automation_container.notifications.deliver_browser_push(delivery_id)
    with automation_container.repository.sessions() as db:
        delivery = db.get(BrowserPushDelivery, delivery_id)
        subscription = db.scalar(select(BrowserPushSubscription).where(
            BrowserPushSubscription.endpoint_hash == endpoint_fingerprint(endpoint)
        ))
        assert delivery is not None and delivery.state == "failed"
        assert delivery.error_code == "browser_push_subscription_unreadable"
        assert subscription is not None and subscription.active is False


def test_buffer_one_keeps_only_one_waiting_occurrence(automation_client, automation_container):
    client, headers = automation_client
    auth = headers()
    goal = client.post(
        "/api/v1/goals",
        headers=auth | {"Idempotency-Key": "buffer-goal"},
        json=goal_payload(),
    ).json()
    body = automation_payload(goal)
    body["overlap_policy"] = "buffer_one"
    automation = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "buffer-automation"},
        json=body,
    ).json()
    due = utcnow().replace(microsecond=0)

    first = automation_container.automations.accept_occurrence(automation["id"], 1, due)
    assert first["state"] == "accepted"
    buffered = automation_container.automations.accept_occurrence(
        automation["id"], 1, due + timedelta(minutes=1)
    )
    assert buffered["state"] == "buffered"
    overflow = automation_container.automations.accept_occurrence(
        automation["id"], 1, due + timedelta(minutes=2)
    )
    assert overflow["state"] == "skipped" and overflow["reason"] == "buffer_full"
    assert automation_container.automations.claim_buffered_occurrences() == []

    with automation_container.repository.sessions.begin() as db:
        db.get(AgentRun, first["run_id"]).state = "completed"

    ready = automation_container.automations.claim_buffered_occurrences()
    assert len(ready) == 1
    assert automation_container.automations.claim_buffered_occurrences() == []
    with automation_container.repository.sessions.begin() as db:
        occurrence = db.get(AutomationOccurrence, buffered["occurrence_id"])
        occurrence.updated_at = utcnow() - timedelta(seconds=31)
    reclaimed = automation_container.automations.claim_buffered_occurrences()
    assert len(reclaimed) == 1 and reclaimed[0]["automation_id"] == automation["id"]

    released = automation_container.automations.accept_occurrence(
        reclaimed[0]["automation_id"],
        reclaimed[0]["revision"],
        __import__("datetime").datetime.fromisoformat(reclaimed[0]["due_at"]),
    )
    assert released["state"] == "accepted"
    assert released["run_id"] != first["run_id"]


def test_stale_expired_and_kill_switch_occurrences_never_start_work(automation_client, automation_container):
    client, headers = automation_client
    auth = headers()
    _, automation = create_goal_and_automation(client, auth)
    due = utcnow().replace(microsecond=0)

    revised = client.patch(
        f'/api/v1/automations/{automation["id"]}', headers=auth,
        json={"expected_revision": 1, "schedule": {"kind": "daily", "hour": 9, "minute": 0, "weekdays": []}},
    ).json()
    stale = automation_container.automations.accept_occurrence(automation["id"], 1, due)
    assert stale["state"] == "skipped" and stale["reason"] == "stale_revision"

    automation_container.automations.settings = replace(automation_container.settings, automations_enabled=False)
    killed = automation_container.automations.accept_occurrence(automation["id"], revised["revision"], due + timedelta(seconds=1))
    assert killed["state"] == "skipped" and killed["reason"] == "kill_switch"


def test_catchup_window_and_expiry_skip_late_occurrences(automation_client, automation_container):
    client, headers = automation_client
    auth = headers()
    goal = client.post(
        "/api/v1/goals",
        headers=auth | {"Idempotency-Key": "expiry-goal"},
        json=goal_payload(),
    ).json()

    body = automation_payload(goal)
    body["catchup_window_seconds"] = 60
    body["expires_at"] = (utcnow() + timedelta(minutes=5)).isoformat()
    automation = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "expiry-automation"},
        json=body,
    ).json()

    late = automation_container.automations.accept_occurrence(
        automation["id"], 1, utcnow() - timedelta(minutes=2)
    )
    assert late["state"] == "skipped" and late["reason"] == "catchup_window"

    expired_due = utcnow() + timedelta(minutes=10)
    expired = automation_container.automations.accept_occurrence(
        automation["id"], 1, expired_due
    )
    assert expired["state"] == "skipped" and expired["reason"] == "expired"

    # A due time inside the catch-up window is still unauthorized once the
    # automation itself has expired. Expiry is evaluated against both due_at
    # and admission time, not only against the historical due timestamp.
    expired_at = utcnow().replace(microsecond=0) - timedelta(seconds=2)
    with automation_container.repository.sessions.begin() as db:
        db.get(Automation, automation["id"]).expires_at = expired_at
    due_before_expiry = expired_at - timedelta(seconds=10)
    expired_catchup = automation_container.automations.accept_occurrence(
        automation["id"], 1, due_before_expiry
    )
    assert expired_catchup["state"] == "skipped"
    assert expired_catchup["reason"] == "expired"


def test_quiet_hours_delay_notification_visibility():
    from services.coworker.automation_repository import AutomationRepository
    due = __import__("datetime").datetime(2026, 9, 26, 17, 30, tzinfo=__import__("datetime").timezone.utc)
    visible = AutomationRepository._notification_visible_at(
        due, "Asia/Dhaka", {"start": "22:00", "end": "07:00"}
    )
    assert visible > due


def test_automations_are_fail_closed_without_dependencies(tmp_path):
    with pytest.raises(ValueError, match="Automations require"):
        Settings(
            database_url=f"sqlite:///{tmp_path / 'invalid.sqlite3'}",
            auth_issuer=ISSUER, environment="development", storage_backend="local",
            local_storage_path=tmp_path / "objects", automations_enabled=True,
        ).validate()

def test_event_automation_requires_connected_reads_and_runtime_v3(
    automation_client,
):
    client, headers = automation_client
    auth = headers()
    goal = client.post(
        "/api/v1/goals",
        headers=auth | {"Idempotency-Key": "event-dependency-goal"},
        json=goal_payload(),
    ).json()
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "event-dependency-automation"},
        json={
            **automation_payload(goal),
            "schedule": {
                "kind": "event",
                "grant_id": "00000000-0000-0000-0000-000000000001",
            },
        },
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "event_automation_unavailable"


def test_event_automation_reconciliation_never_creates_temporal_schedule():
    from services.coworker.automation_scheduler import AutomationScheduleReconciler, temporal_schedule

    value = {
        "id": "00000000-0000-0000-0000-000000000001",
        "revision": 3,
        "state": "active",
        "timezone": "UTC",
        "schedule": {
            "kind": "event",
            "grant_id": "00000000-0000-0000-0000-000000000002",
        },
        "overlap_policy": "skip",
        "catchup_window_seconds": 1800,
        "expires_at": None,
    }
    with pytest.raises(ValueError, match="do not use a Temporal Schedule"):
        temporal_schedule(value, "test-queue")

    class Handle:
        def __init__(self):
            self.deleted = False

        async def delete(self):
            self.deleted = True

    class Client:
        def __init__(self):
            self.handle = Handle()
            self.created = False

        def get_schedule_handle(self, _schedule_id):
            return self.handle

        async def create_schedule(self, *_args, **_kwargs):
            self.created = True
            raise AssertionError("event automation must not create a Temporal Schedule")

    fake = Client()
    enabled = __import__("asyncio").run(
        AutomationScheduleReconciler(fake, "test-queue").apply(value)
    )
    assert enabled is True
    assert fake.handle.deleted is True
    assert fake.created is False


def test_event_automation_migration_adds_recoverable_event_reference(
    automation_container,
):
    with automation_container.repository.sessions() as db:
        columns = {
            item["name"]
            for item in inspect(db.bind).get_columns("cw_automation_occurrences")
        }
        indexes = {
            item["name"]
            for item in inspect(db.bind).get_indexes("cw_automation_occurrences")
        }
    assert "trigger_event_id" in columns
    assert "ix_cw_automation_occurrences_trigger_event" in indexes


def _enable_briefings(container):
    settings = replace(
        container.settings,
        work_services_enabled=True,
        intelligent_planner_enabled=True,
        agent_runtime_v3_enabled=True,
        context_retrieval_enabled=True,
    )
    settings.validate()
    container.settings = settings
    container.repository.settings = settings
    container.agent.settings = settings
    container.automations.settings = settings
    container.notifications.settings = settings
    return settings


@pytest.fixture
def briefing_context_scope(automation_client, automation_container):
    """A document-only goal beside an unselected, relevant completed task."""
    from services.coworker.models import Step, Task
    from services.coworker.schemas import TaskCreate

    settings = _enable_briefings(automation_container)
    automation_container.context.settings = settings
    automation_container.memory.settings = settings
    client, headers = automation_client
    auth = headers()
    goal, _project_id, document_id, version_id = create_project_document_goal(
        client, auth, automation_container, key="briefing-context-goal",
    )
    approved_text = "Approved daily study briefing source: the mathematics exam is Friday."
    body = approved_text.encode()
    with automation_container.repository.sessions.begin() as db:
        owner = db.scalar(select(Account.id).where(Account.subject == "alice"))
        version = db.get(DocumentVersion, version_id)
        version.byte_size = len(body)
        version.sha256 = hashlib.sha256(body).hexdigest()
        object_key = version.object_key
    automation_container.storage.put(object_key, body, "text/plain")

    marker = "UNSELECTED_PRIOR_TASK_CONTEXT"
    prior, _ = automation_container.repository.create_task(
        owner,
        TaskCreate(instruction=goal["objective"], notes=marker, output_language="en"),
        "briefing-unselected-prior-task", enqueue=False,
    )
    with automation_container.repository.sessions.begin() as db:
        task = db.get(Task, prior["id"])
        task.state = "completed"
        task.phase = "complete"
        task.updated_at = utcnow()
        db.add(Step(task_id=task.id, phase="draft", output={"draft": {"summary": marker}}))
    return {
        "client": client, "auth": auth, "owner": owner, "goal": goal,
        "document_id": document_id, "version_id": version_id,
        "approved_text": approved_text, "unselected_marker": marker,
    }


@pytest.mark.parametrize("admission", ["scheduled", "manual"])
def test_goal_context_excludes_unselected_prior_tasks(
    automation_container, briefing_context_scope, monkeypatch, admission,
):
    scope = briefing_context_scope
    client, auth, goal = scope["client"], scope["auth"], scope["goal"]
    views = []
    source_maps = []
    if admission == "scheduled":
        response = client.post(
            "/api/v1/automations",
            headers=auth | {"Idempotency-Key": "briefing-context-automation"},
            json=briefing_automation_payload(goal),
        )
        assert response.status_code == 201, response.text
        automation = response.json()
        create_run = automation_container.agent.create
        committed_bindings = []

        def capture_after_run_commit(*args, **kwargs):
            run, created = create_run(*args, **kwargs)
            # At the first observable durable run/outbox boundary, its original
            # occurrence must already be linked and context owner-scoped.
            with automation_container.repository.sessions() as db:
                persisted = db.get(AgentRun, run["id"])
                linked = db.scalar(select(AutomationOccurrence.id).where(
                    AutomationOccurrence.run_id == run["id"],
                ))
                committed_bindings.append((persisted.goal_id, persisted.goal_revision, linked))
            views.append(automation_container.context.for_run(scope["owner"], run["id"]))
            context, source_map = automation_container.context.planner_context(scope["owner"], run["id"])
            views.append(context)
            source_maps.append(source_map)
            return run, created

        monkeypatch.setattr(automation_container.agent, "create", capture_after_run_commit)
        occurrence = automation_container.automations.accept_occurrence(
            automation["id"], automation["revision"], utcnow().replace(microsecond=0),
        )
        assert occurrence["state"] == "accepted"
        assert committed_bindings == [(goal["id"], goal["revision"], occurrence["occurrence_id"])]
        run_id = occurrence["run_id"]
    else:
        response = client.post(
            f'/api/v1/goals/{goal["id"]}/run',
            headers=auth | {"Idempotency-Key": "manual-goal-context-run"},
            json={"expected_revision": goal["revision"], "output_language": "en"},
        )
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]

    # The manual endpoint binds the goal but currently attaches no documents;
    # the scheduled briefing explicitly pins the goal's approved document.
    expected_versions = [scope["version_id"]] if admission == "scheduled" else []
    expected_precedence = ["workspace_document"] if admission == "scheduled" else []
    with automation_container.repository.sessions() as db:
        run = db.get(AgentRun, run_id)
        assert (run.goal_id, run.goal_revision) == (goal["id"], goal["revision"])
        assert run.input_versions == expected_versions
    assert goal["authorized_resources"] == [{"kind": "document", "reference": scope["document_id"]}]
    views.append(automation_container.context.for_run(scope["owner"], run_id))
    context, source_map = automation_container.context.planner_context(scope["owner"], run_id)
    views.append(context)
    source_maps.append(source_map)
    for view in views:
        assert [item["precedence"] for item in view["items"]] == expected_precedence
        if admission == "scheduled":
            assert scope["approved_text"] in view["items"][0]["excerpt"]
            assert 0 < view["budget"]["used_bytes"] <= view["budget"]["limit_bytes"]
        else:
            assert view["budget"]["used_bytes"] == 0
        assert scope["unselected_marker"] not in json.dumps(view)
    assert all(source.get("type") != "prior_task" for sources in source_maps for source in sources.values())


def test_briefing_model_requests_exclude_unselected_prior_tasks(
    automation_container, briefing_context_scope,
):
    """Capture real serialized planner and generation requests at the HTTP boundary."""
    from coworker_samples import work_draft
    from services.coworker.agent_planning_model import DeepSeekAgentPlanner
    from services.coworker.agent_runtime import AgentRuntime
    from services.coworker.drafting import DeepSeekDraftModel
    from services.coworker.models import Task
    from services.coworker.runner import DocumentRunner

    scope = briefing_context_scope
    client, auth, goal = scope["client"], scope["auth"], scope["goal"]
    settings = replace(automation_container.settings, deepseek_api_key="synthetic-test-key")
    automation_container.settings = settings
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "briefing-model-context-automation"},
        json=briefing_automation_payload(goal),
    )
    assert response.status_code == 201, response.text
    automation = response.json()
    occurrence = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], utcnow().replace(microsecond=0),
    )
    assert occurrence["state"] == "accepted"
    requests = {"planner": [], "draft": []}

    def completion(value):
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(value)}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 4, "total_tokens": 24},
        })

    def planner_provider(request):
        payload = json.loads(request.content)
        requests["planner"].append(payload)
        prompt = json.loads(payload["messages"][-1]["content"])
        # Echo supplied context, so any unauthorized excerpt would flow through
        # the real decision, invocation, task extraction and generation path.
        excerpts = [item["excerpt"] for item in prompt["dependencies"]["context"]["items"]]
        return completion({
            "decision": "next_step", "tool": "daily_plan.create",
            "objective": goal["objective"] + "\n" + "\n".join(excerpts),
        })

    def draft_provider(request):
        payload = json.loads(request.content)
        requests["draft"].append(payload)
        prompt = json.loads(payload["messages"][-1]["content"])
        sources = prompt["context"]["sources"]
        return completion(work_draft("daily_plan", source_ids=[source["id"] for source in sources]).model_dump())

    runtime = AgentRuntime(
        automation_container,
        DocumentRunner(automation_container, DeepSeekDraftModel(settings, httpx.MockTransport(draft_provider))),
        planner=DeepSeekAgentPlanner(settings, httpx.MockTransport(planner_provider)),
    )
    decision = asyncio.run(runtime.decide_v3(occurrence["run_id"], activity_key="briefing-context-decision"))
    assert decision == {"decision": "next_step", "ordinal": 1}
    assert asyncio.run(runtime.execute_step(occurrence["run_id"], 1)) == {"status": "completed"}
    assert {name: len(values) for name, values in requests.items()} == {"planner": 1, "draft": 1}
    leaked_boundaries = [
        name for name, values in requests.items() if scope["unselected_marker"] in json.dumps(values)
    ]
    assert leaked_boundaries == []
    for values in requests.values():
        assert scope["approved_text"] in json.dumps(values)
    with automation_container.repository.sessions() as db:
        run = db.get(AgentRun, occurrence["run_id"])
        assert run.input_versions == [scope["version_id"]]
        task_id = db.scalar(select(Task.id).where(Task.agent_run_id == run.id))
    saved = automation_container.agent.get(scope["owner"], occurrence["run_id"])
    task = automation_container.repository.get_task(scope["owner"], task_id)
    assert saved["planner_calls"] == 1 and saved["planner_actual_tokens"] == 24
    assert task["state"] == "completed" and task["usage"]["model_attempts"] == 1
    assert task["usage"]["accounted_tokens"] == 24


def test_project_goal_persists_owner_project_and_revision_scope(automation_client, automation_container):
    client, headers = automation_client
    auth = headers()
    goal, project_id, document_id, _version_id = create_project_document_goal(
        client, auth, automation_container, key="project-bound-goal",
    )
    assert goal["project_id"] == project_id
    assert goal["authorized_resources"] == [{"kind": "document", "reference": document_id}]
    revisions = client.get(f'/api/v1/goals/{goal["id"]}/revisions', headers=auth)
    assert revisions.status_code == 200
    assert revisions.json()["revisions"][0]["snapshot"]["project_id"] == project_id


def test_project_goal_rejects_documents_not_linked_to_the_selected_project(
    automation_client, automation_container,
):
    client, headers = automation_client
    auth = headers()
    assert client.get("/api/v1/goals", headers=auth).status_code == 200
    project_id, document_id = str(uuid4()), str(uuid4())
    with automation_container.repository.sessions.begin() as db:
        owner = db.scalar(select(Account).where(Account.subject == "alice"))
        workspace = db.scalar(select(Workspace).where(Workspace.owner_id == owner.id))
        now = utcnow()
        db.add(Project(
            id=project_id, owner_id=owner.id, idempotency_key="unlinked-project",
            fingerprint="e" * 64, name="Unlinked project", description="",
            revision=1, deleted=False, created_at=now, updated_at=now,
        ))
        db.add(Document(
            id=document_id, owner_id=owner.id, workspace_id=workspace.id,
            filename="not-linked.txt",
        ))
        db.flush()
        db.add(DocumentVersion(
            id=str(uuid4()), document_id=document_id, owner_id=owner.id, version=1,
            kind="txt", byte_size=10, sha256="b" * 64, object_key="inputs/unlinked",
            state="uploaded", expires_at=now + timedelta(days=7),
        ))
    payload = goal_payload()
    payload["project_id"] = project_id
    payload["authorized_resources"] = [{"kind": "document", "reference": document_id}]
    response = client.post(
        "/api/v1/goals", headers=auth | {"Idempotency-Key": "unlinked-goal"}, json=payload,
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "project_document_unlinked"


def test_briefing_requires_an_owned_project_and_one_to_five_current_documents(
    automation_client, automation_container,
):
    client, headers = automation_client
    auth = headers()
    _enable_briefings(automation_container)
    goal = client.post(
        "/api/v1/goals", headers=auth | {"Idempotency-Key": "unprojected-briefing-goal"},
        json=goal_payload(),
    ).json()
    body = briefing_automation_payload(goal)
    response = client.post(
        "/api/v1/automations", headers=auth | {"Idempotency-Key": "unprojected-briefing"},
        json=body,
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "briefing_project_required"


def test_briefing_requires_explicit_future_expiry(automation_client, automation_container):
    client, headers = automation_client
    auth = headers()
    _enable_briefings(automation_container)
    goal, _project_id, _document_id, _version_id = create_project_document_goal(
        client, auth, automation_container, key="briefing-expiry-goal",
    )
    body = automation_payload(goal)
    body["run_profile"] = "briefing"
    response = client.post(
        "/api/v1/automations", headers=auth | {"Idempotency-Key": "briefing-no-expiry"},
        json=body,
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "briefing_expiry_required"


def test_daily_briefing_requires_runtime_v3_planner_and_work_services(
    automation_client,
):
    client, headers = automation_client
    auth = headers()
    goal = client.post(
        "/api/v1/goals",
        headers=auth | {"Idempotency-Key": "briefing-dependency-goal"},
        json=goal_payload(),
    ).json()
    body = automation_payload(goal)
    body["run_profile"] = "briefing"
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "briefing-dependency-automation"},
        json=body,
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "briefing_unavailable"


@pytest.mark.parametrize("output_language", ["en", "ar", "pt-BR"])
def test_daily_briefing_starts_one_runtime_v3_daily_plan_run_and_notifies_completion(
    output_language,
    automation_client,
    automation_container,
):
    client, headers = automation_client
    auth = headers()
    _enable_briefings(automation_container)
    goal, project_id, document_id, version_id = create_project_document_goal(
        client, auth, automation_container, key="briefing-goal",
    )
    assert goal["project_id"] == project_id
    body = briefing_automation_payload(goal)
    body["output_language"] = output_language
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "briefing-automation"},
        json=body,
    )
    assert response.status_code == 201
    automation = response.json()
    assert automation["output_language"] == output_language
    assert automation["run_profile"] == "briefing"
    assert automation["connector_read_grant_ids"] == []

    due = utcnow().replace(microsecond=0)
    first = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], due
    )
    replay = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], due
    )
    assert first["state"] == "accepted"
    assert replay["run_id"] == first["run_id"] and replay["replayed"] is True

    with automation_container.repository.sessions() as db:
        run = db.get(AgentRun, first["run_id"])
        assert run is not None
        assert run.output_language == output_language
        assert run.runtime_version == 3
        assert run.tool_allowlist == ["daily_plan.create"]
        assert run.connector_read_grant_ids == []
        assert run.action_ids == []
        # AgentRun stores immutable document-version pins, not document_ids.
        assert run.input_versions == [version_id]
        persisted_version = db.get(DocumentVersion, run.input_versions[0])
        assert persisted_version is not None
        assert persisted_version.document_id == document_id
        assert persisted_version.owner_id == run.owner_id
        # A briefing produces no owner-visible notice before its result exists.
        notices = db.scalars(select(Notification).where(
            Notification.automation_id == automation["id"],
        )).all()
        assert notices == []

    with automation_container.repository.sessions.begin() as db:
        run = db.get(AgentRun, first["run_id"])
        run.state = "completed"

    automation_container.automations.notify_run_completed(first["run_id"])
    automation_container.automations.notify_run_completed(first["run_id"])
    with automation_container.repository.sessions() as db:
        completed = db.scalars(select(Notification).where(
            Notification.automation_id == automation["id"],
            Notification.kind == "automation_completed",
        )).all()
        assert len(completed) == 1
        assert completed[0].title == "Briefing ready"
        assert "daily/weekly briefing" in completed[0].message
        assert completed[0].occurrence_id == first["occurrence_id"]
        notices = db.scalars(select(Notification).where(
            Notification.automation_id == automation["id"],
        )).all()
        assert len(notices) == 1
        assert notices[0].id == completed[0].id


def test_day7_occurrence_blocks_when_a_selected_document_is_unlinked_from_its_project(
    automation_client, automation_container,
):
    client, headers = automation_client
    auth = headers()
    _enable_briefings(automation_container)
    goal, project_id, document_id, _version_id = create_project_document_goal(
        client, auth, automation_container, key="revoked-project-goal",
    )
    body = briefing_automation_payload(goal)
    response = client.post(
        "/api/v1/automations", headers=auth | {"Idempotency-Key": "revoked-project-automation"},
        json=body,
    )
    assert response.status_code == 201
    automation = response.json()
    with automation_container.repository.sessions.begin() as db:
        db.execute(delete(ProjectResource).where(
            ProjectResource.project_id == project_id,
            ProjectResource.owner_id == db.scalar(
                select(Account.id).where(Account.subject == "alice")
            ),
            ProjectResource.resource_type == "document",
            ProjectResource.resource_id == document_id,
        ))
    occurrence = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], utcnow().replace(microsecond=0),
    )
    assert occurrence["state"] == "blocked"
    assert occurrence["reason"] == "project_document_unlinked"
    assert occurrence["run_id"] is None


def test_day7_briefing_refreshes_document_versions_replays_and_pauses(
    automation_client, automation_container, monkeypatch,
):
    """Controlled daily due timestamps; real daily wake-up needs operated staging."""
    client, headers = automation_client
    auth = headers()
    settings = _enable_briefings(automation_container)
    goal, project_id, document_id, v1 = create_project_document_goal(
        client, auth, automation_container, key="day7-goal",
    )
    assert goal["project_id"] == project_id
    v2 = str(uuid4())
    with automation_container.repository.sessions() as db:
        owner_id = db.scalar(select(Account.id).where(Account.subject == "alice"))
    body = briefing_automation_payload(goal)
    body["schedule"] = {"kind": "daily", "hour": 23, "minute": 10, "weekdays": []}
    body["quiet_hours"] = {"start": "22:00", "end": "07:00"}
    response = client.post("/api/v1/automations", headers=auth | {"Idempotency-Key": "day7-briefing"}, json=body)
    assert response.status_code == 201
    automation = response.json()
    due = (utcnow() + timedelta(days=1)).astimezone(ZoneInfo("Asia/Dhaka"))
    due = due.replace(hour=23, minute=10, second=0, microsecond=0).astimezone(timezone.utc)
    first = automation_container.automations.accept_occurrence(automation["id"], 1, due)
    assert first["state"] == "accepted"
    replay = automation_container.automations.accept_occurrence(automation["id"], 1, due)
    assert replay["replayed"] and replay["run_id"] == first["run_id"]
    assert client.get(f'/api/v1/agent-runs/{first["run_id"]}', headers=auth).json()["input_version_ids"] == [v1]
    with automation_container.repository.sessions.begin() as db:
        assert db.get(AgentRun, first["run_id"]).input_versions == [v1]
        db.get(AgentRun, first["run_id"]).state = "completed"
        # The owner gets one completion notice, never a premature start notice.
        notices = db.scalars(select(Notification).where(
            Notification.automation_id == automation["id"],
        )).all()
        assert notices == []
    # Retain the independent source-level quiet-hours boundary from main.
    assert automation_container.notifications.visible_at_after_quiet_hours(
        due, "Asia/Dhaka", body["quiet_hours"],
    ) > due
    # The controlled clock places completion in the profile's quiet hours.
    # This test checks deferral logic, not a natural Temporal firing.
    with monkeypatch.context() as patch:
        patch.setattr("services.coworker.automation_repository.utcnow", lambda: due)
        automation_container.automations.notify_run_completed(first["run_id"])
        automation_container.automations.notify_run_completed(first["run_id"])
    with automation_container.repository.sessions() as db:
        first_notices = db.scalars(select(Notification).where(
            Notification.occurrence_id == first["occurrence_id"],
        )).all()
        assert len(first_notices) == 1
        assert first_notices[0].kind == "automation_completed"
        assert first_notices[0].visible_at.replace(tzinfo=timezone.utc) > due
    with automation_container.repository.sessions.begin() as db:
        db.add(DocumentVersion(
            id=v2, document_id=document_id, owner_id=owner_id, version=2,
            kind="txt", byte_size=12, sha256="b" * 64,
            object_key="inputs/progress-2", state="uploaded", expires_at=utcnow() + timedelta(days=7),
        ))
    restarted = Container.create(settings)
    try:
        second = restarted.automations.accept_occurrence(automation["id"], 1, due + timedelta(days=1))
        assert second["state"] == "accepted"
        assert second["run_id"] != first["run_id"]
        assert client.get(f'/api/v1/agent-runs/{second["run_id"]}', headers=auth).json()["input_version_ids"] == [v2]
        with restarted.repository.sessions() as db:
            assert db.get(AgentRun, first["run_id"]).input_versions == [v1]
            assert db.get(AgentRun, second["run_id"]).input_versions == [v2]
        with restarted.repository.sessions.begin() as db:
            db.get(AgentRun, second["run_id"]).state = "completed"
        with monkeypatch.context() as patch:
            patch.setattr(
                "services.coworker.automation_repository.utcnow",
                lambda: due + timedelta(days=1),
            )
            restarted.automations.notify_run_completed(second["run_id"])
            restarted.automations.notify_run_completed(second["run_id"])
        with restarted.repository.sessions.begin() as db:
            # The latest uploaded version has expired, while an older version remains.
            db.get(DocumentVersion, v2).expires_at = utcnow() - timedelta(seconds=1)
        expired = restarted.automations.accept_occurrence(automation["id"], 1, due + timedelta(days=2))
        assert expired["run_id"] is None and expired["state"] in {"blocked", "skipped"}
        with restarted.repository.sessions.begin() as db:
            db.get(Document, document_id).deleted = True
        rejected = restarted.automations.accept_occurrence(automation["id"], 1, due + timedelta(days=3))
        assert rejected["run_id"] is None and rejected["state"] in {"blocked", "skipped"}
        paused = client.post(f'/api/v1/automations/{automation["id"]}/pause',
                             headers=auth, json={"expected_revision": 1})
        assert paused.status_code == 200
        stopped = restarted.automations.accept_occurrence(automation["id"], 1, due + timedelta(days=4))
        assert stopped["state"] == "skipped"
        with restarted.repository.sessions() as db:
            assert len(db.scalars(select(AgentRun).where(AgentRun.goal_id == goal["id"])).all()) == 2
            notices = db.scalars(select(Notification).where(
                Notification.automation_id == automation["id"],
            )).all()
            assert len(notices) == 2
            assert {row.kind for row in notices} == {"automation_completed"}
            assert {row.occurrence_id for row in notices} == {
                first["occurrence_id"], second["occurrence_id"],
            }
            assert len({row.id for row in notices}) == 2
            by_occurrence = {row.occurrence_id: row for row in notices}
            assert (
                by_occurrence[second["occurrence_id"]].visible_at.replace(tzinfo=timezone.utc)
                > due + timedelta(days=1)
            )
    finally:
        restarted.repository.sessions.kw["bind"].dispose()


def test_briefing_profile_is_time_based_and_run_tool_scope_is_fail_closed(
    automation_client,
    automation_container,
):
    from services.coworker.agent_planner import intelligent_tool_names

    client, headers = automation_client
    auth = headers()
    settings = _enable_briefings(automation_container)
    assert intelligent_tool_names(
        settings,
        goal="Prepare the private briefing.",
        runtime_version=3,
        tool_allowlist=["daily_plan.create"],
    ) == ["daily_plan.create"]

    goal = client.post(
        "/api/v1/goals",
        headers=auth | {"Idempotency-Key": "briefing-event-goal"},
        json=goal_payload(),
    ).json()
    body = automation_payload(goal)
    body["run_profile"] = "briefing"
    body["schedule"] = {
        "kind": "event",
        "grant_id": "00000000-0000-0000-0000-000000000001",
    }
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "briefing-event-automation"},
        json=body,
    )
    assert response.status_code == 409
    # Event-trigger validation may fail before briefing validation when no grant
    # exists; either way, a briefing can never gain event-trigger authority.
    assert response.json()["error"]["code"] in {
        "event_automation_unavailable",
        "event_automation_grant_unavailable",
        "briefing_trigger_scope",
    }


def test_proactive_briefing_migration_adds_bounded_scope_columns(
    automation_container,
):
    with automation_container.repository.sessions() as db:
        run_columns = {
            item["name"]
            for item in inspect(db.bind).get_columns("cw_agent_runs")
        }
        automation_columns = {
            item["name"]
            for item in inspect(db.bind).get_columns("cw_automations")
        }
    assert "tool_allowlist" in run_columns
    assert {"run_profile", "connector_read_grant_ids"} <= automation_columns


def test_meeting_schedule_contract_is_temporal_bounded_and_timezone_aware():
    from services.coworker.automation_scheduler import temporal_schedule

    value = {
        "id": "00000000-0000-0000-0000-000000000001",
        "revision": 4,
        "state": "active",
        "timezone": "Asia/Dhaka",
        "schedule": {
            "kind": "meeting",
            "grant_id": "00000000-0000-0000-0000-000000000002",
            "preparation_minutes": 30,
            "scan_interval_minutes": 15,
        },
        "overlap_policy": "skip",
        "catchup_window_seconds": 3600,
        "expires_at": None,
    }
    schedule = temporal_schedule(value, "test-queue")
    assert schedule.spec.time_zone_name == "Asia/Dhaka"
    assert schedule.spec.calendars[0].hour[0].start == 0
    assert schedule.spec.calendars[0].hour[0].end == 23
    assert [item.start for item in schedule.spec.calendars[0].minute] == [0, 15, 30, 45]
    assert schedule.policy.catchup_window == timedelta(seconds=3600)


def test_meeting_coworker_migration_adds_exact_source_recovery_fields(
    automation_container,
):
    with automation_container.repository.sessions() as db:
        run_columns = {
            item["name"]
            for item in inspect(db.bind).get_columns("cw_agent_runs")
        }
        occurrence_columns = {
            item["name"]
            for item in inspect(db.bind).get_columns("cw_automation_occurrences")
        }
    assert "connector_snapshot_ids" in run_columns
    assert {"trigger_snapshot_id", "trigger_start_at"} <= occurrence_columns



def _create_deadline_automation(
    client,
    auth,
    container,
    *,
    deadline_delta=timedelta(hours=20),
    catchup_window_seconds=3600,
):
    _enable_briefings(container)
    now = utcnow().replace(microsecond=0)
    body = goal_payload()
    body["deadline_at"] = (now + deadline_delta).isoformat()
    goal_response = client.post(
        "/api/v1/goals",
        headers=auth | {"Idempotency-Key": "deadline-recovery-goal"},
        json=body,
    )
    assert goal_response.status_code == 201
    goal = goal_response.json()
    automation_body = automation_payload(goal)
    automation_body["run_profile"] = "deadline"
    automation_body["catchup_window_seconds"] = catchup_window_seconds
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "deadline-recovery-automation"},
        json=automation_body,
    )
    assert response.status_code == 201, response.text
    return goal, response.json(), now


def _insert_pending_deadline_occurrence(container, automation, goal, scan_at):
    with container.repository.sessions.begin() as db:
        automation_row = db.get(Automation, automation["id"])
        goal_row = db.get(PersonalGoal, goal["id"])
        target = container.automations._deadline_target(goal_row, scan_at)
        assert target is not None
        key = container.automations.deadline_occurrence_key(
            automation_row.owner_id,
            automation_row.id,
            automation_row.revision,
            goal_row.revision,
            target,
        )
        occurrence = AutomationOccurrence(
            id=str(uuid4()),
            owner_id=automation_row.owner_id,
            automation_id=automation_row.id,
            automation_revision=automation_row.revision,
            occurrence_key=key,
            due_at=scan_at,
            state="accepting",
            reason=None,
            created_at=scan_at,
            updated_at=utcnow() - timedelta(seconds=31),
        )
        db.add(occurrence)
        db.flush()
        return occurrence.id


def test_deadline_occurrence_retries_transient_capacity_after_worker_restart_once(
    automation_client,
    automation_container,
    monkeypatch,
):
    client, headers = automation_client
    auth = headers()
    goal, automation, scan_at = _create_deadline_automation(client, auth, automation_container)

    agent = automation_container.automations.agent
    attempts = 0

    def reject_for_capacity(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        raise CoworkerError(
            "active_agent_limit",
            "The owner has reached the active run limit.",
            429,
        )

    monkeypatch.setattr(agent, "create", reject_for_capacity)
    first = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], scan_at
    )
    assert first["state"] == "accepting"
    assert first["reason"] == "active_agent_limit"
    assert first["run_id"] is None
    assert attempts == 1

    with automation_container.repository.sessions() as db:
        occurrence = db.get(AutomationOccurrence, first["occurrence_id"])
        assert occurrence is not None
        assert occurrence.state == "accepting"
        assert occurrence.reason == "active_agent_limit"
        assert db.scalars(
            select(AgentRun).where(AgentRun.goal_id == goal["id"])
        ).all() == []
        assert db.scalars(
            select(Notification).where(
                Notification.automation_id == automation["id"],
                Notification.kind == "automation_started",
            )
        ).all() == []

    with automation_container.repository.sessions.begin() as db:
        db.get(AutomationOccurrence, first["occurrence_id"]).updated_at = (
            utcnow() - timedelta(seconds=31)
        )

    restarted = Container.create(automation_container.settings)
    try:
        _enable_briefings(restarted)
        retry_attempts = 0
        retry_agent = restarted.automations.agent
        original_retry_create = retry_agent.create

        def count_retry(*args, **kwargs):
            nonlocal retry_attempts
            retry_attempts += 1
            return original_retry_create(*args, **kwargs)

        monkeypatch.setattr(retry_agent, "create", count_retry)
        claimed = restarted.automations.claim_buffered_occurrences()
        assert len(claimed) == 1
        assert claimed[0]["automation_id"] == automation["id"]
        retry_scan_at = datetime.fromisoformat(
            claimed[0]["due_at"].replace("Z", "+00:00")
        )
        second = restarted.automations.accept_occurrence(
            claimed[0]["automation_id"], claimed[0]["revision"], retry_scan_at
        )
        assert second["state"] == "accepted"
        assert second["occurrence_id"] == first["occurrence_id"]
        assert second["run_id"]
        assert retry_attempts == 1

        replay = restarted.automations.accept_occurrence(
            automation["id"], automation["revision"], retry_scan_at
        )
        assert replay["state"] == "accepted"
        assert replay["replayed"] is True
        assert replay["run_id"] == second["run_id"]
        assert retry_attempts == 1

        with restarted.repository.sessions() as db:
            occurrences = db.scalars(
                select(AutomationOccurrence).where(
                    AutomationOccurrence.automation_id == automation["id"]
                )
            ).all()
            runs = db.scalars(
                select(AgentRun).where(AgentRun.goal_id == goal["id"])
            ).all()
            notices = db.scalars(
                select(Notification).where(
                    Notification.automation_id == automation["id"],
                    Notification.kind == "automation_started",
                )
            ).all()
            assert len(occurrences) == 1
            assert occurrences[0].id == first["occurrence_id"]
            assert occurrences[0].state == "accepted"
            assert occurrences[0].run_id == second["run_id"]
            assert len(runs) == 1
            assert len(notices) == 1
            assert notices[0].occurrence_id == first["occurrence_id"]
    finally:
        restarted.repository.sessions.kw["bind"].dispose()



def test_deadline_occurrence_rolls_back_run_before_reclaim_after_notice_failure(
    automation_client,
    automation_container,
    monkeypatch,
):
    client, headers = automation_client
    auth = headers()
    goal, automation, scan_at = _create_deadline_automation(client, auth, automation_container)

    notifications = automation_container.automations.notifications
    original_enqueue = notifications.enqueue_pending
    enqueue_calls = 0

    def simulate_process_loss(*args, **kwargs):
        nonlocal enqueue_calls
        enqueue_calls += 1
        if enqueue_calls == 1:
            raise RuntimeError("simulated process loss during AgentRun transaction")
        return original_enqueue(*args, **kwargs)

    monkeypatch.setattr(notifications, "enqueue_pending", simulate_process_loss)
    with pytest.raises(RuntimeError, match="simulated process loss"):
        automation_container.automations.accept_occurrence(
            automation["id"], automation["revision"], scan_at
        )

    with automation_container.repository.sessions() as db:
        occurrence = db.scalars(
            select(AutomationOccurrence).where(
                AutomationOccurrence.automation_id == automation["id"]
            )
        ).one()
        assert occurrence.state == "accepting"
        assert occurrence.run_id is None
        occurrence_id = occurrence.id
        runs = db.scalars(
            select(AgentRun).where(AgentRun.goal_id == goal["id"])
        ).all()
        assert runs == []
        assert db.scalars(select(AgentOutbox)).all() == []
        assert db.scalars(select(NotificationOutbox)).all() == []
        assert db.scalars(
            select(Notification).where(
                Notification.automation_id == automation["id"],
                Notification.kind == "automation_started",
            )
        ).all() == []

    with automation_container.repository.sessions.begin() as db:
        db.get(AutomationOccurrence, occurrence_id).updated_at = (
            utcnow() - timedelta(seconds=31)
        )

    restarted = Container.create(automation_container.settings)
    try:
        _enable_briefings(restarted)
        retry_calls = 0
        retry_agent = restarted.automations.agent
        original_retry_create = retry_agent.create

        def count_idempotent_retry(*args, **kwargs):
            nonlocal retry_calls
            retry_calls += 1
            return original_retry_create(*args, **kwargs)

        monkeypatch.setattr(retry_agent, "create", count_idempotent_retry)
        claimed = restarted.automations.claim_buffered_occurrences()
        assert len(claimed) == 1
        retry_scan_at = datetime.fromisoformat(
            claimed[0]["due_at"].replace("Z", "+00:00")
        )
        recovered = restarted.automations.accept_occurrence(
            claimed[0]["automation_id"], claimed[0]["revision"], retry_scan_at
        )
        assert recovered["state"] == "accepted"
        assert recovered["occurrence_id"] == occurrence_id
        assert recovered["run_id"] is not None
        assert retry_calls == 1

        with restarted.repository.sessions() as db:
            occurrences = db.scalars(
                select(AutomationOccurrence).where(
                    AutomationOccurrence.automation_id == automation["id"]
                )
            ).all()
            runs = db.scalars(
                select(AgentRun).where(AgentRun.goal_id == goal["id"])
            ).all()
            notices = db.scalars(
                select(Notification).where(
                    Notification.automation_id == automation["id"],
                    Notification.kind == "automation_started",
                )
            ).all()
            assert len(occurrences) == 1
            assert occurrences[0].id == occurrence_id
            assert occurrences[0].state == "accepted"
            assert occurrences[0].run_id == recovered["run_id"]
            assert len(runs) == 1 and runs[0].id == recovered["run_id"]
            assert db.get(AgentOutbox, runs[0].id) is not None
            assert len(notices) == 1
            assert notices[0].occurrence_id == occurrence_id
            assert db.get(NotificationOutbox, notices[0].id) is not None
    finally:
        restarted.repository.sessions.kw["bind"].dispose()


def test_deadline_ack_loss_after_committed_run_replays_before_pause(
    automation_client, automation_container, monkeypatch,
):
    client, headers = automation_client
    auth = headers()
    goal, automation, scan_at = _create_deadline_automation(client, auth, automation_container)
    repo = automation_container.automations
    original_create = repo.agent.create
    committed = []

    def lose_create_ack(*args, **kwargs):
        run, created = original_create(*args, **kwargs)
        assert created
        committed.append(run["id"])
        raise RuntimeError("simulated lost committed deadline acknowledgement")

    with monkeypatch.context() as patch:
        patch.setattr(repo.agent, "create", lose_create_ack)
        with pytest.raises(RuntimeError, match="lost committed deadline acknowledgement"):
            repo.accept_occurrence(automation["id"], automation["revision"], scan_at)

    paused = client.post(
        f'/api/v1/automations/{automation["id"]}/pause',
        headers=auth, json={"expected_revision": automation["revision"]},
    )
    assert paused.status_code == 200, paused.text
    assert paused.json()["state"] == "paused"
    recovered = repo.accept_occurrence(automation["id"], automation["revision"], scan_at)
    assert recovered["state"] == "accepted" and recovered["replayed"] is True
    assert len(committed) == 1 and recovered["run_id"] == committed[0]
    with automation_container.repository.sessions.begin() as db:
        occurrence = db.scalars(select(AutomationOccurrence).where(
            AutomationOccurrence.automation_id == automation["id"],
        )).one()
        assert occurrence.id == recovered["occurrence_id"] and occurrence.run_id == committed[0]
        assert occurrence.automation_revision == automation["revision"]
        run = db.scalars(select(AgentRun).where(AgentRun.goal_id == goal["id"])).one()
        assert run.id == committed[0] and db.get(AgentOutbox, run.id) is not None
        notice = db.scalars(select(Notification).where(
            Notification.automation_id == automation["id"],
        )).one()
        assert notice.kind == "automation_started" and notice.occurrence_id == occurrence.id
        assert db.get(NotificationOutbox, notice.id) is not None
        run.state = "completed"

    repo.notify_run_completed(committed[0])
    repo.notify_run_completed(committed[0])
    with automation_container.repository.sessions() as db:
        notices = db.scalars(select(Notification).where(
            Notification.automation_id == automation["id"],
        )).all()
        assert sorted(notice.kind for notice in notices) == ["automation_completed", "automation_started"]
        assert all(db.get(NotificationOutbox, notice.id) is not None for notice in notices)
        assert db.scalars(select(ExternalAction)).all() == []


def test_deadline_occurrence_permanent_admission_error_stays_terminal(
    automation_client,
    automation_container,
    monkeypatch,
):
    client, headers = automation_client
    auth = headers()
    goal, automation, scan_at = _create_deadline_automation(client, auth, automation_container)
    attempts = 0

    def reject_permanently(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        raise CoworkerError("agent_unavailable", "Agent admission is unavailable.", 503)

    monkeypatch.setattr(automation_container.automations.agent, "create", reject_permanently)
    first = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], scan_at
    )
    second = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], scan_at
    )
    assert first["state"] == "blocked"
    assert first["reason"] == "agent_unavailable"
    assert second["state"] == "blocked"
    assert second["replayed"] is True
    assert attempts == 1

    with automation_container.repository.sessions() as db:
        occurrence = db.get(AutomationOccurrence, first["occurrence_id"])
        assert occurrence.state == "blocked"
        assert occurrence.reason == "agent_unavailable"
        assert db.scalars(
            select(AgentRun).where(AgentRun.goal_id == goal["id"])
        ).all() == []
        assert db.scalars(
            select(Notification).where(
                Notification.automation_id == automation["id"],
                Notification.kind == "automation_started",
            )
        ).all() == []


def test_deadline_occurrence_expired_catchup_is_skipped(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    auth = headers()
    goal, automation, now = _create_deadline_automation(
        client, auth, automation_container, catchup_window_seconds=60
    )
    scan_at = now - timedelta(seconds=120)
    occurrence_id = _insert_pending_deadline_occurrence(
        automation_container, automation, goal, scan_at
    )

    claimed = automation_container.automations.claim_buffered_occurrences()
    assert len(claimed) == 1
    retry_scan_at = datetime.fromisoformat(claimed[0]["due_at"].replace("Z", "+00:00"))
    result = automation_container.automations.accept_occurrence(
        claimed[0]["automation_id"], claimed[0]["revision"], retry_scan_at
    )
    assert result["occurrence_id"] == occurrence_id
    assert result["state"] == "skipped"
    assert result["reason"] == "catchup_window"

    with automation_container.repository.sessions() as db:
        occurrence = db.get(AutomationOccurrence, occurrence_id)
        assert occurrence.state == "skipped"
        assert occurrence.reason == "catchup_window"
        assert db.scalars(
            select(AgentRun).where(AgentRun.goal_id == goal["id"])
        ).all() == []
        assert db.scalars(
            select(Notification).where(
                Notification.automation_id == automation["id"],
                Notification.kind == "automation_started",
            )
        ).all() == []


def test_deadline_occurrence_target_outside_window_terminalizes_pending(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    auth = headers()
    goal, automation, now = _create_deadline_automation(client, auth, automation_container)
    scan_at = now - timedelta(seconds=40)
    occurrence_id = _insert_pending_deadline_occurrence(
        automation_container, automation, goal, scan_at
    )

    # Exercise a legacy/inconsistent persisted target that no longer qualifies
    # without a goal revision bump; normal API edits also change the revision.
    with automation_container.repository.sessions.begin() as db:
        db.get(PersonalGoal, goal["id"]).deadline_at = now + timedelta(days=30)

    claimed = automation_container.automations.claim_buffered_occurrences()
    assert len(claimed) == 1
    retry_scan_at = datetime.fromisoformat(claimed[0]["due_at"].replace("Z", "+00:00"))
    result = automation_container.automations.accept_occurrence(
        claimed[0]["automation_id"], claimed[0]["revision"], retry_scan_at
    )
    assert result["occurrence_id"] == occurrence_id
    assert result["state"] == "skipped"
    assert result["reason"] == "deadline_not_in_window"

    with automation_container.repository.sessions() as db:
        occurrence = db.get(AutomationOccurrence, occurrence_id)
        assert occurrence.state == "skipped"
        assert occurrence.reason == "deadline_not_in_window"
        assert db.scalars(
            select(AgentRun).where(AgentRun.goal_id == goal["id"])
        ).all() == []


def test_deadline_occurrence_goal_revision_change_terminalizes_pending(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    auth = headers()
    goal, automation, now = _create_deadline_automation(client, auth, automation_container)
    scan_at = now - timedelta(seconds=40)
    occurrence_id = _insert_pending_deadline_occurrence(
        automation_container, automation, goal, scan_at
    )

    updated = client.patch(
        f"/api/v1/goals/{goal['id']}",
        headers=auth,
        json={
            "expected_revision": goal["revision"],
            "objective": "The goal changed after the deadline occurrence was accepted.",
        },
    )
    assert updated.status_code == 200
    assert updated.json()["revision"] == goal["revision"] + 1

    claimed = automation_container.automations.claim_buffered_occurrences()
    assert len(claimed) == 1
    retry_scan_at = datetime.fromisoformat(claimed[0]["due_at"].replace("Z", "+00:00"))
    result = automation_container.automations.accept_occurrence(
        claimed[0]["automation_id"], claimed[0]["revision"], retry_scan_at
    )
    assert result["occurrence_id"] == occurrence_id
    assert result["state"] == "skipped"
    assert result["reason"] == "goal_changed"


def test_deadline_occurrence_goal_pause_terminalizes_pending(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    auth = headers()
    goal, automation, now = _create_deadline_automation(client, auth, automation_container)
    scan_at = now - timedelta(seconds=40)
    occurrence_id = _insert_pending_deadline_occurrence(
        automation_container, automation, goal, scan_at
    )

    paused = client.post(
        f"/api/v1/goals/{goal['id']}/pause",
        headers=auth,
        json={"expected_revision": goal["revision"]},
    )
    assert paused.status_code == 200

    claimed = automation_container.automations.claim_buffered_occurrences()
    assert len(claimed) == 1
    retry_scan_at = datetime.fromisoformat(claimed[0]["due_at"].replace("Z", "+00:00"))
    result = automation_container.automations.accept_occurrence(
        claimed[0]["automation_id"], claimed[0]["revision"], retry_scan_at
    )
    assert result["occurrence_id"] == occurrence_id
    assert result["state"] == "skipped"
    assert result["reason"] == "goal_not_active"


def test_deadline_occurrence_automation_pause_terminalizes_pending(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    auth = headers()
    goal, automation, now = _create_deadline_automation(client, auth, automation_container)
    scan_at = now - timedelta(seconds=40)
    occurrence_id = _insert_pending_deadline_occurrence(
        automation_container, automation, goal, scan_at
    )

    paused = client.post(
        f"/api/v1/automations/{automation['id']}/pause",
        headers=auth,
        json={"expected_revision": automation["revision"]},
    )
    assert paused.status_code == 200

    claimed = automation_container.automations.claim_buffered_occurrences()
    assert len(claimed) == 1
    retry_scan_at = datetime.fromisoformat(claimed[0]["due_at"].replace("Z", "+00:00"))
    result = automation_container.automations.accept_occurrence(
        claimed[0]["automation_id"], claimed[0]["revision"], retry_scan_at
    )
    assert result["occurrence_id"] == occurrence_id
    assert result["state"] == "skipped"
    assert result["reason"] == "stale_revision"


def test_deadline_coworker_runs_once_per_meaningful_urgency_band(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    auth = headers()
    _enable_briefings(automation_container)

    body = goal_payload()
    now = utcnow().replace(microsecond=0)
    body["deadline_at"] = (now + timedelta(days=6)).isoformat()
    body["milestones"] = [
        {
            "label": "Submit draft",
            "due_at": (now + timedelta(days=5)).isoformat(),
            "completed": False,
        }
    ]
    goal = client.post(
        "/api/v1/goals",
        headers=auth | {"Idempotency-Key": "deadline-coworker-goal"},
        json=body,
    ).json()

    automation_body = automation_payload(goal)
    automation_body["run_profile"] = "deadline"
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "deadline-coworker-automation"},
        json=automation_body,
    )
    assert response.status_code == 201
    automation = response.json()

    first = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], now
    )
    same_band = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], now + timedelta(hours=12)
    )
    assert first["state"] == "accepted"
    assert same_band["replayed"] is True
    assert same_band["run_id"] == first["run_id"]

    with automation_container.repository.sessions() as db:
        run = db.get(AgentRun, first["run_id"])
        assert run.runtime_version == 3
        assert run.tool_allowlist == ["daily_plan.create"]
        assert run.action_ids == []
        occurrences = db.scalars(select(AutomationOccurrence).where(
            AutomationOccurrence.automation_id == automation["id"],
        )).all()
        assert len(occurrences) == 1

    with automation_container.repository.sessions.begin() as db:
        db.get(AgentRun, first["run_id"]).state = "completed"
    automation_container.automations.notify_run_completed(first["run_id"])

    # The earliest incomplete milestone has now crossed into a more urgent band,
    # so one new bounded recovery plan is allowed.
    escalated = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], now + timedelta(days=3)
    )
    assert escalated["state"] == "accepted"
    assert escalated["run_id"] != first["run_id"]

    with automation_container.repository.sessions() as db:
        occurrences = db.scalars(select(AutomationOccurrence).where(
            AutomationOccurrence.automation_id == automation["id"],
        )).all()
        assert len(occurrences) == 2
        assert len([item for item in occurrences if item.state == "accepted"]) == 2


def test_deadline_coworker_suppresses_no_window_and_paused_goal(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    auth = headers()
    _enable_briefings(automation_container)

    body = goal_payload()
    now = utcnow().replace(microsecond=0)
    body["deadline_at"] = (now + timedelta(days=30)).isoformat()
    goal = client.post(
        "/api/v1/goals",
        headers=auth | {"Idempotency-Key": "deadline-far-goal"},
        json=body,
    ).json()
    automation_body = automation_payload(goal)
    automation_body["run_profile"] = "deadline"
    automation = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "deadline-far-automation"},
        json=automation_body,
    ).json()

    no_action = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], now
    )
    assert no_action["state"] == "no_action"
    assert no_action["reason"] == "deadline_not_in_window"

    paused = client.post(
        f"/api/v1/goals/{goal['id']}/pause",
        headers=auth,
        json={"expected_revision": goal["revision"]},
    )
    assert paused.status_code == 200
    suppressed = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], now + timedelta(days=24)
    )
    assert suppressed["state"] == "suppressed"
    assert suppressed["reason"] in {"goal_not_active", "goal_changed"}


def test_deadline_coworker_completion_notice_is_deduplicated(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    auth = headers()
    _enable_briefings(automation_container)

    body = goal_payload()
    now = utcnow().replace(microsecond=0)
    body["deadline_at"] = (now + timedelta(hours=20)).isoformat()
    goal = client.post(
        "/api/v1/goals",
        headers=auth | {"Idempotency-Key": "deadline-notice-goal"},
        json=body,
    ).json()
    automation_body = automation_payload(goal)
    automation_body["run_profile"] = "deadline"
    automation = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "deadline-notice-automation"},
        json=automation_body,
    ).json()

    result = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], now
    )
    assert result["state"] == "accepted"
    with automation_container.repository.sessions.begin() as db:
        db.get(AgentRun, result["run_id"]).state = "completed"

    automation_container.automations.notify_run_completed(result["run_id"])
    automation_container.automations.notify_run_completed(result["run_id"])
    with automation_container.repository.sessions() as db:
        completed = db.scalars(select(Notification).where(
            Notification.automation_id == automation["id"],
            Notification.kind == "automation_completed",
        )).all()
        assert len(completed) == 1
        assert completed[0].title == "Deadline recovery plan ready"


def test_goal_driven_proactive_schedule_freezes_reviewed_tool_scope(
    automation_client,
    automation_container,
):
    from services.coworker.agent_planner import intelligent_tool_names

    client, headers = automation_client
    auth = headers()
    settings = _enable_briefings(automation_container)
    goal = client.post(
        "/api/v1/goals",
        headers=auth | {"Idempotency-Key": "proactive-goal"},
        json=goal_payload(),
    ).json()
    body = automation_payload(goal)
    body["run_profile"] = "proactive"
    body["tool_allowlist"] = ["daily_plan.create", "email.draft"]
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "proactive-automation"},
        json=body,
    )
    assert response.status_code == 201
    automation = response.json()
    assert automation["tool_allowlist"] == ["daily_plan.create", "email.draft"]

    assert intelligent_tool_names(
        settings,
        goal="Choose one bounded useful next step.",
        runtime_version=3,
        tool_allowlist=automation["tool_allowlist"],
    ) == ["daily_plan.create", "email.draft"]

    due = utcnow().replace(microsecond=0)
    first = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], due
    )
    replay = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], due
    )
    assert first["state"] == "accepted"
    assert replay["replayed"] is True
    assert replay["run_id"] == first["run_id"]

    with automation_container.repository.sessions() as db:
        run = db.get(AgentRun, first["run_id"])
        assert run.runtime_version == 3
        assert run.tool_allowlist == ["daily_plan.create", "email.draft"]
        assert run.action_ids == []

    with automation_container.repository.sessions.begin() as db:
        db.get(AgentRun, first["run_id"]).state = "completed"
    automation_container.automations.notify_run_completed(first["run_id"])
    automation_container.automations.notify_run_completed(first["run_id"])
    with automation_container.repository.sessions() as db:
        completed = db.scalars(select(Notification).where(
            Notification.automation_id == automation["id"],
            Notification.kind == "automation_completed",
        )).all()
        assert len(completed) == 1
        assert completed[0].title == "Goal-driven coworker update ready"
        started = db.scalars(select(Notification).where(
            Notification.automation_id == automation["id"],
            Notification.kind == "automation_started",
        )).all()
        assert len(started) == 1
        assert started[0].occurrence_id == first["occurrence_id"]
        # The start notification occupies this occurrence unique-key slot;
        # the completion notification must remain independently idempotent.
        assert completed[0].occurrence_id is None
        assert completed[0].id != started[0].id


def test_goal_driven_proactive_scope_rejects_consequential_or_empty_tools(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    auth = headers()
    _enable_briefings(automation_container)
    goal = client.post(
        "/api/v1/goals",
        headers=auth | {"Idempotency-Key": "proactive-scope-goal"},
        json=goal_payload(),
    ).json()

    empty = automation_payload(goal)
    empty["run_profile"] = "proactive"
    empty["tool_allowlist"] = []
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "proactive-empty-tools"},
        json=empty,
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "proactive_tool_scope"

    consequential = automation_payload(goal)
    consequential["run_profile"] = "proactive"
    consequential["tool_allowlist"] = ["email.send"]
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "proactive-consequential-tool"},
        json=consequential,
    )
    assert response.status_code == 422


def test_goal_driven_proactivity_migration_persists_reviewed_tool_scope(
    automation_container,
):
    with automation_container.repository.sessions() as db:
        columns = {
            item["name"]
            for item in inspect(db.bind).get_columns("cw_automations")
        }
    assert "tool_allowlist" in columns


def test_temporal_schedule_contract_uses_timezone_overlap_and_expiry():
    from services.coworker.automation_scheduler import temporal_schedule
    value = {
        "id": "00000000-0000-0000-0000-000000000001",
        "revision": 3,
        "state": "active",
        "timezone": "America/New_York",
        "schedule": {"kind": "weekly", "hour": 8, "minute": 30, "weekdays": ["mon", "wed"]},
        "overlap_policy": "buffer_one",
        "catchup_window_seconds": 1800,
        "expires_at": "2026-10-30T00:00:00+00:00",
    }
    schedule = temporal_schedule(value, "test-queue")
    assert schedule.spec.time_zone_name == "America/New_York"
    assert schedule.spec.calendars[0].hour[0].start == 8
    assert schedule.spec.calendars[0].minute[0].start == 30
    assert schedule.policy.catchup_window == timedelta(seconds=1800)
    assert schedule.state.paused is False

def test_account_erasure_removes_goals_and_automation_state(automation_client, automation_container):
    client, headers = automation_client
    auth = headers()
    goal, automation = create_goal_and_automation(client, auth)
    with automation_container.repository.sessions() as db:
        owner_id = db.scalar(select(Account.id).where(Account.subject == "alice"))
    assert owner_id

    with pytest.raises(CoworkerError, match="reconcile automation schedule deletion"):
        automation_container.retention.erase_account(owner_id)

    cancelled = client.post(
        f'/api/v1/automations/{automation["id"]}/cancel',
        headers=auth,
        json={"expected_revision": 1},
    )
    assert cancelled.status_code == 200 and cancelled.json()["state"] == "cancelled"
    automation_container.automations.reconciliation_applied(
        automation["id"], cancelled.json()["revision"], False
    )

    result = automation_container.retention.erase_account(owner_id)
    assert result["database_erased"] is True
    with automation_container.repository.sessions() as db:
        assert db.get(Automation, automation["id"]) is None
        assert db.get(PersonalGoal, goal["id"]) is None




def test_personal_suggestion_delivery_is_separate_durable_deduped_and_inert(
    automation_client, automation_container,
):
    client, headers = automation_client
    auth = headers()
    body = goal_payload()
    body["next_review_at"] = (utcnow() - timedelta(minutes=5)).isoformat()
    goal = client.post(
        "/api/v1/goals",
        headers=auth | {"Idempotency-Key": "suggestion-delivery-goal"},
        json=body,
    ).json()
    preferences = client.get("/api/v1/personal-suggestion-preferences", headers=auth).json()
    assert preferences == {
        "available": True,
        "enabled": False,
        "delivery_available": True,
        "delivery_enabled": False,
        "event_delivery_available": False,
        "event_delivery_enabled": False,
        "event_timezone": "UTC",
        "model_relevance_available": False,
        "dismissed_count": 0,
    }
    client.put("/api/v1/personal-suggestion-preferences", headers=auth,
               json={"enabled": True, "delivery_enabled": False})
    suggestion = client.get("/api/v1/personal-suggestions", headers=auth).json()["suggestions"][0]
    with automation_container.repository.sessions() as db:
        owner = db.scalar(select(Account).where(Account.subject == "alice"))
        assert db.scalars(select(Notification).where(
            Notification.owner_id == owner.id,
            Notification.source_kind == "personal_suggestion",
        )).all() == []

    enabled = client.put("/api/v1/personal-suggestion-preferences", headers=auth,
                         json={"enabled": True, "delivery_enabled": True})
    assert enabled.status_code == 200 and enabled.json()["delivery_enabled"] is True
    automation_container.suggestions.reconcile_delivery(owner.id)
    with automation_container.repository.sessions.begin() as db:
        rows = db.scalars(select(Notification).where(
            Notification.owner_id == owner.id,
            Notification.source_kind == "personal_suggestion",
        )).all()
        assert len(rows) == 1
        row = rows[0]
        assert row.source_id == suggestion["id"] and row.kind == "personal_suggestion"
        row.visible_at = utcnow() - timedelta(seconds=1)

    claimed = automation_container.notifications.claim_notifications()
    assert len(claimed) == 1
    automation_container.notifications.deliver_notification(claimed[0])
    inbox = client.get("/api/v1/notifications", headers=auth).json()["notifications"]
    assert len(inbox) == 1 and inbox[0]["kind"] == "personal_suggestion"
    with automation_container.repository.sessions() as db:
        assert db.scalars(select(AgentRun).where(AgentRun.owner_id == owner.id)).all() == []
        assert db.scalars(select(Automation).where(Automation.owner_id == owner.id)).all() == []


def test_personal_suggestion_delivery_revalidates_dismissal_revision_and_opt_out(
    automation_client, automation_container,
):
    client, headers = automation_client
    auth = headers()
    body = goal_payload()
    body["next_review_at"] = (utcnow() - timedelta(minutes=5)).isoformat()
    goal = client.post(
        "/api/v1/goals",
        headers=auth | {"Idempotency-Key": "suggestion-revalidation-goal"},
        json=body,
    ).json()
    client.put("/api/v1/personal-suggestion-preferences", headers=auth,
               json={"enabled": True, "delivery_enabled": True})
    first = client.get("/api/v1/personal-suggestions", headers=auth).json()["suggestions"][0]
    dismissed = client.post(f'/api/v1/personal-suggestions/{first["id"]}/dismiss', headers=auth)
    assert dismissed.status_code == 200
    with automation_container.repository.sessions() as db:
        owner = db.scalar(select(Account).where(Account.subject == "alice"))
        old_row = db.scalar(select(Notification).where(
            Notification.owner_id == owner.id, Notification.source_id == first["id"]))
        assert old_row is not None and old_row.state == "suppressed"

    revised = client.patch(f'/api/v1/goals/{goal["id"]}', headers=auth, json={
        "expected_revision": 1,
        "next_review_at": (utcnow() - timedelta(minutes=1)).isoformat(),
    })
    assert revised.status_code == 200 and revised.json()["revision"] == 2
    second = client.get("/api/v1/personal-suggestions", headers=auth).json()["suggestions"][0]
    assert second["id"] != first["id"]
    with automation_container.repository.sessions.begin() as db:
        new_row = db.scalar(select(Notification).where(
            Notification.owner_id == owner.id, Notification.source_id == second["id"]))
        assert new_row is not None and new_row.state == "pending"
        new_row.visible_at = utcnow() - timedelta(seconds=1)

    claimed = automation_container.notifications.claim_notifications()
    assert len(claimed) == 1
    with automation_container.repository.sessions.begin() as db:
        account = db.get(Account, owner.id)
        current = dict(account.preferences or {})
        prefs = dict(current["personal_suggestions"])
        prefs["delivery_enabled"] = False
        current["personal_suggestions"] = prefs
        account.preferences = current
    automation_container.notifications.deliver_notification(claimed[0])
    with automation_container.repository.sessions() as db:
        row = db.get(Notification, claimed[0]); outbox = db.get(NotificationOutbox, claimed[0])
        assert row.state == "suppressed"
        assert outbox.delivered is True and outbox.lease_until is None
    assert client.get("/api/v1/notifications", headers=auth).json()["notifications"] == []


def reminder_payload(goal):
    body = automation_payload(goal)
    body["run_profile"] = "reminder"
    body["connector_read_grant_ids"] = []
    body["tool_allowlist"] = []
    return body


def create_goal_and_reminder(client, auth, key_suffix="one"):
    goal = client.post(
        "/api/v1/goals",
        headers=auth | {"Idempotency-Key": f"reminder-goal-{key_suffix}"},
        json=goal_payload(),
    ).json()
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": f"reminder-create-{key_suffix}"},
        json=reminder_payload(goal),
    )
    assert response.status_code == 201
    assert response.json()["run_profile"] == "reminder"
    return goal, response.json()


def test_simple_reminder_dedupes_across_restart_without_agent_run(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    auth = headers()
    goal, reminder = create_goal_and_reminder(client, auth)
    due_at = utcnow().replace(microsecond=0)
    first = automation_container.automations.accept_occurrence(
        reminder["id"], reminder["revision"], due_at
    )
    assert first["state"] == "notified"
    assert first["run_id"] is None
    assert first["notification_id"]
    restarted = Container.create(automation_container.settings)
    try:
        replay = restarted.automations.accept_occurrence(
            reminder["id"], reminder["revision"], due_at
        )
    finally:
        restarted.repository.sessions.kw["bind"].dispose()
    assert replay["replayed"] is True
    assert replay["state"] == "notified"
    assert replay["run_id"] is None
    assert replay["notification_id"] == first["notification_id"]
    with automation_container.repository.sessions() as db:
        owner = db.scalar(select(Account).where(Account.subject == "alice"))
        assert owner is not None
        assert db.scalars(select(AgentRun).where(AgentRun.owner_id == owner.id)).all() == []
        occurrences = db.scalars(select(AutomationOccurrence).where(
            AutomationOccurrence.automation_id == reminder["id"]
        )).all()
        assert len(occurrences) == 1
        notices = db.scalars(select(Notification).where(
            Notification.automation_id == reminder["id"]
        )).all()
        assert len(notices) == 1
        assert notices[0].id == first["notification_id"]
        assert notices[0].kind == "automation_reminder"
        assert notices[0].message == goal["objective"]
    claimed = automation_container.notifications.claim_notifications()
    assert claimed == [first["notification_id"]]
    automation_container.notifications.deliver_notification(first["notification_id"])
    with automation_container.repository.sessions() as db:
        notice = db.get(Notification, first["notification_id"])
        assert notice is not None and notice.state == "delivered"


@pytest.mark.parametrize("expiry_offset", [-1, 0])
def test_simple_reminder_rejects_catchup_at_or_after_expiry(
    automation_client, automation_container, monkeypatch, expiry_offset,
):
    """A historical due time cannot authorize a new outbox record after expiry."""
    client, headers = automation_client
    _goal, reminder = create_goal_and_reminder(client, headers(), "expired-catchup")
    admission_time = utcnow().replace(microsecond=0)
    expires_at = admission_time + timedelta(seconds=expiry_offset)
    due_at = expires_at - timedelta(seconds=10)
    with automation_container.repository.sessions.begin() as db:
        db.get(Automation, reminder["id"]).expires_at = expires_at

    monkeypatch.setattr(
        "services.coworker.automation_repository.utcnow", lambda: admission_time,
    )
    result = automation_container.automations.accept_occurrence(
        reminder["id"], reminder["revision"], due_at,
    )
    assert result["state"] == "skipped"
    assert result["reason"] == "expired"
    assert result["run_id"] is None
    assert result["notification_id"] is None

    replay = automation_container.automations.accept_occurrence(
        reminder["id"], reminder["revision"], due_at,
    )
    assert replay["replayed"] is True
    assert replay["occurrence_id"] == result["occurrence_id"]
    assert replay["state"] == "skipped"
    assert replay["reason"] == "expired"
    with automation_container.repository.sessions() as db:
        assert db.scalars(select(Notification).where(
            Notification.automation_id == reminder["id"]
        )).all() == []
        assert db.scalars(select(AgentRun)).all() == []
        occurrences = db.scalars(select(AutomationOccurrence).where(
            AutomationOccurrence.automation_id == reminder["id"]
        )).all()
        assert len(occurrences) == 1
        assert occurrences[0].state == "skipped"


def test_simple_reminder_pause_resume_cancel_and_stale_revision_fail_closed(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    auth = headers()
    _goal, reminder = create_goal_and_reminder(client, auth, "controls")
    due = utcnow().replace(microsecond=0)
    paused = client.post(
        f'/api/v1/automations/{reminder["id"]}/pause',
        headers=auth,
        json={"expected_revision": reminder["revision"]},
    ).json()
    skipped = automation_container.automations.accept_occurrence(
        reminder["id"], paused["revision"], due
    )
    assert skipped["state"] == "skipped" and skipped["reason"] == "not_active"
    resumed = client.post(
        f'/api/v1/automations/{reminder["id"]}/resume',
        headers=auth,
        json={"expected_revision": paused["revision"]},
    ).json()
    stale = automation_container.automations.accept_occurrence(
        reminder["id"], reminder["revision"], due
    )
    assert stale["state"] == "skipped" and stale["reason"] == "stale_revision"
    accepted = automation_container.automations.accept_occurrence(
        reminder["id"], resumed["revision"], due
    )
    assert accepted["state"] == "notified" and accepted["run_id"] is None
    cancelled = client.post(
        f'/api/v1/automations/{reminder["id"]}/cancel',
        headers=auth,
        json={"expected_revision": resumed["revision"]},
    ).json()
    blocked = automation_container.automations.accept_occurrence(
        reminder["id"], cancelled["revision"], due
    )
    assert blocked["state"] == "skipped" and blocked["reason"] == "not_active"
    assert accepted["notification_id"] not in automation_container.notifications.claim_notifications()
    with automation_container.repository.sessions() as db:
        notice = db.get(Notification, accepted["notification_id"])
        assert notice is not None and notice.state == "suppressed"


def test_simple_reminder_goal_revision_and_revocation_fail_closed(
    automation_client,
    automation_container,
):
    client, headers = automation_client
    auth = headers()
    goal, reminder = create_goal_and_reminder(client, auth, "goal-revise")
    due = utcnow().replace(microsecond=0)
    response = client.patch(
        f'/api/v1/goals/{goal["id"]}',
        headers=auth,
        json={"expected_revision": goal["revision"], "objective": "Updated reminder objective."},
    )
    assert response.status_code == 200
    revised = automation_container.automations.accept_occurrence(
        reminder["id"], reminder["revision"], due
    )
    assert revised["state"] == "skipped" and revised["reason"] == "goal_revision_changed"
    goal2, reminder2 = create_goal_and_reminder(client, auth, "goal-pause")
    accepted = automation_container.automations.accept_occurrence(
        reminder2["id"], reminder2["revision"], due
    )
    assert accepted["state"] == "notified"
    paused = client.post(
        f'/api/v1/goals/{goal2["id"]}/pause',
        headers=auth,
        json={"expected_revision": goal2["revision"]},
    )
    assert paused.status_code == 200
    assert accepted["notification_id"] not in automation_container.notifications.claim_notifications()
    with automation_container.repository.sessions() as db:
        notice = db.get(Notification, accepted["notification_id"])
        assert notice is not None and notice.state == "suppressed"


def test_simple_reminder_rejects_connector_and_tool_authority(automation_client):
    client, headers = automation_client
    auth = headers()
    goal = client.post(
        "/api/v1/goals",
        headers=auth | {"Idempotency-Key": "reminder-scope-goal"},
        json=goal_payload(),
    ).json()
    connector_scope = reminder_payload(goal)
    connector_scope["connector_read_grant_ids"] = ["11111111-1111-1111-1111-111111111111"]
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "reminder-connector-scope"},
        json=connector_scope,
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "reminder_authority_scope"
    tool_scope = reminder_payload(goal)
    tool_scope["tool_allowlist"] = ["daily_plan.create"]
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "reminder-tool-scope"},
        json=tool_scope,
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "reminder_authority_scope"


def test_one_time_reminder_has_one_utc_calendar_instant_and_no_agent(
    automation_client, automation_container, monkeypatch,
):
    from services.coworker import automation_repository
    from services.coworker.automation_scheduler import temporal_schedule

    client, headers = automation_client
    auth = headers()
    goal = client.post(
        "/api/v1/goals",
        headers=auth | {"Idempotency-Key": "once-goal"},
        json=goal_payload(),
    ).json()
    due = utcnow().replace(microsecond=0) + timedelta(minutes=5)
    body = reminder_payload(goal)
    body["schedule"] = {"kind": "once", "run_at": due.astimezone(ZoneInfo("Asia/Dhaka")).isoformat()}
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "once-reminder"},
        json=body,
    )
    assert response.status_code == 201, response.text
    saved = response.json()
    assert datetime.fromisoformat(saved["schedule"]["run_at"].replace("Z", "+00:00")) == due
    schedule = temporal_schedule(saved, "test-queue")
    calendar = schedule.spec.calendars[0]
    assert schedule.spec.time_zone_name == "UTC"
    for field, expected in {
        "year": due.year, "month": due.month, "day_of_month": due.day,
        "hour": due.hour, "minute": due.minute, "second": due.second,
    }.items():
        ranges = getattr(calendar, field)
        assert len(ranges) == 1
        assert ranges[0].start == expected
    assert schedule.state.limited_actions is True
    assert schedule.state.remaining_actions == 1

    repo = automation_container.automations
    premature = repo.accept_occurrence(saved["id"], saved["revision"], due)
    assert premature["state"] == "suppressed"
    assert premature["reason"] == "not_due"
    monkeypatch.setattr(automation_repository, "utcnow", lambda: due + timedelta(seconds=1))
    off_schedule = repo.accept_occurrence(saved["id"], saved["revision"], due + timedelta(seconds=1))
    assert off_schedule["state"] == "suppressed"
    assert off_schedule["reason"] == "not_scheduled"
    first = repo.accept_occurrence(saved["id"], saved["revision"], due)
    assert first["state"] == "notified"
    assert first["run_id"] is None
    replay = repo.accept_occurrence(saved["id"], saved["revision"], due)
    assert replay["replayed"] is True
    assert replay["notification_id"] == first["notification_id"]
    with automation_container.repository.sessions() as db:
        assert len(db.scalars(select(AutomationOccurrence).where(
            AutomationOccurrence.automation_id == saved["id"]
        )).all()) == 1
        assert len(db.scalars(select(Notification).where(
            Notification.automation_id == saved["id"]
        )).all()) == 1
        assert db.scalars(select(AgentRun)).all() == []
    with pytest.raises(CoworkerError) as edit_error:
        from services.coworker.automation_schemas import AutomationPatch
        with automation_container.repository.sessions() as db:
            owner = db.scalar(select(Account).where(Account.subject == "alice")).id
        repo.update(owner, saved["id"], AutomationPatch(
            expected_revision=saved["revision"], quiet_hours=None,
        ))
    assert edit_error.value.code == "one_time_schedule_elapsed"


@pytest.mark.parametrize("case", ["past", "naive", "fractional", "overflow", "wrong_profile", "expiry_at_due", "tool_scope"])
def test_one_time_reminder_rejects_unsafe_schedule_inputs(automation_client, case):
    client, headers = automation_client
    auth = headers()
    goal = client.post(
        "/api/v1/goals",
        headers=auth | {"Idempotency-Key": "once-invalid-goal"},
        json=goal_payload(),
    ).json()
    due = utcnow().replace(microsecond=0) + timedelta(minutes=5)
    body = reminder_payload(goal)
    run_at = due
    if case == "past":
        run_at = due - timedelta(minutes=10)
    elif case == "naive":
        run_at = due.replace(tzinfo=None)
    elif case == "fractional":
        run_at = due.replace(microsecond=123)
    elif case == "wrong_profile":
        body["run_profile"] = "goal"
    elif case == "expiry_at_due":
        body["expires_at"] = due.isoformat()
    elif case == "tool_scope":
        body["tool_allowlist"] = ["report.create"]
    body["schedule"] = {"kind": "once", "run_at": "9999-12-31T23:59:59-12:00" if case == "overflow" else run_at.isoformat()}
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "once-invalid"},
        json=body,
    )
    assert response.status_code == (422 if case in {"naive", "fractional", "overflow"} else 409), response.text


def test_one_time_early_worker_admission_is_retryable():
    import asyncio
    from types import SimpleNamespace
    from temporalio.exceptions import ApplicationError
    from services.coworker.worker import AutomationActivities

    activity = AutomationActivities(SimpleNamespace(accept_occurrence=lambda *_: {
        "state": "suppressed", "reason": "not_due", "run_id": None,
    }))
    with pytest.raises(ApplicationError) as error:
        asyncio.run(activity.accept({"automation_id": str(uuid4()), "revision": 1, "due_at": utcnow().isoformat()}))
    assert error.value.type == "automation_not_due"
    assert error.value.non_retryable is False


@pytest.mark.parametrize("revocation", ["unlink", "remove_from_goal", "delete_document"])
def test_admitted_briefing_rechecks_project_source_before_model_use(
    automation_container, briefing_context_scope, revocation,
):
    """An occurrence is not permanent authority to read a removed project source."""
    scope = briefing_context_scope
    client, auth, goal = scope["client"], scope["auth"], scope["goal"]
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "briefing-revoked-after-admission"},
        json=briefing_automation_payload(goal),
    )
    assert response.status_code == 201, response.text
    automation = response.json()
    due = utcnow().replace(microsecond=0)
    first = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], due,
    )
    assert first["state"] == "accepted", first
    run_id, owner = first["run_id"], scope["owner"]
    context, _ = automation_container.context.planner_context(owner, run_id)
    assert scope["approved_text"] in json.dumps(context)
    if revocation == "remove_from_goal":
        changed = client.patch(f'/api/v1/goals/{goal["id"]}', headers=auth, json={
            "expected_revision": goal["revision"], "authorized_resources": [],
        })
        assert changed.status_code == 200, changed.text
    else:
        with automation_container.repository.sessions.begin() as db:
            if revocation == "unlink":
                db.execute(delete(ProjectResource).where(
                    ProjectResource.project_id == goal["project_id"],
                    ProjectResource.owner_id == owner,
                    ProjectResource.resource_type == "document",
                    ProjectResource.resource_id == scope["document_id"],
                ))
            else:
                db.get(Document, scope["document_id"]).deleted = True
    with pytest.raises(CoworkerError) as denied_context:
        automation_container.context.planner_context(owner, run_id)
    assert denied_context.value.code == "briefing_source_revoked"
    with pytest.raises(CoworkerError) as denied_reservation:
        automation_container.agent.reserve_planner(run_id, 64)
    assert denied_reservation.value.code == "briefing_source_revoked"
    with automation_container.repository.sessions() as db:
        run = db.get(AgentRun, run_id)
        assert run.planner_calls == 0 and run.action_ids == []
        assert run.input_versions == [scope["version_id"]]
    replay = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], due,
    )
    assert replay["replayed"] and replay["run_id"] == run_id


def test_admitted_briefing_keeps_original_language_after_nonscope_goal_revision(
    automation_container, briefing_context_scope,
):
    scope = briefing_context_scope
    client, auth, goal = scope["client"], scope["auth"], scope["goal"]
    body = briefing_automation_payload(goal)
    body["output_language"] = "es"
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "briefing-original-language"},
        json=body,
    )
    assert response.status_code == 201, response.text
    automation = response.json()
    occurrence = automation_container.automations.accept_occurrence(
        automation["id"], automation["revision"], utcnow().replace(microsecond=0),
    )
    assert occurrence["state"] == "accepted"
    changed = client.patch(f'/api/v1/goals/{goal["id"]}', headers=auth, json={
        "expected_revision": goal["revision"], "objective": "Prepare future briefings in Arabic.",
    })
    assert changed.status_code == 200, changed.text
    context, _ = automation_container.context.planner_context(scope["owner"], occurrence["run_id"])
    assert scope["approved_text"] in json.dumps(context)
    run = automation_container.agent.worker_run(occurrence["run_id"])
    assert run["output_language"] == "es"
    assert run["persistent_goal_revision"] == goal["revision"]


WEEKLY_BRIEFING_URL = "/api/v1/automations/weekly-briefing"
WEEKLY_MESSAGE_KEY = "approved-message-123"


def _weekly_counts(container):
    with container.repository.sessions() as db:
        return tuple(db.scalar(select(func.count()).select_from(model)) for model in (
            PersonalGoal, PersonalGoalRevision, Automation, AutomationRevision,
            AutomationScheduleOutbox, ExternalAction, AuditEvent,
        ))


@pytest.fixture
def weekly_review(automation_client, automation_container):
    client, headers = automation_client
    auth = headers()
    _enable_briefings(automation_container)
    _, project, document, _ = create_project_document_goal(client, auth, automation_container)
    due = (utcnow() + timedelta(days=1)).replace(hour=3, minute=0, second=0, microsecond=0)
    body = {
        "objective": "প্রতি সপ্তাহে ঢাকা সময় সকাল ৯টায় ব্যক্তিগত সারাংশ দাও।",
        "project_id": project, "document_ids": [document],
        "first_due_at": due.isoformat(), "output_language": "es-MX",
    }
    return client, auth | {"Idempotency-Key": WEEKLY_MESSAGE_KEY}, body, due


def test_atomic_weekly_rejected_schedule_rolls_back_goal_and_allows_correction(weekly_review, automation_container):
    client, auth, body, due = weekly_review
    before = _weekly_counts(automation_container)
    repo = automation_container.automations
    settings = repo.settings
    repo.settings = replace(settings, max_automations=0)
    failed = client.post(WEEKLY_BRIEFING_URL, headers=auth, json=body)
    assert failed.status_code == 429 and failed.json()["error"]["code"] == "automation_limit"
    assert _weekly_counts(automation_container) == before
    repo.settings = settings
    body["objective"] += " আগে আমাকে দেখাও।"
    result = client.post(WEEKLY_BRIEFING_URL, headers=auth, json=body)
    assert result.status_code == 201, result.text
    assert result.headers["Idempotent-Replayed"] == "false"
    data = result.json()
    assert data["schedule"] == {"kind": "weekly", "weekdays": [due.strftime("%a").lower()], "hour": 9, "minute": 0}
    assert data["timezone"] == "Asia/Dhaka" and data["output_language"] == "es-MX"
    assert data["goal_revision"] == 1 and data["run_profile"] == "briefing"
    assert data["quiet_hours"] == {"start": "22:00", "end": "07:00"}
    assert data["catchup_window_seconds"] == 3600 and data["tool_allowlist"] == []
    goal = client.get("/api/v1/goals/" + data["goal_id"], headers=auth).json()
    assert goal["budget"]["max_runs"] == 4
    assert goal["objective"] == body["objective"] and goal["project_id"] == body["project_id"]
    assert goal["authorized_resources"] == [{"kind": "document", "reference": body["document_ids"][0]}]
    assert tuple(a-b for a, b in zip(_weekly_counts(automation_container), before)) == (1, 1, 1, 1, 1, 0, 2)


def test_atomic_weekly_replay_recovers_same_schedule_without_reviving_paused_work(weekly_review, automation_container):
    client, auth, body, due = weekly_review
    first = client.post(WEEKLY_BRIEFING_URL, headers=auth, json=body)
    assert first.status_code == 201, first.text
    saved = first.json()
    paused = client.post(first.headers["Location"] + "/pause", headers=auth, json={"expected_revision": 1})
    assert paused.status_code == 200
    before = _weekly_counts(automation_container)
    replay = client.post(WEEKLY_BRIEFING_URL, headers=auth, json={**body, "first_due_at": due.astimezone(timezone(timedelta(hours=6))).isoformat()})
    assert replay.status_code == 201 and replay.headers["Idempotent-Replayed"] == "true"
    assert replay.json()["id"] == saved["id"] and replay.json()["state"] == "paused"
    for change in ({"output_language": "ar"}, {"objective": "Another briefing"},
                   {"first_due_at": (due + timedelta(days=7)).isoformat()}):
        conflict = client.post(WEEKLY_BRIEFING_URL, headers=auth, json={**body, **change})
        assert conflict.status_code == 409
    assert _weekly_counts(automation_container) == before


def test_atomic_weekly_invalid_or_unowned_review_never_persists(weekly_review, automation_container, automation_client):
    client, auth, body, due = weekly_review
    other = automation_client[1]("bob") | {"Idempotency-Key": WEEKLY_MESSAGE_KEY}
    client.get("/api/v1/goals", headers=other)
    before = _weekly_counts(automation_container)
    assert client.post(WEEKLY_BRIEFING_URL, headers=other, json=body).status_code == 404
    for change in ({"document_ids": []}, {"document_ids": body["document_ids"] * 2},
                   {"tool_allowlist": ["email.draft"]}, {"output_language": "not a language"},
                   {"first_due_at": due.replace(tzinfo=None).isoformat()}, {"first_due_at": due.replace(second=1).isoformat()}):
        assert client.post(WEEKLY_BRIEFING_URL, headers=auth, json={**body, **change}).status_code == 422
    for delta in (-2, 8):
        invalid = client.post(WEEKLY_BRIEFING_URL, headers=auth, json={**body, "first_due_at": (due + timedelta(days=delta)).isoformat()})
        assert invalid.status_code == 409
    assert client.post(WEEKLY_BRIEFING_URL, headers=auth, json={**body, "calendar_grant_id": str(uuid4())}).status_code == 409
    assert _weekly_counts(automation_container) == before


def test_atomic_weekly_only_accepts_a_synchronized_calendar(weekly_review, automation_container):
    from test_connector_reads import connect_read, create_grant, enable_reads

    client, auth, body, _ = weekly_review
    enable_reads(automation_container)
    with automation_container.repository.sessions() as db:
        owner = db.scalar(select(Account.id).where(Account.subject == "alice"))
    for capability in ("email_read", "calendar_read"):
        connection = connect_read(automation_container, owner, capability)
        grant = create_grant(automation_container, owner, connection)
        request = {**body, "calendar_grant_id": grant["id"]}
        before = _weekly_counts(automation_container)
        denied = client.post(WEEKLY_BRIEFING_URL, headers=auth, json=request)
        assert denied.status_code == 409
        assert _weekly_counts(automation_container) == before
        reads = automation_container.connector_reads
        asyncio.run(reads.sync(owner, grant["id"], force_full=True))
        asyncio.run(reads.subscribe(owner, grant["id"]))
        before = _weekly_counts(automation_container)
        response = client.post(WEEKLY_BRIEFING_URL, headers=auth, json=request)
        if capability == "email_read":
            assert response.status_code == 409 and _weekly_counts(automation_container) == before
        else:
            assert response.status_code == 201, response.text
            assert response.json()["connector_read_grant_ids"] == [grant["id"]]


def test_atomic_weekly_legacy_corrected_goal_requires_exact_review_and_keeps_its_revision(weekly_review, automation_container):
    client, auth, body, _ = weekly_review
    original = {
        "objective": body["objective"], "project_id": body["project_id"], "timezone": "Asia/Dhaka",
        "constraints": ["Private briefing only. Never send."], "budget": {"max_runs": 4},
    }
    previous = client.post("/api/v1/goals", headers=auth | {"Idempotency-Key": "weekly-goal-" + WEEKLY_MESSAGE_KEY}, json=original)
    assert previous.status_code == 201
    path = previous.headers["Location"]
    corrected = client.patch(path, headers=auth, json={
        "expected_revision": 1,
        "authorized_resources": [{"kind": "document", "reference": body["document_ids"][0]}],
    })
    assert corrected.status_code == 200 and corrected.json()["revision"] == 2
    before = _weekly_counts(automation_container)
    assert client.post(WEEKLY_BRIEFING_URL, headers=auth, json={**body, "objective": "Changed"}).status_code == 409
    assert _weekly_counts(automation_container) == before
    created = client.post(WEEKLY_BRIEFING_URL, headers=auth, json=body)
    assert created.status_code == 201
    assert created.json()["goal_id"] == previous.json()["id"] and created.json()["goal_revision"] == 2
    assert client.patch(path, headers=auth, json={"expected_revision": 2, "objective": "Later change"}).status_code == 200
    replay = client.post(WEEKLY_BRIEFING_URL, headers=auth, json=body)
    assert replay.status_code == 201 and replay.json()["goal_revision"] == 2
    assert replay.json()["id"] == created.json()["id"]


def test_atomic_weekly_calendar_needs_completed_sync_and_unexpired_subscription(weekly_review, automation_container):
    from services.coworker.models import ConnectorSubscription
    from test_connector_reads import connect_read, create_grant, enable_reads

    client, auth, body, _ = weekly_review
    enable_reads(automation_container)
    with automation_container.repository.sessions() as db:
        owner = db.scalar(select(Account.id).where(Account.subject == "alice"))
    grant = create_grant(automation_container, owner, connect_read(automation_container, owner, "calendar_read"))
    request = {**body, "calendar_grant_id": grant["id"]}
    reads = automation_container.connector_reads
    subscription = asyncio.run(reads.subscribe(owner, grant["id"]))
    before = _weekly_counts(automation_container)
    assert client.post(WEEKLY_BRIEFING_URL, headers=auth, json=request).status_code == 409
    assert _weekly_counts(automation_container) == before
    asyncio.run(reads.sync(owner, grant["id"], force_full=True))
    with automation_container.repository.sessions.begin() as db:
        db.get(ConnectorSubscription, subscription["id"]).expires_at = utcnow() - timedelta(seconds=1)
    before = _weekly_counts(automation_container)
    assert client.post(WEEKLY_BRIEFING_URL, headers=auth, json=request).status_code == 409
    assert _weekly_counts(automation_container) == before


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("lose_admission_response", [False, True])
def test_briefing_recovers_completion_before_occurrence_link(
    automation_client, automation_container, monkeypatch, lose_admission_response, legacy,
):
    """Completion is retained for atomic admissions and genuine legacy unlinked runs."""
    client, headers = automation_client
    auth = headers()
    _enable_briefings(automation_container)
    goal, _, _, _ = create_project_document_goal(
        client, auth, automation_container, key="early-completion-goal",
    )
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "early-completion-automation"},
        json=briefing_automation_payload(goal),
    )
    assert response.status_code == 201, response.text
    automation = response.json()
    due = utcnow().replace(microsecond=0)
    repo = automation_container.automations
    create = repo.agent.create
    with monkeypatch.context() as patch:
        def complete_before_link(*args, **kwargs):
            if legacy:
                # Reconstruct an old exact-fingerprint run created before
                # atomic linkage; do not disable the normal guard globally.
                old_kwargs = dict(kwargs)
                old_kwargs.pop("automation_occurrence_id")
                old_kwargs.pop("finalize_automation")
                historical, created = create(*args, **old_kwargs)
                assert created
                run, created = create(*args, **kwargs)
                assert not created and run["id"] == historical["id"]
            else:
                run, created = create(*args, **kwargs)
                assert created
            with automation_container.repository.sessions.begin() as db:
                assert db.scalar(select(AutomationOccurrence.run_id).where(
                    AutomationOccurrence.automation_id == automation["id"],
                )) == (None if legacy else run["id"])
                assert db.get(AgentOutbox, run["id"]) is not None
                db.get(AgentRun, run["id"]).state = "completed"
            repo.notify_run_completed(run["id"])
            if lose_admission_response:
                raise RuntimeError("simulated lost admission response")
            return run, created

        patch.setattr(repo.agent, "create", complete_before_link)
        if lose_admission_response:
            with pytest.raises(RuntimeError, match="lost admission response"):
                repo.accept_occurrence(automation["id"], 1, due)
        else:
            repo.accept_occurrence(automation["id"], 1, due)

    restarted = Container.create(automation_container.settings)
    try:
        recovered = restarted.automations.accept_occurrence(automation["id"], 1, due)
        assert recovered["state"] == "accepted"
        with restarted.repository.sessions() as db:
            occurrences = db.scalars(select(AutomationOccurrence).where(
                AutomationOccurrence.automation_id == automation["id"],
            )).all()
            assert len(occurrences) == 1
            runs = db.scalars(select(AgentRun).where(AgentRun.goal_id == goal["id"])).all()
            assert len(runs) == 1 and runs[0].id == recovered["run_id"]
            notices = db.scalars(select(Notification).where(
                Notification.occurrence_id == recovered["occurrence_id"],
            )).all()
            assert len(notices) == 1
            assert notices[0].kind == "automation_completed"
            notice_id = notices[0].id
            assert db.get(NotificationOutbox, notice_id) is not None
            assert db.scalar(select(func.count()).select_from(ExternalAction)) == 0
        restarted.automations.notify_run_completed(recovered["run_id"])
        with restarted.repository.sessions() as db:
            assert db.scalar(select(func.count()).select_from(Notification).where(
                Notification.automation_id == automation["id"],
            )) == 1
    finally:
        restarted.repository.sessions.kw["bind"].dispose()


@pytest.mark.parametrize("change", ["pause", "language", "profile"])
def test_weekly_ack_loss_after_committed_run_replays_admitted_revision(
    weekly_review, automation_container, monkeypatch, change,
):
    """A later reviewed revision must not orphan work admitted before it."""
    client, auth, body, due = weekly_review
    response = client.post(WEEKLY_BRIEFING_URL, headers=auth, json=body)
    assert response.status_code == 201, response.text
    automation = response.json()
    repo = automation_container.automations
    original_create = repo.agent.create
    committed = []

    def lose_create_ack(*args, **kwargs):
        run, created = original_create(*args, **kwargs)
        assert created
        committed.append(run["id"])
        raise RuntimeError("simulated lost committed run acknowledgement")

    with monkeypatch.context() as patch:
        patch.setattr(repo.agent, "create", lose_create_ack)
        with pytest.raises(RuntimeError, match="lost committed run acknowledgement"):
            repo.accept_occurrence(automation["id"], automation["revision"], due)

    url = response.headers["Location"]
    revision = {"expected_revision": automation["revision"]}
    if change == "pause":
        edited = client.post(url + "/pause", headers=auth, json=revision)
    else:
        field = {"output_language": "ar"} if change == "language" else {"run_profile": "reminder"}
        edited = client.patch(url, headers=auth, json=revision | field)
    assert edited.status_code == 200, edited.text
    assert edited.json()["revision"] == automation["revision"] + 1
    assert len(committed) == 1

    restarted = Container.create(automation_container.settings)
    try:
        recovered = restarted.automations.accept_occurrence(
            automation["id"], automation["revision"], due,
        )
        assert recovered["state"] == "accepted"
        assert recovered["replayed"] is True
        assert recovered["run_id"] == committed[0]
        with restarted.repository.sessions.begin() as db:
            occurrence = db.scalars(select(AutomationOccurrence).where(
                AutomationOccurrence.automation_id == automation["id"],
            )).one()
            assert occurrence.id == recovered["occurrence_id"]
            assert occurrence.run_id == committed[0]
            assert occurrence.automation_revision == automation["revision"]
            run = db.scalars(select(AgentRun).where(
                AgentRun.goal_id == automation["goal_id"],
            )).one()
            assert run.id == committed[0] and run.output_language == body["output_language"]
            assert db.get(AgentOutbox, run.id) is not None
            assert db.scalars(select(Notification).where(
                Notification.automation_id == automation["id"],
            )).all() == []
            run.state = "completed"

        restarted.automations.notify_run_completed(committed[0])
        restarted.automations.notify_run_completed(committed[0])
        with restarted.repository.sessions() as db:
            notice = db.scalars(select(Notification).where(
                Notification.automation_id == automation["id"],
            )).one()
            assert notice.kind == "automation_completed"
            assert notice.occurrence_id == recovered["occurrence_id"]
            assert db.get(NotificationOutbox, notice.id) is not None
            assert db.scalar(select(func.count()).select_from(ExternalAction)) == 0
    finally:
        restarted.repository.sessions.kw["bind"].dispose()


@pytest.mark.parametrize("change", ["expired", "deferred"])
def test_notification_time_boundary_rechecked_at_delivery(
    automation_client, automation_container, change,
):
    client, headers = automation_client
    auth = headers()
    _, automation = create_goal_and_automation(client, auth)
    result = automation_container.automations.accept_occurrence(
        automation["id"], 1, utcnow().replace(microsecond=0),
    )
    assert result["state"] == "accepted"
    claimed = automation_container.notifications.claim_notifications()
    assert len(claimed) == 1
    notice_id = claimed[0]
    with automation_container.repository.sessions.begin() as db:
        row = db.get(Notification, notice_id)
        if change == "expired":
            row.expires_at = utcnow() - timedelta(seconds=1)
        else:
            row.visible_at = utcnow() + timedelta(hours=1)
    automation_container.notifications.deliver_notification(notice_id)
    with automation_container.repository.sessions() as db:
        row = db.get(Notification, notice_id)
        outbox = db.get(NotificationOutbox, notice_id)
        assert row.state == ("suppressed" if change == "expired" else "pending")
        assert outbox.delivered is (change == "expired")
        assert outbox.lease_until is None
        assert db.scalar(select(func.count()).select_from(BrowserPushDelivery)) == 0
    assert client.get("/api/v1/notifications", headers=auth).json()["notifications"] == []
    # A delayed or suppressed occurrence's known ID cannot become a read notice.
    assert client.post(f"/api/v1/notifications/{notice_id}/read", headers=auth).status_code == 404
    with automation_container.repository.sessions() as db:
        row = db.get(Notification, notice_id)
        outbox = db.get(NotificationOutbox, notice_id)
        assert row.state == ("suppressed" if change == "expired" else "pending")
        assert row.read_at is None
        assert outbox.delivered is (change == "expired") and outbox.lease_until is None


@pytest.mark.parametrize("when", ["before_claim", "after_claim"])
def test_browser_push_rechecks_kind_opt_out(automation_client, automation_container, when):
    client, headers = automation_client
    auth = headers()
    repo = automation_container.notifications
    settings = replace(
        repo.settings,
        browser_push_enabled=True,
        web_push_vapid_private_key=b64url_encode((1).to_bytes(32, "big")),
        web_push_vapid_subject="mailto:ops@example.test",
        web_push_encryption_key=b64url_encode(b"6" * 32),
    )
    sent = []

    class Response:
        status_code = 201

    def requester(*args, **kwargs):
        sent.append((args, kwargs))
        return Response()

    repo.settings = settings
    repo.web_push_sender = WebPushSender(settings, requester=requester)
    repo.web_push_vault = WebPushSubscriptionVault(settings)
    public_key = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint,
    )
    assert client.put("/api/v1/browser-push/subscriptions", headers=auth, json={
        "endpoint": "https://fcm.googleapis.com/fcm/send/kind-opt-out-device",
        "p256dh": b64url_encode(public_key),
        "auth": b64url_encode(b"a" * 16),
        "expiration_time": None,
    }).status_code == 200
    preferences = {
        "in_app_enabled": True, "automation_updates_enabled": True, "browser_push_enabled": True,
    }
    assert client.put("/api/v1/notification-preferences", headers=auth, json=preferences).status_code == 200
    _, automation = create_goal_and_automation(client, auth)
    accepted = automation_container.automations.accept_occurrence(
        automation["id"], 1, utcnow().replace(microsecond=0),
    )
    assert accepted["state"] == "accepted"
    claimed = repo.claim_notifications()
    assert len(claimed) == 1
    repo.deliver_notification(claimed[0])
    if when == "after_claim":
        claimed_push = repo.claim_browser_push_deliveries()
        assert len(claimed_push) == 1
    assert client.put("/api/v1/notification-preferences", headers=auth, json={
        **preferences, "automation_updates_enabled": False,
    }).status_code == 200
    if when == "before_claim":
        assert repo.claim_browser_push_deliveries() == []
    else:
        repo.deliver_browser_push(claimed_push[0])
    with automation_container.repository.sessions() as db:
        push = db.scalar(select(BrowserPushDelivery))
        assert push.state == "suppressed"
        assert push.lease_until is None
    assert sent == []


@pytest.mark.parametrize("revise_before_completion", [False, True])
def test_briefing_completion_replay_uses_admitted_profile(
    automation_client, automation_container, revise_before_completion,
):
    """An approved future profile update must not rename an existing completion."""
    client, headers = automation_client
    auth = headers()
    _enable_briefings(automation_container)
    goal, _, _, _ = create_project_document_goal(
        client, auth, automation_container, key="completion-profile-change-goal",
    )
    response = client.post(
        "/api/v1/automations",
        headers=auth | {"Idempotency-Key": "completion-profile-change"},
        json=briefing_automation_payload(goal),
    )
    assert response.status_code == 201, response.text
    automation = response.json()
    repository = automation_container.automations
    accepted = repository.accept_occurrence(
        automation["id"], automation["revision"], utcnow().replace(microsecond=0),
    )
    assert accepted["state"] == "accepted"

    def complete():
        with automation_container.repository.sessions.begin() as db:
            db.get(AgentRun, accepted["run_id"]).state = "completed"
        repository.notify_run_completed(accepted["run_id"])

    if not revise_before_completion:
        complete()
    changed = client.patch(
        f'/api/v1/automations/{automation["id"]}', headers=auth,
        json={"expected_revision": automation["revision"], "run_profile": "proactive",
              "tool_allowlist": ["daily_plan.create"]},
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["run_profile"] == "proactive"
    if revise_before_completion:
        complete()
    repository.notify_run_completed(accepted["run_id"])
    with automation_container.repository.sessions() as db:
        notices = db.scalars(select(Notification).where(
            Notification.automation_id == automation["id"],
        )).all()
        assert len(notices) == 1
        assert notices[0].occurrence_id == accepted["occurrence_id"]
        assert notices[0].kind == "automation_completed"
        assert notices[0].title == "Briefing ready"


@pytest.fixture
def weekly_read_review(weekly_review, automation_container):
    """A reviewed weekly project briefing with a synthetic read-only calendar."""
    from test_connector_reads import connect_read, create_grant, enable_reads

    client, auth, body, _due = weekly_review
    enable_reads(automation_container)
    with automation_container.repository.sessions.begin() as db:
        owner = db.scalar(select(Account.id).where(Account.subject == "alice"))
        version = db.scalar(select(DocumentVersion).where(DocumentVersion.document_id == body["document_ids"][0]))
        source = b"Approved weekly Spanish briefing source."
        version.byte_size = len(source)
        version.sha256 = hashlib.sha256(source).hexdigest()
        object_key = version.object_key
    automation_container.storage.put(object_key, source, "text/plain")
    grant = create_grant(automation_container, owner, connect_read(automation_container, owner, "calendar_read"))
    reads = automation_container.connector_reads
    asyncio.run(reads.sync(owner, grant["id"], force_full=True))
    subscription = asyncio.run(reads.subscribe(owner, grant["id"]))
    response = client.post(WEEKLY_BRIEFING_URL, headers=auth, json={**body, "calendar_grant_id": grant["id"]})
    assert response.status_code == 201, response.text
    return response.json(), owner, grant["id"], subscription["id"]


def test_weekly_expired_calendar_subscription_cannot_admit_occurrence(weekly_read_review, automation_container):
    from services.coworker.models import ConnectorSubscription

    automation, owner, _grant_id, subscription_id = weekly_read_review
    with automation_container.repository.sessions.begin() as db:
        db.get(ConnectorSubscription, subscription_id).expires_at = utcnow() - timedelta(seconds=1)
    result = automation_container.automations.accept_occurrence(automation["id"], automation["revision"], utcnow())
    assert result["state"] == "blocked" and result["run_id"] is None, result
    with automation_container.repository.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun).where(AgentRun.owner_id == owner)) == 0
        assert db.scalar(select(func.count()).select_from(Notification).where(Notification.automation_id == automation["id"])) == 0


@pytest.mark.parametrize("revocation", ["grant", "expiry", "subscription", "disabled"])
def test_admitted_weekly_calendar_authority_rechecked_before_new_effects(
    weekly_read_review, automation_container, revocation,
):
    from services.coworker.models import Artifact, ConnectorReadGrant, ConnectorSubscription, Task
    from services.coworker.schemas import TaskCreate

    automation, owner, grant_id, subscription_id = weekly_read_review
    occurrence = automation_container.automations.accept_occurrence(automation["id"], automation["revision"], utcnow())
    assert occurrence["state"] == "accepted", occurrence
    run_id = occurrence["run_id"]
    # The planner was entitled to original context, so authority must still
    # be checked after inference when a child task publishes private output.
    automation_container.context.planner_context(owner, run_id)
    task, _ = automation_container.repository.create_task(
        owner, TaskCreate(instruction="Prepare the reviewed private briefing.", skill_id="daily_plan", output_language="es-MX"),
        f"agent:{run_id}:1", enqueue=False, agent_run_id=run_id,
    )
    if revocation == "disabled":
        settings = replace(automation_container.settings, connector_reads_enabled=False)
        automation_container.context.settings = settings
        automation_container.repository.settings = settings
        automation_container.agent.settings = settings
    elif revocation == "grant":
        automation_container.connector_reads.repo.revoke(owner, grant_id)
    else:
        with automation_container.repository.sessions.begin() as db:
            if revocation == "expiry":
                db.get(ConnectorReadGrant, grant_id).expires_at = utcnow() - timedelta(seconds=1)
            else:
                db.get(ConnectorSubscription, subscription_id).state = "revoked"

    body = b"Private synthetic calendar-dependent output"
    object_key = f"{owner}/outputs/{task['id']}/briefing.txt"
    automation_container.storage.put(object_key, body, "text/plain")
    with pytest.raises(CoworkerError) as context_error:
        automation_container.context.planner_context(owner, run_id)
    assert context_error.value.code == "briefing_source_revoked"
    with pytest.raises(CoworkerError) as reservation_error:
        automation_container.agent.reserve_planner(run_id, 64)
    assert reservation_error.value.code == "briefing_source_revoked"
    with pytest.raises(CoworkerError) as publication_error:
        automation_container.repository.complete(task["id"], [{
            "filename": "briefing.txt", "content_type": "text/plain",
            "object_key": object_key, "sha256": hashlib.sha256(body).hexdigest(), "byte_size": len(body),
        }])
    assert publication_error.value.code == "briefing_source_revoked"
    with automation_container.repository.sessions() as db:
        assert db.get(AgentRun, run_id).planner_calls == 0
        assert db.get(Task, task["id"]).state != "completed"
        assert db.scalar(select(func.count()).select_from(Artifact).where(Artifact.task_id == task["id"])) == 0
        assert db.scalar(select(func.count()).select_from(Notification).where(Notification.automation_id == automation["id"])) == 0
        assert db.scalar(select(func.count()).select_from(ExternalAction).where(ExternalAction.owner_id == owner)) == 0


def test_weekly_calendar_revoked_between_reservation_and_run_commit(
    weekly_read_review, automation_container, monkeypatch,
):
    from services.coworker.models import ConnectorSubscription

    automation, owner, _grant_id, subscription_id = weekly_read_review
    create = automation_container.agent.create

    def revoke_before_create(*args, **kwargs):
        with automation_container.repository.sessions.begin() as db:
            db.get(ConnectorSubscription, subscription_id).state = "revoked"
        return create(*args, **kwargs)

    monkeypatch.setattr(automation_container.agent, "create", revoke_before_create)
    result = automation_container.automations.accept_occurrence(automation["id"], automation["revision"], utcnow())
    assert result["state"] == "blocked" and result["run_id"] is None, result
    with automation_container.repository.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun).where(AgentRun.owner_id == owner)) == 0
        assert db.scalar(select(func.count()).select_from(AgentOutbox).join(AgentRun).where(AgentRun.owner_id == owner)) == 0


def test_weekly_calendar_selection_edit_does_not_broaden_next_run(
    weekly_read_review, automation_container, weekly_review,
):
    """The scope and language of a committed run remain pinned to its review."""
    automation, owner, grant_id, _subscription_id = weekly_read_review
    client, auth, _body, _due = weekly_review
    first_due = utcnow()
    first = automation_container.automations.accept_occurrence(automation["id"], automation["revision"], first_due)
    assert first["state"] == "accepted", first
    response = client.patch(f'/api/v1/automations/{automation["id"]}', headers=auth, json={
        "expected_revision": automation["revision"], "output_language": "ar", "connector_read_grant_ids": [],
    })
    assert response.status_code == 200, response.text
    changed = response.json()
    # Editing a future schedule is not a provider revocation: old runs retain
    # precisely their admitted scope, while new occurrences use no calendar.
    with automation_container.repository.sessions.begin() as db:
        old_run = db.get(AgentRun, first["run_id"])
        assert old_run.connector_read_grant_ids == [grant_id]
        assert old_run.output_language == "es-MX"
        pinned = list(old_run.input_versions)
        old_run.state = "completed"
    second = automation_container.automations.accept_occurrence(
        automation["id"], changed["revision"], first_due + timedelta(seconds=1),
    )
    assert second["state"] == "accepted", second
    with automation_container.repository.sessions() as db:
        old = db.get(AgentRun, first["run_id"])
        new = db.get(AgentRun, second["run_id"])
        assert old.input_versions == pinned == new.input_versions
        assert old.connector_read_grant_ids == [grant_id] and old.output_language == "es-MX"
        assert new.connector_read_grant_ids == [] and new.output_language == "ar"
        assert old.action_ids == new.action_ids == []
        assert new.owner_id == owner
    replay = automation_container.automations.accept_occurrence(automation["id"], automation["revision"], first_due)
    assert replay["replayed"] and replay["run_id"] == first["run_id"]
