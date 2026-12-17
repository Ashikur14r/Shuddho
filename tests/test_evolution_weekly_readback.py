"""Controlled clock, real owner APIs, local storage and Runtime v3. No provider I/O."""
import asyncio
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile
from datetime import datetime, timezone, timedelta
from uuid import uuid4

import pytest
pytest.importorskip("temporalio", reason="Weekly readback uses the full coworker runtime")
from sqlalchemy import select

from scripts import evolution_agent_adapters as adapters
from services.coworker.agent_runtime import AgentRuntime
from services.coworker.agent_schemas import AgentV3Decision
from services.coworker.connector_read_schemas import ConnectorReadGrantCreate
from services.coworker.drafting import DraftResult, DeepSeekDraftModel
from services.coworker.models import (Account, Document, DocumentVersion, ExternalAction, Notification,
                                      ProjectResource, Task, Workspace)
from services.coworker.runner import DocumentRunner
from services.coworker.schemas import parse_draft
from test_automations import (automation_client, automation_container, briefing_automation_payload,
                              create_project_document_goal, _enable_briefings)
from test_connector_reads import connect_read, enable_reads

DUE = datetime(2026, 12, 17, 3, tzinfo=timezone.utc)
REVISION = "8153c4cef2530687829dcf3dc09d572ccb7c0e6e"
FACTS = ["Maya", "300 BDT", "2026-12-31"]


class Planner:
    async def decide(self, goal, tools, observations, *, remaining_budget, dependencies):
        decision = AgentV3Decision(decision="complete") if observations else AgentV3Decision(
            decision="next_step", tool="daily_plan.create", objective=goal)
        return decision, 30, 1, {"model": "controlled", "prompt_sha256": "a"*64, "tool_schema_sha256": "b"*64}


class Draft:
    def __init__(self, settings):
        self.messages = DeepSeekDraftModel(settings, skill_id="daily_plan").messages

    calls = 0

    async def generate(self, messages, output_language, source_ids):
        self.calls += 1
        assert all(anchor in messages[-1]["content"] for anchor in FACTS)
        title, when, labels = {
            "es": ("Resumen del proyecto", "Mañana", ["Alta", "Media", "Baja", "Indicada", "Propuesta"]),
            "ar": ("ملخص المشروع", "الصباح", ["عالية", "عادية", "منخفضة", "محدد", "مقترح"]),
        }[output_language]
        draft = parse_draft("daily_plan", {
            "title": title, "output_language": output_language, "overview": " · ".join(FACTS),
            "labels": dict(zip(["high", "normal", "low", "provided", "suggested"], labels)),
            "items": [{"task": title, "when": when, "priority": "high", "basis": "provided",
                       "source_ids": sorted(source_ids)}], "missing_information": [],
        })
        return DraftResult(draft, 50, 1)


