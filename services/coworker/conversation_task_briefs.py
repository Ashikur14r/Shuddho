"""Bounded task proposal and owner-scoped validation of reviewed conversation work."""
from __future__ import annotations
import hashlib
import json
import re
from uuid import UUID, uuid4
from sqlalchemy import select
from pydantic import ValidationError
from .agent_planning_model import (
    TASK_BRIEF_MAX_CONTEXT_BYTES,
    TASK_BRIEF_MAX_OUTPUT_TOKENS,
    TASK_BRIEF_MAX_SOURCE_IDS,
    DeepSeekAgentPlanner,
    PlannerFailure,
    task_brief_body,
    task_brief_messages,
)
from .context_policy import filter_sensitive
from .conversation_context import revalidate_selected_sources, require_current_selected_sources
from .errors import CoworkerError
from .memory_repository import require_current_memory_pins
from .models import Conversation, ConversationMessage, Project, ProjectResource, Workspace
from .provider_capacity import acquire_provider_lease, settle_provider_lease
from .repository import not_found
from .task_brief_schemas import (
    MAX_REVIEWED_TASK_BRIEF_BYTES,
    MAX_RELEVANT_MESSAGE_IDS,
    MemoryPin,
    TaskBrief,
    TaskBriefMemorySelection,
    TaskBriefSnapshotTooLarge,
    canonical_brief_data,
    canonical_brief_digest,
)

_SECOND = re.compile(r"\b(?:second|2nd)\s+(?:option|structure|one)\b", re.I)
_OPTION_TWO = re.compile(r"(?:\b(?:option|structure)\s*(?:2|two|second)\b|(?:^|\n)\s*2[.)])", re.I)
_TWO_PAGE = re.compile(r"\b(?:two[- ]page|2[- ]page|two pages|2 pages)\b", re.I)
_BRITISH = re.compile(r"\b(?:british english|uk english)\b", re.I)
_PAGE_CONTEXT = re.compile(r"\b(?:pages?|length|longer|shorter)\b|পৃষ্ঠা|পাতা|দৈর্ঘ্য", re.I)
_LANGUAGE_CONTEXT = re.compile(
    r"\b(?:english|language|bangla|bengali|spelling|dialect|locale|american|british)\b|বাংলা|ইংরেজি|ভাষা|বানান", re.I)
_REVISED_CONSTRAINT = re.compile(
    r"\b(?:no|not|without|ignore|drop|remove|forget|cancel|replace|instead|change|revise|adjust|switch|actually)\b"
    r"|\bmake\s+(?:it|that|this|them)\b|বাদ|নয়|নয়|পরিবর্তে", re.I)
_RESET_CONSTRAINTS = re.compile(
    r"\b(?:start (?:over|afresh)|(?:ignore|forget|discard|drop|remove|cancel|replace)\b"
    r"[^.\n;]{0,80}\b(?:all|previous|earlier|prior|above))\b|(?:আগের|পূর্বের)[^।\n]{0,60}(?:বাদ|বাতিল)", re.I)


def _retain_preference(history, context_pattern, preference_pattern):
    """Only repair an unambiguous preference in its latest user-authored turn.

    This is a conservative fallback, not a natural-language parser: if a later
    turn revisits that requirement, the model and explicit review must resolve
    it. Assistant suggestions must never become user constraints.
    """
    for turn in reversed(history):
        text = turn["text"]
        # A later correction can refer back without spelling out its category
        # ("make it four instead"). Leave those references for the model/review
        # rather than resurrecting any older deterministic preference.
        if _RESET_CONSTRAINTS.search(text) or _REVISED_CONSTRAINT.search(text):
            return False
        mentions = list(context_pattern.finditer(text))
        if mentions:
            preferences = list(preference_pattern.finditer(text))
            # A competing requirement in the same turn also supersedes an
            # earlier phrase. Ambiguous prose belongs in the explicit review,
            # not an automatically restored constraint.
            return bool(preferences) and all(
                any(preference.start() <= mention.start() and mention.end() <= preference.end()
                    for preference in preferences) for mention in mentions)
    return False

