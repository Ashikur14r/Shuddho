"""Checkpointed business steps, independent of Temporal and HTTP connections."""
from __future__ import annotations

import asyncio
import hashlib
import json

from pydantic import ValidationError

from .container import Container
from .drafting import DeepSeekDraftModel, DraftFailure, DraftModel
from .errors import CoworkerError
from .extraction import extract_in_subprocess
from .exports import render_in_subprocess, validate_day6_exports
from .schemas import ResearchOptions, parse_draft, source_references
from .task_brief_schemas import TaskBrief
from .research import ResearchProvider, SearchFailure, TavilyResearchProvider, validate_evidence
from .task_workflow_versions import task_skill_for_version
from .skills import artifact_filenames

PHASE_MESSAGES = {
    "extract": "Reading your source material.",
    "research": "Searching the web and collecting source evidence.",
    "draft": "Preparing your draft.",
    "export": "Creating your downloadable documents.",
    "complete": "Checking your downloads.",
}


class DocumentRunner:
    def __init__(self, container: Container, model: DraftModel | None = None, renderer=render_in_subprocess,
                 research: ResearchProvider | None = None):
        self.container = container
        self.repo = container.repository
        self.model = model or DeepSeekDraftModel(container.settings)
        self.renderer = renderer
        self.research_provider = research or TavilyResearchProvider(container.settings)

    async def phase(self, task_id: str, phase: str):
        task = await asyncio.to_thread(self.repo.worker_task, task_id, False)
        # Completion can reach the database before the activity acknowledgement.
        if task["state"] in {"completed", "needs_input"}:
            return
        task_skill_for_version(task["workflow_version"])
        if phase not in PHASE_MESSAGES:
            raise CoworkerError("workflow_version", "This task uses an unsupported workflow version.")
        if phase == "research" and task["skill_id"] != "research":
            raise CoworkerError("workflow_version", "This task cannot use web research.")
        checkpoint = await asyncio.to_thread(self.repo.begin_phase, task_id, phase, PHASE_MESSAGES[phase])
        if checkpoint is not None:
            return
        if phase == "extract":
            await self.extract(task)
        elif phase == "research":
            await self.research(task)
        elif phase == "draft":
            await self.draft(task)
        elif phase == "export":
            await self.export(task)
        else:
            await self.complete(task)

    async def extract(self, task):
        sources = []
        if task["skill_id"] != "report_email":
            # A complete natural-language brief can be enough for a work service.
            # Include it as an owned source so facts in the request have provenance.
            sources.append({"id": "brief", "label": "Your brief", "text": task["instruction"],
                            "sha256": hashlib.sha256(task["instruction"].encode()).hexdigest()})
        if task["notes"]:
            notes = task["notes"]
            sources.append({"id": "notes", "label": "Provided notes", "text": notes,
                            "sha256": hashlib.sha256(notes.encode()).hexdigest()})
        for document in task["documents"]:
            await asyncio.to_thread(self.repo.worker_task, task["id"])
            body = await asyncio.to_thread(self.container.storage.get, document["object_key"], document["byte_size"])
            if len(body) != document["byte_size"] or hashlib.sha256(body).hexdigest() != document["sha256"]:
                raise CoworkerError("source_changed", "A source file could not be verified. Upload it again.")
            text = await asyncio.to_thread(extract_in_subprocess, body, document["kind"], self.container.settings.max_source_chars)
            sources.append({"id": document["version_id"], "label": document["filename"], "text": text,
                            "sha256": document["sha256"], "document_id": document["id"]})
        if sum(len(source["text"]) for source in sources) > self.container.settings.max_source_chars:
            raise CoworkerError("source_too_large", "The combined source is too long. Use up to 20,000 characters per task.", 413)
        await asyncio.to_thread(self.repo.save_step, task["id"], "extract", {"sources": sources})

    async def research(self, task):
        if isinstance(self.model, DeepSeekDraftModel) and not self.container.settings.deepseek_api_key:
            raise CoworkerError("model_not_configured", "Your coworker is temporarily unavailable. Please try again later.", 503)
        options = await asyncio.to_thread(self.repo.step, task["id"], "research_input")
        if options is None:
            raise CoworkerError("checkpoint_missing", "The search query could not be recovered. Please create a new task.")
        if isinstance(self.research_provider, TavilyResearchProvider):
            self.research_provider.configured()
        await asyncio.to_thread(self.repo.reserve_search, task["id"])
        # The Agent grant or selected context may be revoked after the paid
        # reservation. Revalidate immediately before the provider call. A
        # denied pre-dispatch check consumed no search credits.
        try:
            await asyncio.to_thread(
                self.repo.worker_task, task["id"], revalidate_admitted_context=True,
            )
        except BaseException:
            await asyncio.shield(asyncio.to_thread(
                self.repo.settle_search, task["id"], "failed", 0,
            ))
            raise
        try:
            result = await self.research_provider.retrieve(ResearchOptions.model_validate(options))
        except SearchFailure as error:
            await asyncio.to_thread(self.repo.settle_search, task["id"], "failed", error.credits)
            raise
        except BaseException:
            await asyncio.shield(asyncio.to_thread(self.repo.settle_search, task["id"], "unknown"))
            raise
        await asyncio.to_thread(self.repo.settle_search, task["id"], "completed", result.credits)
        await asyncio.to_thread(self.repo.save_step, task["id"], "research", {
            "sources": result.sources, "metadata": result.metadata,
        })

    async def draft(self, task):
        extracted = await asyncio.to_thread(self.repo.step, task["id"], "extract")
        if extracted is None:
            raise CoworkerError("checkpoint_missing", "Your source could not be recovered. Please create a new task.")
        if isinstance(self.model, DeepSeekDraftModel) and not self.container.settings.deepseek_api_key:
            raise CoworkerError("model_not_configured", "Your coworker is temporarily unavailable. Please try again later.", 503)
        sources = list(extracted["sources"])
        research = None
        if task["skill_id"] == "research":
            research = await asyncio.to_thread(self.repo.step, task["id"], "research")
            if not research or not research.get("sources"):
                raise CoworkerError("checkpoint_missing", "Web evidence could not be recovered. Please create a new task.")
            sources.extend(research["sources"])
        skill = task_skill_for_version(task["workflow_version"])
        handoff = {"sources": [], "provenance": []}
        if (task["skill_id"] != "research" and task.get("agent_run_id") and task.get("agent_step_id")):
            handoff = await asyncio.to_thread(
                self.container.agent.handoff_context,
                task["owner_id"], task["agent_run_id"], task["agent_step_id"],
            )
            sources.extend(handoff["sources"])
        reviewed_brief = None
        steering_instructions = []
        selected_artifact_sources = []
        if task.get("agent_run_id"):
            run_context = await asyncio.to_thread(
                self.container.agent.worker_run, task["agent_run_id"],
            )
            if run_context.get("owner_id") != task["owner_id"]:
                raise CoworkerError("task_run_scope", "The task's run could not be verified.", 404)
            if run_context.get("artifact_ids"):
                selected_artifact_sources = await asyncio.to_thread(
                    self.container.context.selected_artifact_sources,
                    task["owner_id"], task["agent_run_id"],
                )
                sources.extend(selected_artifact_sources)
                if sum(len(source["text"]) for source in sources) > self.container.settings.max_source_chars:
                    raise CoworkerError("source_too_large", "The combined source is too long. Select less source material.", 413)
            snapshot = run_context.get("reviewed_brief") or {}
            if snapshot:
                raw_brief = snapshot.get("brief") if isinstance(snapshot, dict) else None
                if not isinstance(raw_brief, dict):
                    raise CoworkerError(
                        "reviewed_brief_invalid",
                        "The reviewed task brief could not be verified. Please review the task again.",
                        409,
                    )
                try:
                    brief = TaskBrief.model_validate(raw_brief)
                except ValidationError:
                    raise CoworkerError(
                        "reviewed_brief_invalid",
                        "The reviewed task brief could not be verified. Please review the task again.",
                        409,
                    ) from None
                reviewed_brief = {
                    "objective": brief.objective,
                    "constraints": list(brief.constraints),
                    "deliverables": list(brief.deliverables),
                    **{key: value for key, value in brief.model_dump(mode="json", exclude_none=True).items()
                       if key in {"interaction_language", "source_languages", "timezone", "deliverable_languages"}},
                }
            steering_instructions = [
                {"revision": item["revision"], "instruction": item["instruction"]}
                for item in (run_context.get("steering_instructions") or [])
                if isinstance(item, dict)
                and type(item.get("revision")) is int
                and isinstance(item.get("instruction"), str)
            ]
            memory = await asyncio.to_thread(
                self.container.memory.context_for_run, task["owner_id"], task["agent_run_id"],
            )
        else:
            memory = {"facts": [], "provenance": []}
        model = (DeepSeekDraftModel(self.container.settings, self.model.transport, skill_id=skill.id)
                 if isinstance(self.model, DeepSeekDraftModel) else self.model)
        generation_context = {
            "retrieval_used": bool(research or memory["facts"] or handoff["sources"] or selected_artifact_sources),
            "tools_used": ["tavily.search"] if research else [],
        }
        prompt_task = task | ({"research": research["metadata"]} if research else {})
        prompt_task = prompt_task | {"generation_context": generation_context}
        if memory["facts"]:
            prompt_task = prompt_task | {"memory": memory["facts"]}
        if reviewed_brief is not None:
            prompt_task = prompt_task | {"reviewed_brief": reviewed_brief}
        if steering_instructions:
            prompt_task = prompt_task | {"steering_instructions": steering_instructions}
        messages = model.messages(prompt_task, sources)
        # Conservative UTF-8 byte bound, with room for chat framing and output.
        reservation = len(json.dumps(messages, ensure_ascii=False).encode()) + self.container.settings.max_output_tokens + 512
        attempt = await asyncio.to_thread(self.repo.reserve_model, task["id"], reservation)
        try:
            source_ids = {source["id"] for source in sources}
            result = await model.generate(messages, task["output_language"], source_ids)
            try:
                validated = parse_draft(skill.id, result.draft.model_dump())
                if skill.id == "research":
                    validate_evidence(validated, sources)
                if not source_references(validated).issubset(source_ids) or (
                    task["output_language"] != "auto" and validated.output_language.lower() != task["output_language"].lower()
                ):
                    raise ValueError()
            except (ValueError, TypeError, AttributeError):
                raise DraftFailure(
                    "invalid_draft",
                    "The draft did not match the requested service or sources. Please try again.",
                    total_tokens=result.total_tokens,
                    input_tokens=result.input_tokens,
                    output_tokens=result.output_tokens,
                ) from None
        except DraftFailure as error:
            await asyncio.to_thread(
                self.repo.settle_model, task["id"], attempt, error.total_tokens, None, "failed",
                input_tokens=error.input_tokens, output_tokens=error.output_tokens,
            )
            raise
        except BaseException:
            # Cancellation/worker loss has an unknown provider outcome. A lost
            # process leaves the same conservative reservation in the database.
            await asyncio.shield(asyncio.to_thread(self.repo.settle_model, task["id"], attempt, None, None, "unknown"))
            raise
        await asyncio.to_thread(
            self.repo.settle_model, task["id"], attempt, result.total_tokens, result.latency_ms, "completed",
            input_tokens=result.input_tokens, output_tokens=result.output_tokens,
        )
        manifest = [{key: value for key, value in source.items() if key != "text"} for source in sources]
        from .calculations import table_values
        preview = table_values(validated) if skill.id == "spreadsheet" else None
        generation = (
            result.generation_metadata(validator_result="passed")
            if result.prompt_sha256 else None
        )
        await asyncio.to_thread(self.repo.save_step, task["id"], "draft", {
            "draft": validated.model_dump(), "sources": manifest, "preview": preview,
            "research": research["metadata"] if research else None,
            "memory_provenance": memory["provenance"],
            "handoff_provenance": handoff["provenance"],
            "generation": generation,
        })

    async def export(self, task):
        saved = await asyncio.to_thread(self.repo.step, task["id"], "draft")
        if saved is None:
            raise CoworkerError("checkpoint_missing", "The draft could not be recovered. Please create a new task.")
        skill = task_skill_for_version(task["workflow_version"])
        options = {} if skill.id == "report_email" else {"skill_id": skill.id}
        parsed_draft = parse_draft(skill.id, saved["draft"])
        outputs = await asyncio.to_thread(self.renderer, parsed_draft, saved["sources"], **options)
        if skill.id in {"research", "report_email"}:
            try:
                validate_day6_exports(skill.id, parsed_draft, outputs, expected_sources=saved["sources"])
            except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                raise CoworkerError(
                    "export_invalid",
                    "A native research or report artifact failed format, MIME, heading, or language validation. Please retry.",
                    422,
                ) from None
        manifest = []
        attempted_keys = []
        checkpoint_write_started = False
        try:
            for filename, content_type, body in outputs:
                await asyncio.to_thread(self.repo.worker_task, task["id"])
                if not body or len(body) > 16 * 1024 * 1024:
                    raise CoworkerError("export_limit", "The generated document exceeded the export limit.")
                digest = hashlib.sha256(body).hexdigest()
                key = f'{task["owner_id"]}/outputs/{task["id"]}/{digest}/{filename}'
                # Record the key before PUT: an object store can persist the bytes
                # and then lose its response, leaving the caller uncertain.
                attempted_keys.append(key)
                await asyncio.to_thread(self.container.storage.put, key, body, content_type)
                manifest.append({"filename": filename, "content_type": content_type, "object_key": key,
                                 "byte_size": len(body), "sha256": digest})
            # Once the checkpoint write starts, a lost DB response can mean the
            # manifest committed. Preserve its objects rather than risk deleting
            # data now referenced by durable state.
            checkpoint_write_started = True
            await asyncio.to_thread(self.repo.save_step, task["id"], "export", {"artifacts": manifest})
        except BaseException:
            if not checkpoint_write_started:
                # Before checkpoint submission these objects are unpublished.
                # Best-effort cleanup includes ambiguous PUTs; cleanup failure
                # must never turn the original export failure into success.
                for key in reversed(attempted_keys):
                    try:
                        await asyncio.shield(asyncio.to_thread(self.container.storage.delete, key))
                    except BaseException:
                        pass
            # If checkpoint submission started, its commit outcome is unknown.
            # Leave objects for safe retry/reconciliation or later orphan cleanup.
            raise

    async def complete(self, task):
        saved = await asyncio.to_thread(self.repo.step, task["id"], "export")
        draft = await asyncio.to_thread(self.repo.step, task["id"], "draft")
        if saved is None or draft is None:
            raise CoworkerError("checkpoint_missing", "The downloads could not be recovered. Please create a new task.")
        # A persisted export step is not proof of a complete deliverable: test
        # renderers and interrupted workers can checkpoint partial file sets.
        # Keep recovery checkpoints intact, but never publish them as complete.
        skill = task_skill_for_version(task["workflow_version"])
        artifacts = saved.get("artifacts")
        if (not isinstance(artifacts, list) or len(artifacts) != 4 or
                {item.get("filename") for item in artifacts if isinstance(item, dict)} != artifact_filenames(skill.id)):
            raise CoworkerError("export_invalid", "The generated files were incomplete. Please retry.")
        try:
            validated = parse_draft(skill.id, draft["draft"])
            known_sources = {item["id"] for item in draft["sources"]}
            if not source_references(validated).issubset(known_sources):
                raise ValueError("Unrecognized source reference")
            if task["output_language"] != "auto" and validated.output_language.lower() != task["output_language"].lower():
                raise ValueError("Wrong output language")
        except (ValueError, KeyError, TypeError, AttributeError):
            raise CoworkerError("artifact_invalid", "The generated draft could not be verified. Please retry.") from None
        verified_outputs = []
        for artifact in artifacts:
            # The key is server-owned, owner/task bound and content-addressed.
            # Recheck it before completion, not just on upload.
            expected_key = (f'{task["owner_id"]}/outputs/{task["id"]}/'
                            f'{artifact["sha256"]}/{artifact["filename"]}')
            if (artifact.get("object_key") != expected_key or
                    not isinstance(artifact.get("byte_size"), int) or
                    artifact["byte_size"] <= 0 or artifact["byte_size"] > 16 * 1024 * 1024):
                raise CoworkerError("artifact_invalid", "A generated download could not be verified. Please retry.")
            body = await asyncio.to_thread(self.container.storage.get, artifact["object_key"], artifact["byte_size"])
            if len(body) != artifact["byte_size"] or hashlib.sha256(body).hexdigest() != artifact["sha256"]:
                raise CoworkerError("artifact_invalid", "A generated download could not be verified. Please retry.")
            verified_outputs.append((artifact.get("filename"), artifact.get("content_type"), body))
        if skill.id in {"research", "report_email"}:
            try:
                validate_day6_exports(skill.id, validated, verified_outputs, expected_sources=draft["sources"])
            except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                raise CoworkerError(
                    "artifact_invalid",
                    "A stored research or report artifact failed readback format, MIME, heading, or language validation.",
                    409,
                ) from None
        await asyncio.to_thread(self.repo.complete, task["id"], artifacts, bool(validated.missing_information))

    async def run_for_test(self, task_id):
        """Same business steps for deterministic tests; never an HTTP background job."""
        try:
            for phase in PHASE_MESSAGES:
                if phase == "research" and (await asyncio.to_thread(self.repo.worker_task, task_id, False))["skill_id"] != "research":
                    continue
                await self.phase(task_id, phase)
        except CoworkerError as error:
            await asyncio.to_thread(self.repo.fail, task_id, error.code, error.message)
            raise