def test_controlled_weekly_owner_readback(automation_client, automation_container, monkeypatch):
    c = automation_container
    client, headers = automation_client
    auth, other = headers(), headers("bob")
    class Clock(datetime):
        instant = DUE - timedelta(days=1)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    monkeypatch.setattr("services.coworker.models.datetime", Clock)
    monkeypatch.setattr("services.coworker.time.datetime", Clock)
    monkeypatch.setattr("services.coworker.connector_read_schemas.datetime", Clock)
    enable_reads(c)
    settings = _enable_briefings(c)
    c.context.settings = c.memory.settings = settings
    goal, pid, doc, v1 = create_project_document_goal(client, auth, c)
    doc2, v2 = str(uuid4()), str(uuid4())
    with c.repository.sessions.begin() as db:
        owner = db.scalar(select(Account.id).where(Account.subject == "alice"))
        workspace = db.scalar(select(Workspace.id).where(Workspace.owner_id == owner))
        db.add(Document(id=doc2, owner_id=owner, workspace_id=workspace, filename="deadline.txt"))
        db.flush()
        db.add(ProjectResource(project_id=pid, owner_id=owner, resource_type="document", resource_id=doc2))
        first = db.get(DocumentVersion, v1)
        body = "নাম Maya · 300 BDT".encode()
        first.byte_size, first.sha256, first.expires_at = len(body), sha256(body).hexdigest(), DUE + timedelta(days=30)
        c.storage.put(first.object_key, body, "text/plain")
        body = b"Deadline 2026-12-31"
        c.storage.put("inputs/deadline", body, "text/plain")
        db.add(DocumentVersion(id=v2, document_id=doc2, owner_id=owner, version=1, kind="txt",
            object_key="inputs/deadline", state="uploaded", expires_at=first.expires_at,
            byte_size=len(body), sha256=sha256(body).hexdigest()))
    calendar = connect_read(c, owner, "calendar_read")
    grant, _ = c.connector_reads.repo.create(owner, ConnectorReadGrantCreate(
        connection_id=calendar["id"], expires_at=DUE + timedelta(days=20)), "weekly-calendar")
    asyncio.run(c.connector_reads.sync(owner, grant["id"], force_full=True))
    asyncio.run(c.connector_reads.subscribe(owner, grant["id"]))
    snapshot = c.connector_reads.repo.snapshots(owner, grant["id"])[0]
    goal_path = "/api/v1/goals/" + goal["id"]
    goal = client.patch(goal_path, headers=auth, json={"expected_revision": 1,
        "objective": "প্রতি বৃহস্পতিবার ঢাকা সময় সকাল ৯টায় আমার প্রজেক্টের সারাংশ স্প্যানিশে তৈরি করো। টিমকে পাঠানোর আগে আমাকে দেখাও।",
        "authorized_resources": [{"kind": "document", "reference": id_} for id_ in (doc, doc2)]}).json()
    body = briefing_automation_payload(goal)
    body.update(output_language="es", schedule={"kind": "weekly", "weekdays": ["thu"], "hour": 9, "minute": 0},
                connector_read_grant_ids=[grant["id"]], expires_at=(DUE + timedelta(days=30)).isoformat())
    created = client.post("/api/v1/automations", headers=auth | {"Idempotency-Key": "weekly-test-schedule"}, json=body)
    assert created.status_code == 201, created.text
    aid = created.json()["id"]
    url = "/api/v1/automations/" + aid
    prior = None
    for revision, language in enumerate(("es", "ar"), 1):
        if revision == 2:
            goal = client.patch(goal_path, headers=auth, json={"expected_revision": goal["revision"],
                "objective": "প্রতি বৃহস্পতিবার ঢাকা সময় সকাল ৯টায় প্রজেক্টের সারাংশ আরবিতে তৈরি করো।"}).json()
            assert client.patch(url, headers=auth, json={"expected_revision": 1, "goal_revision": goal["revision"],
                                                        "output_language": "ar"}).status_code == 200
        Clock.instant = due = DUE + timedelta(days=7*(revision - 1))
        first = c.automations.accept_occurrence(aid, revision, due)
        assert first["state"] == "accepted", first
        rid = first["run_id"]
        context = c.context.for_run(owner, rid)
        calendar_items = [i["provenance"] for i in context["items"] if i["provenance"].get("grant_id")]
        if revision == 1:
            assert [(i["grant_id"], i["snapshot_id"]) for i in calendar_items] == [(grant["id"], snapshot["id"])]
        else:
            # An eight-day-old calendar copy cannot enter the new planning context.
            assert not calendar_items
            assert any(i["source_id"] == "conn-" + snapshot["id"][:12] and i["reason"] == "stale"
                       for i in context["invalidated"])
        model = Draft(settings)
        def worker():
            return AgentRuntime(c, DocumentRunner(c, model), planner=Planner())
        runtime = worker()
        assert asyncio.run(runtime.decide_v3(rid, activity_key="plan"))["decision"] == "next_step"
        assert asyncio.run(runtime.execute_step(rid, 1)) == {"status": "completed"}
        runtime = worker()
        assert c.automations.accept_occurrence(aid, revision, due)["run_id"] == rid
        assert asyncio.run(runtime.execute_step(rid, 1))["status"] == "completed"
        assert model.calls == 1
        assert asyncio.run(runtime.decide_v3(rid, activity_key="finish"))["decision"] == "complete"
        runtime.complete(rid)
        c.automations.notify_run_completed(rid)
        c.automations.notify_run_completed(rid)
        with c.repository.sessions() as db:
            tasks = db.scalars(select(Task.id).where(Task.agent_run_id == rid)).all()
            assert len(tasks) == 1
            assert len(db.scalars(select(Notification).where(Notification.occurrence_id == first["occurrence_id"])).all()) == 1
            actions = db.scalars(select(ExternalAction)).all()
            assert actions == []
        args = dict(client=client, auth=auth, other=other, case_id="weekly-" + language, source_revision=REVISION,
                    automation_id=aid, run_id=rid, due_at=due.isoformat(), versions=[v1, v2],
                    task_ids=tasks, facts=FACTS, language=language, sends=len(actions))
        reports = adapters.weekly_readback(**args)
        assert all(report["passed"] for report in reports), reports
        with pytest.raises(ValueError, match="Cross-owner"):
            adapters.weekly_readback(**{**args, "other": auth})
        assert not all(report["passed"] for report in adapters.weekly_readback(**{**args, "versions": [v1]}))
        if prior:
            assert client.get(prior[0], headers=auth).content == prior[1]
        task = client.get("/api/v1/tasks/" + tasks[0], headers=auth).json()
        docx = next(a for a in task["artifacts"] if a["filename"].endswith(".docx"))
        word = client.get("/api/v1/artifacts/" + docx["id"] + "/content", headers=auth)
        with ZipFile(BytesIO(word.content)) as archive:
            assert (b"<w:bidi " in archive.read("word/document.xml")) is (language == "ar")
        artifact = next(a for a in task["artifacts"] if a["filename"].endswith(".txt"))
        path = "/api/v1/artifacts/" + artifact["id"] + "/content"
        prior = path, client.get(path, headers=auth).content
        assert ("Resumen" if language == "es" else "ملخص") in prior[1].decode()
    assert client.post(url + "/pause", headers=auth, json={"expected_revision": 2}).status_code == 200
    Clock.instant += timedelta(days=7)
    assert c.automations.accept_occurrence(aid, 2, Clock.instant)["run_id"] is None
    paused = c.automations.accept_occurrence(aid, 3, Clock.instant)
    assert paused["reason"] == "not_active" and paused["run_id"] is None
    assert client.post(url + "/resume", headers=auth, json={"expected_revision": 3}).status_code == 200
    Clock.instant += timedelta(seconds=3601)
    late = c.automations.accept_occurrence(aid, 4, Clock.instant - timedelta(seconds=3601))
    assert late["reason"] == "catchup_window" and late["run_id"] is None