def offer_task_brief_sources(db, owner, history, known):
    """Offer only current, previously selected pins and bounded artifact labels."""
    recent_ids = [source_id for turn in reversed(history) for source_id in turn["source_ids"]]
    candidates = list(dict.fromkeys([*recent_ids, *reversed(known)]))[:TASK_BRIEF_MAX_SOURCE_IDS]
    latest_ids = set(history[-1]["source_ids"]) if history else set()
    offered = []
    labels = {}
    for source_id in candidates:
        pin = known.get(source_id)
        result = revalidate_selected_sources(db, owner, [pin]) if pin is not None else {"active": [], "invalidated": [{}]}
        if result["invalidated"] or len(result["active"]) != 1:
            if source_id in latest_ids:
                raise CoworkerError("context_sources_changed", "A selected source is unavailable or changed. Reselect it before reviewing.", 409)
            continue
        offered.append(source_id)
        current = result["active"][0]
        if current["resource_type"] == "artifact":
            label, _ = filter_sensitive(current["filename"])
            labels[source_id] = label[:160]
    permitted = set(offered)
    for turn in history:
        turn["source_ids"] = [source_id for source_id in turn["source_ids"] if source_id in permitted]
    if labels:
        history[-1]["artifact_source_labels"] = labels
    return offered


