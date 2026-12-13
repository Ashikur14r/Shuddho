"""Signed reviewed conversation → native result → edited private source, in EN/BN.

Only paid planner/draft inference is simulated. API authorization, optimistic
revisions, repositories, runtime, prompt construction and native exports are real.
Rendered Writing interactions are covered separately by the editor tests.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import multiprocessing
import os
from dataclasses import replace

import pytest

pytest.importorskip("sqlalchemy", reason="Install the coworker extra for the reviewed journey")
pytest.importorskip("temporalio", reason="Install the coworker extra for the reviewed journey")

from docx import Document
from pypdf import PdfReader
from sqlalchemy import func, select

from test_coworker import account, container, signed_client
from services.coworker.agent_runtime import AgentRuntime
from services.coworker.agent_schemas import AgentV3Decision
from services.coworker.container import Container
from services.coworker.drafting import DeepSeekDraftModel, DraftResult
from services.coworker.exports import validate_day6_exports
from services.coworker.models import AgentOutbox, AgentRun, Artifact, ExternalAction, ModelAttempt, Task, ToolReceipt
from services.coworker.runner import DocumentRunner
from services.coworker.schemas import DocumentPackage, DraftPackage, EmailPackage
from services.coworker.task_brief_schemas import TaskBrief, TaskBriefSuggestion


def _json(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def _upload(client, auth, filename, body):
    digest = hashlib.sha256(body).hexdigest()
    document = _json(client.post("/api/v1/documents", headers=auth, json={
        "filename": filename, "byte_size": len(body), "sha256": digest,
    }), 201)
    path = f'/api/v1/documents/{document["id"]}/content'
    saved = _json(client.put(path, headers=auth, content=body))
    assert saved["state"] == "uploaded"
    assert saved["version_id"] == document["version_id"]
    assert saved["sha256"] == digest and saved["byte_size"] == len(body)
    downloaded = client.get(path, headers=auth)
    assert downloaded.status_code == 200 and downloaded.content == body
    return saved


def _counts(container):
    with container.repository.sessions() as db:
        return {
            model.__name__: db.scalar(select(func.count()).select_from(model))
            for model in (AgentRun, AgentOutbox, Task, ToolReceipt, Artifact, ModelAttempt)
        }


@pytest.mark.parametrize("language", ["en", "bn"])
def test_reviewed_source_to_native_result_and_same_conversation_return(
    container, signed_client, language,
):
    words = {
        "en": {
            "objective": "Create a detailed report about quarterly sales",
            "title": "Quarterly project review",
            "sentence": "The team completed 12 reviews.",
            "limitation": "The findings are limited to the reviewed sample.",
            "constraints": ["Preserve the sample-size limitation.", "Keep the report to two pages."],
            "deliverables": ["Editable project report", "Unsent email draft"],
            "memory": "Use a neutral professional tone.",
            "edit": "Reviewed edit: retain the sample limitation in the next revision.",
        },
        "bn": {
            "objective": "সংযুক্ত তথ্যের ভিত্তিতে প্রকল্পের একটি বিস্তারিত প্রতিবেদন তৈরি করুন।",
            "title": "প্রকল্পের ত্রৈমাসিক পর্যালোচনা",
            "sentence": "দলটি ১২টি পর্যালোচনা সম্পন্ন করেছে।",
            "limitation": "ফলাফলগুলো পর্যালোচিত নমুনার মধ্যে সীমাবদ্ধ।",
            "constraints": ["নমুনার আকারের সীমাবদ্ধতা উল্লেখ করুন।", "প্রতিবেদনটি সর্বোচ্চ দুই পৃষ্ঠায় রাখুন।"],
            "deliverables": ["সম্পাদনাযোগ্য প্রকল্প প্রতিবেদন", "না পাঠানো ইমেইল খসড়া"],
            "memory": "নিরপেক্ষ পেশাদার ভাষা ব্যবহার করুন।",
            "edit": "পর্যালোচিত সম্পাদনা: পরবর্তী সংস্করণেও নমুনার সীমাবদ্ধতা রাখুন।",
        },
    }[language]
    settings = replace(
        container.settings, conversations_enabled=True, projects_enabled=True,
        agent_runtime_enabled=True, agent_runtime_v3_enabled=True,
        intelligent_planner_enabled=True, work_services_enabled=True,
        agent_memory_enabled=True, context_retrieval_enabled=True,
    )
    settings.validate()
    container.settings = settings
    for service in (container.repository, container.agent, container.conversations,
                    container.projects, container.conversation_task_briefs,
                    container.conversation_dispatch, container.memory, container.context):
        service.settings = settings
    client, headers = signed_client
    auth, foreign = headers(), headers("other-owner")
    owner = account(container)
    source_text = words["sentence"] + "\n" + words["limitation"]
    source = _upload(client, auth, f"quarterly-source-{language}.txt", source_text.encode("utf-8"))
    assert client.get(f'/api/v1/documents/{source["id"]}/content', headers=foreign).status_code == 404

    project = _json(client.post("/api/v1/projects", headers={
        **auth, "Idempotency-Key": "rukh-reviewed-project",
    }, json={"name": words["title"], "description": "Preserve the reviewed evidence limitations."}), 201)
    conversation = _json(client.post("/api/v1/conversations", headers={
        **auth, "Idempotency-Key": "rukh-reviewed-conversation",
    }, json={"title": words["title"]}), 201)
    project_path = f'/api/v1/projects/{project["id"]}'
    conversation_path = f'/api/v1/conversations/{conversation["id"]}'
    project = _json(client.post(project_path + "/resources", headers=auth, json={
        "resource_type": "document", "resource_id": source["id"], "expected_revision": project["revision"],
    }))
    stale_link = {"resource_type": "conversation", "resource_id": conversation["id"], "expected_revision": 1}
    assert client.post(project_path + "/resources", headers=auth, json=stale_link).status_code == 409
    project = _json(client.post(project_path + "/resources", headers=auth, json={
        **stale_link, "expected_revision": project["revision"],
    }))
    assert project["revision"] == 3
    assert client.get(project_path, headers=foreign).status_code == 404
    assert client.get(conversation_path, headers=foreign).status_code == 404

    selected_memory = _json(client.post("/api/v1/memory", headers=auth, json={
        "namespace": "writing", "key": "reviewed_tone", "value": words["memory"], "language": language,
    }), 201)
    unselected = _json(client.post("/api/v1/memory", headers=auth, json={
        "namespace": "writing", "key": "unselected_report_detail",
        "value": "UNSELECTED_MEMORY_CANARY should never enter this report.", "language": "en",
    }), 201)
    memory_pins = [{"fact_id": selected_memory["id"], "expected_version": selected_memory["version"]}]
    expected_memory = [{key: selected_memory[key] for key in ("namespace", "key", "value", "language")}]
    expected_memory_provenance = [{"id": selected_memory["id"], "version": selected_memory["version"]}]
    message = _json(client.post(conversation_path + "/messages", headers=auth, json={
        "text": words["objective"], "client_request_key": "rukh-reviewed-source-message",
        "selected_resource_ids": [source["version_id"]],
    }), 201)
    assert message["conversation_id"] == conversation["id"] and message["sequence"] == 1
    assert message["selected_sources"][0]["resource_id"] == source["version_id"]
    message_path = conversation_path + "/messages/" + message["id"]
    brief = {
        "objective": words["objective"], "constraints": words["constraints"],
        "deliverables": words["deliverables"], "source_ids": [source["version_id"]],
        "relevant_message_ids": [message["id"]], "output_language": language,
    }
    preview_payload = {
        "expected_sequence": 1, "project_id": project["id"], "brief": brief, "memory_pins": memory_pins,
    }
    preview = _json(client.post(message_path + "/task-brief/preview", headers=auth, json=preview_payload))
    assert preview["state"] == "ready" and preview["brief"] == brief
    assert preview["memory_pins"] == memory_pins
    pin = preview["selected_sources"][0]
    assert (pin["resource_type"], pin["resource_id"], pin["document_id"], pin["version"], pin["sha256"]) == (
        "document_version", source["version_id"], source["id"], 1, source["sha256"],
    )
    assert preview["project_context"]["project_id"] == project["id"]
    assert preview["project_context"]["revision"] == project["revision"]
    assert _counts(container) == {"AgentRun": 0, "AgentOutbox": 0, "Task": 0,
                                  "ToolReceipt": 0, "Artifact": 0, "ModelAttempt": 0}

    dispatch_payload = {
        "expected_sequence": 1, "project_id": project["id"], "reviewed_brief": brief,
        "memory_pins": memory_pins, "output_language": language,
        "expected_digest": preview["canonical_digest"],
    }
    admitted = _json(client.post(message_path + "/dispatch", headers=auth, json=dispatch_payload), 202)
    replay = client.post(message_path + "/dispatch", headers=auth, json=dispatch_payload)
    assert _json(replay)["run_id"] == admitted["run_id"]
    assert replay.headers["Idempotent-Replayed"] == "true"
    for changed in (
        {"expected_digest": "0" * 64},
        {"output_language": "bn" if language == "en" else "en"},
        {"memory_pins": []},
        {"reviewed_brief": {**brief, "source_ids": []}},
    ):
        rejected = client.post(message_path + "/dispatch", headers=auth, json={**dispatch_payload, **changed})
        assert rejected.status_code == 409, rejected.text
    run_id = admitted["run_id"]
    run_path = f"/api/v1/agent-runs/{run_id}"
    assert client.get(run_path, headers=foreign).status_code == 404
    worker = container.agent.worker_run(run_id)
    assert worker["reviewed_brief"]["canonical_digest"] == preview["canonical_digest"]
    assert worker["reviewed_brief"]["brief"] == brief
    assert worker["reviewed_brief"]["source_pins"] == preview["selected_sources"]
    assert worker["project_context"]["memory_pins"] == memory_pins
    assert _counts(container)["AgentRun"] == _counts(container)["AgentOutbox"] == 1

    class PaidPlanner:
        calls = 0

        async def decide(self, goal, tools, observations, *, remaining_budget, dependencies):
            self.calls += 1
            assert goal == words["objective"] and "report.create" in tools
            assert dependencies["reviewed_brief"] == brief
            context = dependencies["context"]
            assert context["current_instruction"] == words["objective"]
            assert context["explicit_memory"] == expected_memory
            assert context["memory_provenance"] == expected_memory_provenance
            source_items = [item for item in context["items"] if item["sha256"] == source["sha256"]]
            assert len(source_items) == 1 and source_items[0]["source_type"] == "workspace_document"
            assert all(text in source_items[0]["excerpt"] for text in (words["sentence"], words["limitation"]))
            assert unselected["value"] not in json.dumps(dependencies, ensure_ascii=False)
            decision = (AgentV3Decision(decision="complete") if observations else AgentV3Decision(
                decision="next_step", tool="report.create", objective=words["objective"],
            ))
            return decision, 30, 1, {
                "model": "paid-inference-test-double", "prompt_sha256": "a" * 64,
                "tool_schema_sha256": "b" * 64,
            }

    class PaidDraft:
        calls = 0

        def messages(self, task, sources):
            self.sources = sources
            # Use the production prompt builder; replace only the paid inference.
            return DeepSeekDraftModel(settings).messages(task, sources)

        async def generate(self, messages, output_language, source_ids):
            self.calls += 1
            payload = json.loads(messages[-1]["content"])
            assert payload["task"]["instruction"] == words["objective"]
            assert payload["task"]["output_language"] == output_language == language
            assert payload["context"]["reviewed_brief"] == {
                key: brief[key] for key in ("objective", "constraints", "deliverables")
            }
            assert payload["context"]["memory"] == expected_memory
            assert unselected["value"] not in json.dumps(messages, ensure_ascii=False)
            assert source_ids == {"notes", source["version_id"]}
            assert next(item for item in self.sources if item["id"] == source["version_id"])["text"] == source_text
            self.package = DraftPackage.model_validate({
                "report": {"title": words["title"], "summary": words["sentence"], "sections": [{
                    "heading": words["title"], "paragraphs": [words["sentence"], words["limitation"]],
                    "source_ids": sorted(source_ids),
                }]},
                "email": {"subject": words["title"], "body": source_text},
                "output_language": output_language, "missing_information": [],
            })
            return DraftResult(self.package, 180, 1)

    planner, model = PaidPlanner(), PaidDraft()
    runtime = AgentRuntime(container, DocumentRunner(container, model), planner=planner)
    planned = asyncio.run(runtime.decide_v3(run_id, activity_key="reviewed-journey/report"))
    assert planned == {"decision": "next_step", "ordinal": 1}
    assert asyncio.run(runtime.execute_step(run_id, 1)) == {"status": "completed"}
    assert asyncio.run(runtime.decide_v3(run_id, activity_key="reviewed-journey/complete")) == {"decision": "complete"}
    runtime.complete(run_id)
    completed = _json(client.get(run_path, headers=auth))
    assert completed["state"] == "completed" and completed["evidence"]["verified_receipt_count"] == 1
    receipt = completed["tool_invocations"][0]["receipt"]
    assert receipt["status"] == "completed" and receipt["resource_type"] == "task"
    task_id = receipt["resource_id"]
    result = _json(client.get(f"/api/v1/tasks/{task_id}", headers=auth))
    assert result["state"] == "completed" and result["output_language"] == language
    assert client.get(f"/api/v1/tasks/{task_id}", headers=foreign).status_code == 404
    with container.repository.sessions() as db:
        task = db.get(Task, task_id)
        assert task.owner_id == owner and task.agent_run_id == run_id
        assert task.input_versions == [source["version_id"]]
        assert task.idempotency_key == f"agent:{run_id}:1"
    checkpoint = container.repository.step(task_id, "draft")
    assert checkpoint["memory_provenance"] == expected_memory_provenance
    assert checkpoint["draft"] == model.package.model_dump()
    expected_sources = [{key: value for key, value in item.items() if key != "text"} for item in model.sources]
    assert checkpoint["sources"] == expected_sources

    bodies, downloaded_outputs = {}, []
    assert {item["filename"] for item in result["artifacts"]} == {
        "report.docx", "report.pdf", "email-draft.txt", "source-manifest.json",
    }
    for artifact in result["artifacts"]:
        artifact_path = f'/api/v1/artifacts/{artifact["id"]}'
        download = _json(client.get(artifact_path + "/download", headers=auth))
        assert download["url"] is None and download["content_path"] == artifact_path + "/content"
        content = client.get(download["content_path"], headers=auth)
        assert content.status_code == 200 and content.headers["Cache-Control"] == "no-store"
        assert len(content.content) == artifact["byte_size"]
        assert hashlib.sha256(content.content).hexdigest() == artifact["sha256"]
        assert client.get(artifact_path + "/download", headers=foreign).status_code == 404
        assert client.get(artifact_path + "/content", headers=foreign).status_code == 404
        bodies[artifact["filename"]] = content.content
        downloaded_outputs.append((artifact["filename"], artifact["content_type"], content.content))
    # The runner invokes this same validator before storage and on final readback.
    # Reuse it on the exact owner-authenticated bytes returned by the public API.
    validate_day6_exports("report_email", model.package, downloaded_outputs, expected_sources=expected_sources)
    paragraphs = [paragraph.text for paragraph in Document(io.BytesIO(bodies["report.docx"])).paragraphs]
    assert words["sentence"] in paragraphs and words["limitation"] in paragraphs
    pdf = PdfReader(io.BytesIO(bodies["report.pdf"]))
    assert not pdf.is_encrypted and 1 <= len(pdf.pages) <= 2
    pdf_text = "\n".join(page.extract_text() or "" for page in pdf.pages)
    assert source["version_id"] in pdf_text and "\ufffd" not in pdf_text
    if language == "en":
        assert words["sentence"] in pdf_text
    else:
        assert any("\u0980" <= character <= "\u09ff" for character in pdf_text)
    assert bodies["email-draft.txt"].decode("utf-8") == words["title"] + "\n\n" + source_text
    manifest = json.loads(bodies["source-manifest.json"])
    assert manifest == {"sources": expected_sources, "output_language": language,
                        "missing_information": [], "delivery_status": "draft_ready"}
    assert next(item for item in manifest["sources"] if item["id"] == source["version_id"])["sha256"] == source["sha256"]
    assert all("text" not in item for item in manifest["sources"])

    before_counts = _counts(container)
    assert before_counts == {"AgentRun": 1, "AgentOutbox": 1, "Task": 1,
                             "ToolReceipt": 1, "Artifact": 4, "ModelAttempt": 1}
    assert asyncio.run(runtime.execute_step(run_id, 1)) == {"status": "completed"}
    assert planner.calls == 2 and model.calls == 1
    assert _json(client.get(run_path, headers=auth)) == completed
    assert _json(client.get(f"/api/v1/tasks/{task_id}", headers=auth))["artifacts"] == result["artifacts"]
    assert _counts(container) == before_counts
    page = _json(client.get(conversation_path + "/activity", params={"after": "start"}, headers=auth))
    assert [(item["message_id"], item["run_id"], item["state"]) for item in page["items"]] == [
        (message["id"], run_id, "completed"),
    ]
    assert _json(client.get(conversation_path + "/activity", params={"after": page["next_cursor"]}, headers=auth))["items"] == []
    assert _json(client.get(conversation_path + "/activity", headers=auth))["items"][0]["run_id"] == run_id
    assert client.get(conversation_path + "/activity", headers=foreign).status_code == 404

    edited_body = bodies["email-draft.txt"] + ("\n\n" + words["edit"]).encode("utf-8")
    edited = _upload(client, auth, f"reviewed-email-{language}.txt", edited_body)
    assert edited["id"] != source["id"] and edited["version_id"] != source["version_id"]
    project = _json(client.post(project_path + "/resources", headers=auth, json={
        "resource_type": "document", "resource_id": edited["id"], "expected_revision": project["revision"],
    }))
    assert project["revision"] == 4
    assert {(item["resource_type"], item["resource_id"]) for item in project["resources"]} == {
        ("document", source["id"]), ("document", edited["id"]), ("conversation", conversation["id"]),
    }
    return_payload = {"text": words["edit"], "client_request_key": "rukh-reviewed-writing-return",
                      "selected_resource_ids": [edited["version_id"]]}
    returned = _json(client.post(conversation_path + "/messages", headers=auth, json=return_payload), 201)
    assert returned["conversation_id"] == conversation["id"] and returned["sequence"] == 2
    assert returned["selected_sources"][0]["resource_id"] == edited["version_id"]
    assert returned["selected_sources"][0]["sha256"] == hashlib.sha256(edited_body).hexdigest()
    assert returned["resource_links"] == []
    retried_return = client.post(conversation_path + "/messages", headers=auth, json=return_payload)
    assert _json(retried_return)["id"] == returned["id"]
    assert retried_return.headers["Idempotent-Replayed"] == "true"
    assert client.post(conversation_path + "/messages", headers=auth, json={
        **return_payload, "selected_resource_ids": [source["version_id"]],
    }).status_code == 409
    messages = _json(client.get(conversation_path + "/messages", headers=auth))["items"]
    assert [item["id"] for item in messages] == [message["id"], returned["id"]]
    assert messages[0]["resource_links"] == [{"resource_type": "agent_run", "resource_id": run_id}]
    assert client.get(f'/api/v1/documents/{edited["id"]}/content', headers=foreign).status_code == 404
    assert _counts(container) == before_counts


FACTS = {
    "bn": "Nadia Rahman প্রকল্পের জন্য ৪৮,৫০০ টাকা অনুমোদন করেছেন। সময়সীমা ১৭ ডিসেম্বর ২০২৬।",
    "en": "Nadia Rahman approved BDT 48,500. The deadline is 17 December 2026.",
    "ar": "وافقت Nadia Rahman على مبلغ ٤٨٬٥٠٠ تاكا بنغلاديشي. الموعد النهائي هو ١٧ ديسمبر ٢٠٢٦.",
}
REPORT, EMAIL = "Meeting decision report", "Unsent team email"


class ControlledDraft:
    def __init__(self, settings):
        self.settings = settings

    def messages(self, task, sources):
        assert FACTS["en"] in str(sources)
        assert task["reviewed_brief"]["deliverable_languages"][task["instruction"]] == task["output_language"]
        return DeepSeekDraftModel(self.settings, skill_id=task["skill_id"]).messages(task, sources)

    async def generate(self, messages, output_language, source_ids):
        assert FACTS["en"] in json.dumps(messages, ensure_ascii=False)
        assert source_ids
        if output_language == "bn":
            draft = DocumentPackage(output_language="bn", document={
                "title": "সভার সিদ্ধান্ত", "summary": FACTS["bn"], "sections": [
                    {"heading": "সময়সীমা", "paragraphs": [FACTS["bn"]], "source_ids": sorted(source_ids)}],
            })
        else:
            draft = EmailPackage(output_language=output_language, source_ids=sorted(source_ids),
                                 email={"subject": "Team update" if output_language == "en" else "تحديث الفريق",
                                        "body": FACTS[output_language]})
        return DraftResult(draft, 120, 1)


class ControlledPlanner:
    def __init__(self, brief):
        self.brief = brief

    async def propose_task_brief(self, history, source_ids):
        assert set(map(str, self.brief.source_ids)) <= set(source_ids)
        return TaskBriefSuggestion(state="ready", brief=self.brief), 30

    async def decide(self, goal, tools, observations, *, remaining_budget, dependencies):
        assert dependencies["reviewed_brief"]["deliverables"] == self.brief.deliverables
        if len(observations) == len(self.brief.deliverables):
            decision = AgentV3Decision(decision="complete")
        else:
            name = self.brief.deliverables[len(observations)]
            tool = "document.create" if name == REPORT else "email.draft"
            assert tool in tools
            decision = AgentV3Decision(decision="next_step", tool=tool, objective=name)
        return decision, 30, 1, {"model": "controlled", "prompt_sha256": "a" * 64, "tool_schema_sha256": "b" * 64}


def _exit_after_first_write(settings, run_id):
    """Simulate loss of a separate local worker, bypassing in-process cleanup."""
    child = Container.create(settings)
    put = child.storage.put

    def interrupt(key, body, mime):
        put(key, body, mime)
        if "/outputs/" in key:
            os._exit(73)

    child.storage.put = interrupt
    worker = AgentRuntime(child, DocumentRunner(child, ControlledDraft(settings)))
    asyncio.run(worker.execute_step(run_id, 1))


def test_signed_chat_work_recovery_grounded_followup_and_arabic_revision(container, signed_client):
    settings = replace(container.settings, conversations_enabled=True, conversation_replies_enabled=True,
                       deepseek_api_key="test-only", agent_runtime_enabled=True, agent_runtime_v3_enabled=True,
                       intelligent_planner_enabled=True, work_services_enabled=True, context_retrieval_enabled=True,
                       agent_memory_enabled=True)
    settings.validate()
    for service in (container, container.agent, container.repository, container.conversations, container.context,
                    container.conversation_replies, container.conversation_replies.grounding, container.memory,
                    container.conversation_task_briefs, container.conversation_dispatch):
        service.settings = settings
    account(container)
    client, headers = signed_client
    auth, other = headers(), headers("other")
    notes = _upload(client, auth, "notes.txt", FACTS["en"].encode())
    thread = _json(client.post("/api/v1/conversations", headers={**auth, "Idempotency-Key": "meetings-unified"},
                               json={"title": "সভার সিদ্ধান্ত"}), 201)
    path = "/api/v1/conversations/" + thread["id"] + "/messages"

    def send(instruction, source, key):
        message = _json(client.post(path, headers=auth, json={"text": instruction, "client_request_key": key,
                        "selected_resource_ids": [source]}), 201)
        return path + "/" + message["id"], message["sequence"]

    def chat(instruction, source, key, expected, answer):
        before = _counts(container)
        url, sequence = send(instruction, source, key)
        calls = []

        async def generate(history):
            calls.append(history)
            assert expected in str(history)
            return answer + " [[src-1]]"

        container.conversation_replies.model.generate = generate
        for _ in range(2):
            reply = _json(client.post(url + "/reply", headers=auth, json={"expected_sequence": sequence}))
            assert reply["state"] == "completed" and answer in reply["text"]
            assert reply["sources"][0]["source_id"] == "src-1"
        assert len(calls) == 1 and _counts(container) == before
        return url.rsplit("/", 1)[1]

    first = chat("আজকের মিটিংয়ে কী সিদ্ধান্ত হয়েছে?", notes["version_id"], "meeting-chat",
                 "48,500", FACTS["bn"])

    def work(instruction, key, languages, reference=None):
        url, sequence = send(instruction, notes["version_id"], key)
        brief = TaskBrief(objective=instruction, deliverables=list(languages), source_ids=[notes["version_id"]],
                          constraints=["Draft only. Do not send."], interaction_language="bn", source_languages=["en"],
                          deliverable_languages=languages, timezone="Asia/Dhaka")
        planner = ControlledPlanner(brief)
        container.conversation_task_briefs.model = planner
        proposal = _json(client.post(url + "/task-brief/propose", headers=auth, json={
            "expected_sequence": sequence, **({"reference_message_id": reference} if reference else {})}))
        reviewed = proposal["brief"]
        assert reviewed["deliverable_languages"] == languages
        preview = _json(client.post(url + "/task-brief/preview", headers=auth, json={
            "brief": reviewed, "expected_sequence": sequence, "memory_pins": []}))
        assert preview["canonical_digest"] != proposal["canonical_digest"]
        data = {"reviewed_brief": reviewed, "expected_sequence": sequence, "memory_pins": [],
                "expected_digest": preview["canonical_digest"]}
        run_id = _json(client.post(url + "/dispatch", headers=auth, json=data), 202)["run_id"]
        assert _json(client.post(url + "/dispatch", headers=auth, json=data))["run_id"] == run_id
        assert client.post(url + "/dispatch", headers=other, json=data).status_code == 404
        runtime = AgentRuntime(container, DocumentRunner(container, ControlledDraft(settings)), planner=planner)
        for ordinal in range(1, len(languages) + 1):
            assert asyncio.run(runtime.decide_v3(run_id, activity_key=f"{key}/{ordinal}"))["ordinal"] == ordinal
            if ordinal == 1 and REPORT in languages:
                child = multiprocessing.get_context("spawn").Process(target=_exit_after_first_write, args=(settings, run_id))
                child.start()
                child.join(timeout=60)
                if child.is_alive():
                    child.kill()
                    child.join()
                assert child.exitcode == 73
                assert _counts(container)["Artifact"] == 0
                assert len(list(settings.local_storage_path.glob("*/outputs/*/*/*"))) == 1
                runtime = AgentRuntime(container, DocumentRunner(container, ControlledDraft(settings)), planner=planner)
            for _ in range(2):
                assert asyncio.run(runtime.execute_step(run_id, ordinal)) == {"status": "completed"}
        assert asyncio.run(runtime.decide_v3(run_id, activity_key=key + "/complete")) == {"decision": "complete"}
        runtime.complete(run_id)
        saved = _json(client.get(path, headers=auth))["items"][-1]
        assert [link["resource_id"] for link in saved["resource_links"] if link["resource_type"] == "agent_run"] == [run_id]
        run = _json(client.get("/api/v1/agent-runs/" + run_id, headers=auth))
        assert run["state"] == "completed" and len(run["tool_results"]) == len(languages)
        files = {}
        for receipt in run["tool_results"]:
            assert receipt["invocation_id"] in run["evidence"]["verified_invocation_ids"]
            assert receipt["resource_type"] == "task" and receipt["status"] == "completed"
            task = _json(client.get("/api/v1/tasks/" + receipt["resource_id"], headers=auth))
            artifacts = task["artifacts"]
            assert len(artifacts) == len({item["filename"] for item in artifacts}) == 4
            text, = [item for item in artifacts if item["filename"].endswith(".txt")]
            files[task["output_language"]] = text
        return files

    def read(file, language):
        location = "/api/v1/artifacts/" + file["id"]
        assert client.get(location + "/content", headers=other).status_code == 404
        link = _json(client.get(location + "/download", headers=auth))
        response = client.get(link["content_path"], headers=auth)
        assert response.status_code == 200 and hashlib.sha256(response.content).hexdigest() == file["sha256"]
        assert FACTS[language] in response.content.decode()
        return response.content

    files = work("সিদ্ধান্তগুলো বাংলায় একটা রিপোর্ট বানাও এবং টিমের জন্য ইংরেজিতে ইমেইলের খসড়া লেখো। পাঠাবে না।",
                 "meeting-work", {REPORT: "bn", EMAIL: "en"}, first)
    original = {lang: read(file, lang) for lang, file in files.items()}
    chat("Which deadline needs attention?", files["bn"]["id"], "report-chat", "১৭ ডিসেম্বর", "17 December 2026")
    revised = work("আগের রিপোর্টটা রেখো। শুধু ইমেইলটা আরবিতে লিখো।", "email-revision", {EMAIL: "ar"})
    assert set(revised) == {"ar"} and revised["ar"]["id"] != files["en"]["id"]
    read(revised["ar"], "ar")
    assert original == {lang: read(file, lang) for lang, file in files.items()}
    assert _counts(container) == {"AgentRun": 2, "AgentOutbox": 2, "Task": 3, "Artifact": 12,
                                  "ToolReceipt": 3, "ModelAttempt": 3}
    with container.repository.sessions() as db:
        assert db.scalar(select(func.count()).select_from(ExternalAction)) == 0
