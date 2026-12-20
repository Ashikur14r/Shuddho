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
import zipfile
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
from services.coworker.drafting import DeepSeekDraftModel, DraftResult
from services.coworker.exports import validate_day6_exports
from services.coworker.models import AgentOutbox, AgentRun, Artifact, ExternalAction, ModelAttempt, Task, ToolReceipt
from services.coworker.runner import DocumentRunner
from services.coworker.schemas import DocumentPackage, DraftPackage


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


@pytest.mark.parametrize("instruction,language,interaction_language,title,body,revision", [
    (
        "মায়াকে ৩১ ডিসেম্বর ২০২৬-এর মধ্যে ৩০০ টাকা দেওয়ার কথা মনে করিয়ে দেওয়ার জন্য ইংরেজিতে একটি খসড়া লিখুন। পাঠাবেন না।",
        "en", "bn", "Payment reminder",
        "Dear Maya, please pay BDT 300 by 31 December 2026.",
        "Dear Maya, a friendly reminder to pay BDT 300 by 31 December 2026. Thank you!",
    ),
    (
        "Redacta un borrador en árabe para recordarle a Maya que pague 300 BDT antes del 31 de diciembre de 2026. No enviar.",
        "ar", "es", "تذكير بالدفع",
        "عزيزتي مايا، يرجى دفع مبلغ 300 تاكا بنغلاديشي قبل 31 ديسمبر 2026.",
        "عزيزتي مايا، تذكير ودي بدفع مبلغ 300 تاكا بنغلاديشي قبل 31 ديسمبر 2026. شكراً لك.",
    ),
])
def test_reviewed_reminder_draft_survives_worker_and_client_replacement(
    container, signed_client, instruction, language, interaction_language, title, body, revision,
):
    """Only inference is simulated; real admission, checkpoints, and exports are used."""
    settings = replace(
        container.settings, conversations_enabled=True, agent_runtime_enabled=True,
        agent_runtime_v3_enabled=True, intelligent_planner_enabled=True,
        work_services_enabled=True, context_retrieval_enabled=True,
    )
    settings.validate()
    container.settings = settings
    for service in (container.repository, container.agent, container.conversations,
                    container.conversation_task_briefs, container.conversation_dispatch,
                    container.memory, container.context):
        service.settings = settings
    client, headers = signed_client
    auth, other = headers(), headers("other-owner")
    conversation = _json(client.post("/api/v1/conversations", headers={
        **auth, "Idempotency-Key": "reminder-draft-conversation",
    }, json={"title": title}), 201)
    conversation_path = f'/api/v1/conversations/{conversation["id"]}'

    def submit(objective, key, sequence, sources=None):
        sources = sources or []
        message = _json(client.post(conversation_path + "/messages", headers=auth, json={
            "text": objective, "client_request_key": key, "selected_resource_ids": sources,
        }), 201)
        brief = {
            "objective": objective, "deliverables": ["Private reminder draft"],
            "constraints": ["Do not send"], "output_language": language,
            "interaction_language": interaction_language, "source_ids": sources,
        }
        path = conversation_path + f'/messages/{message["id"]}'
        preview = _json(client.post(path + "/task-brief/preview", headers=auth, json={
            "expected_sequence": sequence, "brief": brief, "memory_pins": [],
        }))
        payload = {
            "expected_sequence": sequence, "reviewed_brief": preview["brief"],
            "expected_digest": preview["canonical_digest"], "output_language": language,
            "memory_pins": [],
        }
        admitted = _json(client.post(path + "/dispatch", headers=auth, json=payload), 202)
        replay = client.post(path + "/dispatch", headers=auth, json=payload)
        assert _json(replay)["run_id"] == admitted["run_id"]
        assert replay.headers["Idempotent-Replayed"] == "true"
        return admitted["run_id"], path, payload

    class Planner:
        async def decide(self, goal, tools, observations, *, remaining_budget, dependencies):
            assert "document.create" in tools
            assert dependencies["reviewed_brief"]["objective"] == goal
            assert dependencies["reviewed_brief"]["output_language"] == language
            assert dependencies["reviewed_brief"]["constraints"] == ["Do not send"]
            decision = (AgentV3Decision(decision="complete") if observations else AgentV3Decision(
                decision="next_step", tool="document.create", objective=goal))
            return decision, 30, 1, {
                "model": "synthetic-inference", "prompt_sha256": "a" * 64,
                "tool_schema_sha256": "b" * 64,
            }

    class Draft:
        calls = 0
        revision_sources = None

        def messages(self, task, sources):
            return DeepSeekDraftModel(settings).messages(task, sources)

        async def generate(self, messages, output_language, source_ids):
            self.calls += 1
            payload = json.loads(messages[-1]["content"])
            assert output_language == payload["task"]["output_language"] == language
            reviewed = payload["context"]["reviewed_brief"]
            assert reviewed["interaction_language"] == interaction_language
            assert reviewed["constraints"] == ["Do not send"]
            assert reviewed["objective"] == expected_objective
            if self.calls == 2:
                self.revision_sources = payload["context"]["sources"]
            return DraftResult(DocumentPackage.model_validate({
                "kind": "document", "output_language": language,
                "document": {"title": title, "sections": [
                    {"paragraphs": [body if self.calls == 1 else revision],
                     "source_ids": ["brief"] if self.calls == 1 else ["brief", original_artifact]},
                ]},
            }), 100, 1)

    class InterruptedRunner(DocumentRunner):
        async def phase(self, task_id, phase):
            await super().phase(task_id, phase)
            if phase == "draft":
                # The model result is committed, but the old worker never
                # acknowledges the rest of the activity.
                raise asyncio.CancelledError

    def verify_output(run_id, expected):
        run = _json(client.get(f"/api/v1/agent-runs/{run_id}", headers=auth))
        assert run["state"] == "completed" and run["evidence"]["verified_receipt_count"] == 1
        task_id = run["tool_invocations"][0]["receipt"]["resource_id"]
        task = _json(client.get(f"/api/v1/tasks/{task_id}", headers=auth))
        assert task["output_language"] == language and task["state"] == "completed"
        files = {artifact["filename"]: artifact for artifact in task["artifacts"]}
        text_artifact = files["document.txt"]
        for filename in ("document.txt", "document.docx", "document.pdf"):
            artifact = files[filename]
            path = f'/api/v1/artifacts/{artifact["id"]}/content'
            response = client.get(path, headers=auth)
            assert response.status_code == 200
            assert len(response.content) == artifact["byte_size"]
            assert hashlib.sha256(response.content).hexdigest() == artifact["sha256"]
            assert client.get(path, headers=other).status_code == 404
            if filename.endswith(".txt"):
                assert expected in response.content.decode("utf-8")
            elif filename.endswith(".docx"):
                paragraphs = [p.text for p in Document(io.BytesIO(response.content)).paragraphs]
                assert expected in paragraphs
                if language == "ar":
                    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                        assert b"w:bidi" in archive.read("word/document.xml")
            else:
                assert len(PdfReader(io.BytesIO(response.content)).pages) >= 1
        return text_artifact["id"]

    expected_objective = instruction
    run_id, path, payload = submit(instruction, "reminder-original", 1)
    model = Draft()
    runtime = AgentRuntime(container, InterruptedRunner(container, model), planner=Planner())
    assert asyncio.run(runtime.decide_v3(run_id, activity_key="reminder-plan")) == {
        "decision": "next_step", "ordinal": 1,
    }
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runtime.execute_step(run_id, 1))
    with container.repository.sessions() as db:
        task = db.scalar(select(Task).where(Task.agent_run_id == run_id))
        assert container.repository.step(task.id, "draft") is not None
        assert db.scalar(select(func.count()).select_from(Artifact)) == 0

    # Reconnect with a fresh HTTP client and worker, replay the same request.
    client.close()
    client = type(client)(client.app)
    assert _json(client.post(path + "/dispatch", headers=auth, json=payload))["run_id"] == run_id
    recovered = AgentRuntime(container, DocumentRunner(container, model), planner=Planner())
    assert asyncio.run(recovered.execute_step(run_id, 1)) == {"status": "completed"}
    assert asyncio.run(recovered.decide_v3(run_id, activity_key="reminder-complete")) == {"decision": "complete"}
    recovered.complete(run_id)
    original_artifact = verify_output(run_id, body)
    assert model.calls == 1

    expected_objective = "Revise the selected document to sound friendlier; preserve all facts. Do not send."
    revision_id, _, _ = submit(expected_objective, "reminder-revision", 2, [original_artifact])
    assert revision_id != run_id
    assert asyncio.run(recovered.decide_v3(revision_id, activity_key="revision-plan")) == {
        "decision": "next_step", "ordinal": 1,
    }
    assert asyncio.run(recovered.execute_step(revision_id, 1)) == {"status": "completed"}
    assert asyncio.run(recovered.decide_v3(revision_id, activity_key="revision-complete")) == {"decision": "complete"}
    recovered.complete(revision_id)
    assert verify_output(revision_id, revision) != original_artifact
    assert verify_output(run_id, body) == original_artifact
    assert any(
        source["id"] == original_artifact and source["artifact_id"] == original_artifact
        and body in source["text"]
        for source in model.revision_sources
    )
    with container.repository.sessions() as db:
        selected = db.get(Artifact, original_artifact)
        revised_task = db.scalar(select(Task).where(Task.agent_run_id == revision_id))
        draft_step = container.repository.step(revised_task.id, "draft")
        assert {source["id"] for source in model.revision_sources} == {"brief", original_artifact}
        assert any(source["id"] == original_artifact and source["sha256"] == selected.sha256
                   and "text" not in source and "object_key" not in source
                   for source in draft_step["sources"])
    assert model.calls == 2
    assert _counts(container)["AgentRun"] == _counts(container)["AgentOutbox"] == 2
    with container.repository.sessions() as db:
        assert db.scalar(select(func.count()).select_from(ExternalAction)) == 0