class ConversationTaskBriefService:
    def __init__(self, sessions, settings, planner=None):
        self.sessions, self.settings = sessions, settings
        self.model = planner if planner is not None else DeepSeekAgentPlanner(settings)

    @staticmethod
    def _checked(db, owner, conversation_id, message_id, expected_sequence, *,
                 allow_historical_replay: bool = False):
        conversation = db.scalar(select(Conversation).where(
            Conversation.id == conversation_id, Conversation.owner_id == owner,
            Conversation.deleted.is_(False)))
        message = db.scalar(select(ConversationMessage).where(
            ConversationMessage.id == message_id,
            ConversationMessage.conversation_id == conversation_id,
            ConversationMessage.owner_id == owner))
        if conversation is None or message is None:
            raise not_found()
        head_sequence = conversation.message_sequence
        if (message.sequence != expected_sequence or head_sequence < expected_sequence
                or (head_sequence != expected_sequence and not allow_historical_replay)):
            raise CoworkerError("conversation_revision_conflict",
                                "Conversation changed; review its latest messages.", 409)
        return message

    @staticmethod
    def _history(db, owner, conversation_id, sequence):
        rows = list(db.scalars(select(ConversationMessage).where(
            ConversationMessage.owner_id == owner,
            ConversationMessage.conversation_id == conversation_id,
            ConversationMessage.sequence <= sequence).order_by(ConversationMessage.sequence)))
        known = {}
        for row in rows:
            for pin in row.selected_sources or []:
                if isinstance(pin, dict) and isinstance(pin.get("resource_id"), str):
                    known[pin["resource_id"]] = pin
        history = []
        for row in rows[-MAX_RELEVANT_MESSAGE_IDS:]:
            turn = {"message_id": row.id, "sequence": row.sequence, "text": row.text,
                    "source_ids": [pin["resource_id"] for pin in (row.selected_sources or [])
                                   if isinstance(pin, dict) and "resource_id" in pin]}
            reply = row.assistant_reply
            if (isinstance(reply, dict) and reply.get("state") == "completed"
                    and isinstance(reply.get("text"), str) and reply["text"].strip()
                    and not row.selected_sources and not reply.get("sources")):
                # Same boundary as ordinary chat: historical grounded replies
                # may contain revoked private excerpts. Only an ungrounded,
                # completed reply is reusable proposal context. The reviewed
                # resolved brief, not this model text, is admitted to the worker.
                turn["assistant_reply"] = reply["text"]
            history.append(turn)
        return history, known

    @staticmethod
    def _message_refs(db, owner, conversation_id, sequence, brief):
        if brief.relevant_message_ids is None:
            return None
        ids = [str(identifier) for identifier in brief.relevant_message_ids]
        if len(ids) > MAX_RELEVANT_MESSAGE_IDS or len(set(ids)) != len(ids):
            raise CoworkerError("task_brief_message_invalid", "Review the selected conversation messages.", 409)
        if not ids:
            return []
        rows = db.scalars(select(ConversationMessage).where(
            ConversationMessage.owner_id == owner,
            ConversationMessage.conversation_id == conversation_id,
            ConversationMessage.sequence <= sequence,
            ConversationMessage.sequence >= 1,
            ConversationMessage.id.in_(ids),
        )).all()
        by_id = {row.id: row for row in rows}
        if set(by_id) != set(ids):
            raise CoworkerError("task_brief_message_invalid", "Review the selected conversation messages.", 409)
        return [
            {"message_id": identifier, "sequence": by_id[identifier].sequence,
             "text_sha256": hashlib.sha256(by_id[identifier].text.encode("utf-8")).hexdigest()}
            for identifier in ids
        ]

    @staticmethod
    def _project(db, settings, owner, conversation_id, project_id):
        if project_id is None:
            return {}
        if not settings.projects_enabled:
            raise CoworkerError("projects_unavailable", "Project context unavailable.", 409)
        project = db.scalar(select(Project).where(
            Project.id == project_id, Project.owner_id == owner, Project.deleted.is_(False)))
        link = db.scalar(select(ProjectResource.project_id).where(
            ProjectResource.project_id == project_id, ProjectResource.owner_id == owner,
            ProjectResource.resource_type == "conversation", ProjectResource.resource_id == conversation_id))
        if project is None or link is None:
            raise not_found()
        return {"project_id": project.id, "name": project.name,
                "revision": project.revision, "instructions": project.description or ""}

    @classmethod
    def validate_in_session(cls, db, settings, owner, conversation_id, message_id,
                            expected_sequence, brief: TaskBrief, project_id=None, *,
                            allow_historical_replay: bool = False,
                            memory_pins: list[dict] | None = None):
        if not settings.conversations_enabled:
            raise CoworkerError("conversations_unavailable", "Conversations not enabled.", 409)
        cls._checked(db, owner, conversation_id, message_id, expected_sequence,
                     allow_historical_replay=allow_historical_replay)
        refs = cls._message_refs(db, owner, conversation_id, expected_sequence, brief)
        _, known = cls._history(db, owner, conversation_id, expected_sequence)
        source_ids = [str(value) for value in brief.source_ids]
        if any(identifier not in known for identifier in source_ids):
            raise CoworkerError("task_brief_source_invalid",
                                "Source was not selected in this conversation.", 409)
        pins = require_current_selected_sources(db, owner, [known[s] for s in source_ids])
        project = cls._project(db, settings, owner, conversation_id, project_id)
        # Previously admitted runs keep their original digest and replay contract.
        max_bytes = min(MAX_REVIEWED_TASK_BRIEF_BYTES, settings.max_agent_context_bytes)
        try:
            digest = canonical_brief_digest(
                brief, pins, project, owner_id=owner, conversation_id=conversation_id,
                message_id=message_id, sequence=expected_sequence, memory_pins=memory_pins,
                max_bytes=None if allow_historical_replay else max_bytes,
                relevant_message_refs=refs,
            )
        except TaskBriefSnapshotTooLarge:
            raise CoworkerError(
                "task_brief_snapshot_too_large",
                f"The reviewed task brief exceeds {max_bytes} UTF-8 bytes. Shorten the brief or select less context.",
                422,
            ) from None
        result = {"brief": canonical_brief_data(brief), "selected_sources": pins,
                  "project_context": project, "canonical_digest": digest, "memory_pins": memory_pins or []}
        if refs is not None:
            result["relevant_message_refs"] = refs
        return result

    def validate(self, owner, conversation_id, message_id, *, expected_sequence, brief, project_id=None,
                 memory_pins: list[MemoryPin] | None = None):
        selection = (None if memory_pins is None else
                     TaskBriefMemorySelection(memory_pins=memory_pins).model_dump(mode="json")["memory_pins"])
        with self.sessions() as db:
            result = self.validate_in_session(db, self.settings, owner, conversation_id,
                     message_id, expected_sequence, brief, project_id, memory_pins=selection)
            if selection:
                workspace_id = db.scalar(select(Workspace.id).where(Workspace.owner_id == owner))
                if workspace_id is None:
                    raise not_found()
                require_current_memory_pins(db, owner, workspace_id, selection, self.settings)
        return {"state": "ready", **result}

    async def propose(self, owner, conversation_id, message_id, *, expected_sequence, project_id=None,
                      reference_message_id=None):
        if not self.settings.conversations_enabled or not self.settings.agent_runtime_enabled:
            raise CoworkerError("conversation_dispatch_unavailable", "Task preview is disabled.", 409)
        with self.sessions() as db:
            self._checked(db, owner, conversation_id, message_id, expected_sequence)
            history, known = self._history(db, owner, conversation_id, expected_sequence)
            self._project(db, self.settings, owner, conversation_id, project_id)
            if reference_message_id is not None:
                # Scope the hint to a completed answer already in the authorized
                # context. Do not rehydrate old private file excerpts.
                referenced = next((turn for turn in history if turn["message_id"] == reference_message_id), None)
                row = db.get(ConversationMessage, reference_message_id) if referenced else None
                if row is None or not isinstance(row.assistant_reply, dict) or row.assistant_reply.get("state") != "completed":
                    return {"state": "needs_input", "question": "Which details should this task use? Restate them in your next message.",
                            "brief": None, "canonical_digest": None}
                referenced["referenced_answer"] = True
            source_ids = offer_task_brief_sources(db, owner, history, known)
        body = task_brief_body(history, source_ids)
        while len(history) > 1 and len(body.encode("utf-8")) > TASK_BRIEF_MAX_CONTEXT_BYTES:
            history.pop(0)
            body = task_brief_body(history, source_ids)
        if len(body.encode("utf-8")) > TASK_BRIEF_MAX_CONTEXT_BYTES:
            raise CoworkerError(
                "task_brief_context_limit",
                "The latest conversation turn is too long for a task brief. Shorten it before reviewing.",
                422,
            )
        if reference_message_id and not any(turn.get("referenced_answer") for turn in history):
            return {"state": "needs_input", "question": "The earlier answer no longer fits. Which details should I use?",
                    "brief": None, "canonical_digest": None}
        if history and _SECOND.search(history[-1]["text"]):
            prior_options = "\n".join(
                item["text"] + "\n" + item.get("assistant_reply", "") for item in history[:-1])
            if not _OPTION_TWO.search(prior_options):
                return {"state": "needs_input", "question": "Which second option or structure do you mean?",
                        "brief": None, "canonical_digest": None}
        lease_id = str(uuid4())
        # Use the same conservative UTF-8 reservation as conversation replies.
        reserved = (len(json.dumps(task_brief_messages(body), ensure_ascii=False).encode("utf-8"))
                    + min(TASK_BRIEF_MAX_OUTPUT_TOKENS, self.settings.agent_planner_max_output_tokens)
                    + 512)
        with self.sessions.begin() as db:
            acquire_provider_lease(db, self.settings, owner_id=owner, kind="planner",
                                   resource_id=lease_id, sequence=1, reserved_tokens=reserved)
        tokens = None
        try:
            proposal, tokens = await self.model.propose_task_brief(history, source_ids)
        except PlannerFailure as error:
            tokens = error.total_tokens
            raise
        finally:
            with self.sessions.begin() as db:
                settle_provider_lease(db, kind="planner", resource_id=lease_id,
                                      sequence=1, actual_tokens=tokens)
        if proposal.state == "needs_input":
            return {"state": "needs_input", "question": proposal.question,
                    "brief": None, "canonical_digest": None}
        brief = proposal.brief
        if any(str(source_id) not in source_ids for source_id in brief.source_ids):
            raise CoworkerError("task_brief_source_invalid", "Source was not offered to the task brief planner.", 409)
        offered_message_ids = [turn["message_id"] for turn in history]
        if brief.relevant_message_ids is not None and any(
            str(identifier) not in offered_message_ids for identifier in brief.relevant_message_ids
        ):
            raise CoworkerError("task_brief_message_invalid", "Message was not offered to the task brief planner.", 409)
        # Bind all actual proposal turns, including earlier constraints that
        # trusted code may retain even when the model omits them.
        brief = brief.model_copy(update={"relevant_message_ids": [UUID(identifier) for identifier in offered_message_ids]})
        constraints = list(brief.constraints)
        if (_retain_preference(history, _PAGE_CONTEXT, _TWO_PAGE)
                and not any(_PAGE_CONTEXT.search(item) for item in constraints)):
            constraints.append("Maximum two pages")
        if (_retain_preference(history, _LANGUAGE_CONTEXT, _BRITISH)
                and brief.output_language.lower() in {"auto", "en", "en-gb"}
                and not any(_LANGUAGE_CONTEXT.search(item) for item in constraints)):
            constraints.append("Use British English")
        if constraints != brief.constraints:
            brief = brief.model_copy(update={"constraints": constraints})
        try:
            brief = TaskBrief.model_validate(brief.model_dump(mode="json"))
        except ValidationError as error:
            if all(item["loc"] == ("constraints",) and item["type"] == "too_long"
                   for item in error.errors(include_input=False)):
                return {"state": "needs_input",
                        "question": "Retaining your earlier requirements would exceed the task brief constraint limit. Which constraints should be combined or removed?",
                        "brief": None, "canonical_digest": None}
            raise
        return {**self.validate(owner, conversation_id, message_id,
                 expected_sequence=expected_sequence, brief=brief, project_id=project_id), "question": None}
