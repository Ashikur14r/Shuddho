from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Callable
from contextlib import nullcontext
from datetime import timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from .agent_limits import AGENT_MAX_TOOL_STEPS
from .code_proposal_schemas import CodeComputeLimits, CodeInputVersion, CodeProposalEnvelope, CodeProposalHumanDecision, canonicalize_transport_code_proposal, verify_reviewed_code_identity
from .browser_sources import BROWSER_SOURCE_MEDIA_TYPE, browser_source_identity
from .agent_schemas import AgentActionProposal, AgentPlanStep, AgentRunCreate, AgentV3Decision, action_proposal_hash
from .agent_tools import available_tools, tool
from .approval_boundary import assert_inert_proposal_payload
from .config import Settings
from .conversation_context import require_admitted_conversation_run_sources
from .errors import CoworkerError
from .models import Account, ActionProposal, AgentCodeProposal, AgentCodeReview, AgentCheckpoint, AgentDecision, AgentEvent, AgentOutbox, AgentRun, AgentStep, Artifact, AuditEvent, Automation, AutomationOccurrence, BrowserCommand, BrowserSession, Connection, ConnectorReadGrant, ConnectorSnapshot, DailyUsage, Document, DocumentVersion, ExternalAction, ModelAttempt, PersonalGoal, SandboxExecution, SandboxSession, Step, Task, ToolInvocation, ToolReceipt, Workspace, utcnow
from .project_scope import require_admitted_briefing_sources, validate_project_document_scope
from .task_brief_schemas import MEMORY_BOUND_BRIEF_VERSION, TaskBrief
from .repository import aware, iso, not_found
from .reviewed_skill_registry import WORKER_HEARTBEAT_TTL_SECONDS
from .worker_claims import add_worker_claim, lock_running_worker
from .provider_capacity import acquire_provider_lease, release_provider_lease, settle_provider_lease

ACTIVE_RUN_STATES = {"queued", "planning", "running", "awaiting_approval"}
AGENT_TERMINAL_STATES = {"completed", "failed", "cancelled", "needs_input", "blocked"}


def _settle_agent_browser_session(db, owner: str, session_id: str, *, completed: bool, nowait: bool = False) -> None:
    """Atomically release one-use broker sessions with the owning Agent ledger."""
    session = db.scalar(select(BrowserSession).where(
        BrowserSession.id == session_id,
        BrowserSession.owner_id == owner,
        BrowserSession.idempotency_key.like("agent:%"),
    ).with_for_update(nowait=nowait))
    if (
        session is None
        or session.state in {"cancelled", "completed", "expired", "failed"}
        or session.cancel_requested
        or (completed and aware(session.expires_at) <= utcnow())
    ):
        if completed:
            raise CoworkerError(
                "browser_session_closed",
                "The supervised browser session was revoked before its receipt could settle.",
                409,
            )
        return
    now = utcnow()
    session.state = "completed" if completed else "cancelled"
    session.cancel_requested = not completed
    session.takeover_required = False
    session.takeover_reason = None
    session.worker_session_ref = None
    session.takeover_worker_ref = None
    session.takeover_worker_lease_until = None
    session.storage_state_sealed = None
    session.storage_state_version = 0
    session.storage_state_updated_at = None
    session.takeover_frame_sealed = None
    session.takeover_frame_version = 0
    session.takeover_frame_content_type = None
    session.takeover_frame_byte_size = None
    session.takeover_frame_sha256 = None
    session.takeover_frame_updated_at = None
    session.updated_at = now
    for cmd in db.scalars(select(BrowserCommand).where(
        BrowserCommand.session_id == session.id,
        BrowserCommand.owner_id == owner,
    ).with_for_update(nowait=nowait)):
        # Captured source bytes are transient. Once the Agent receipt settles,
        # scrub the sealed body from the browser ledger in the same transaction.
        if "agent_page_text_sealed" in (cmd.result or {}):
            cmd.result = {
                key: value for key, value in cmd.result.items()
                if key != "agent_page_text_sealed"
            }
        if cmd.state not in {"prepared", "running"}:
            continue
        cmd.state = "cancelled"
        cmd.error_code = "session_cancelled"
        cmd.finished_at = now
        cmd.lease_until = None
        cmd.claimed_by = None
    db.add(AuditEvent(
        id=str(uuid4()), owner_id=owner, resource_id=session.id,
        action="browser_agent_read.completed" if completed else "browser_agent_read.cancelled",
    ))


class AgentRepository:
    """Owned durable ledger for agent runs.

    This foundation release persists goals and execution records but deliberately
    does not start an autonomous planner. Later runtimes must write through this
    ledger and the server-owned tool registry.
    """

    def __init__(self, sessions, settings: Settings):
        self.sessions = sessions
        self.settings = settings

    def _code_proposal_inputs(self, db, run: AgentRun, proposal: CodeProposalEnvelope) -> tuple[CodeInputVersion, ...]:
        """Rebuild every claimed input from live owner/run-scoped DB records."""
        references = proposal.input_versions
        expected = set(run.input_versions or ())
        supplied = {str(item.version_id) for item in references}
        if len(references) != len(expected) or supplied != expected:
            raise CoworkerError(
                "code_input_revoked",
                "The proposal input versions no longer match the selected run sources.",
                409,
            )
        verified: list[CodeInputVersion] = []
        for item in references:
            record = db.execute(
                select(DocumentVersion, Document).join(
                    Document, Document.id == DocumentVersion.document_id,
                ).where(
                    DocumentVersion.id == str(item.version_id),
                    DocumentVersion.owner_id == run.owner_id,
                    Document.owner_id == run.owner_id,
                    Document.deleted.is_(False),
                )
            ).first()
            if record is None:
                raise CoworkerError(
                    "code_input_revoked", "The proposal input is no longer available.", 409,
                )
            version, document = record
            if (
                version.state != "uploaded"
                or version.expires_at is None
                or aware(version.expires_at) <= utcnow()
                or str(document.id) != str(item.document_id)
                or version.sha256 != item.source_sha256
            ):
                raise CoworkerError(
                    "code_input_revoked", "An exact proposal input was changed or revoked.", 409,
                )
            verified.append(CodeInputVersion(
                owner_id=run.owner_id,
                document_id=UUID(document.id),
                version_id=UUID(version.id),
                source_sha256=version.sha256,
            ))
        return tuple(verified)

    def _verify_code_proposal(self, db, run: AgentRun, proposal: CodeProposalEnvelope, digest: str) -> None:
        if not (
            self.settings.agent_runtime_v3_enabled
            and self.settings.agent_sandbox_tool_enabled
            and self.settings.code_execution_enabled
        ):
            raise CoworkerError("code_proposals_disabled", "Code proposals are not enabled.", 409)
        if run.runtime_version != 3 or run.cancel_requested or run.state not in ACTIVE_RUN_STATES:
            raise CoworkerError("code_run_closed", "This Agent run cannot accept code proposals.", 409)
        # Creation, replay and reads consume the original conversation scope,
        # just like worker/context entry. Live version rows alone cannot prove
        # the source hash/version and message/run link admitted by the owner.
        require_admitted_conversation_run_sources(db, run)
        # The first proposal envelope only binds owned document versions.
        # Decline runs with other private/permissioned inputs rather than
        # silently treating memory or connector context as reviewed code data.
        if (
            run.memory_namespaces
            or run.connector_read_grant_ids
            or run.connector_snapshot_ids
            or run.action_ids
        ):
            raise CoworkerError(
                "code_context_unbound",
                "This code proposal cannot bind every selected context source.",
                409,
            )
        current_inputs = self._code_proposal_inputs(db, run, proposal)
        verify_reviewed_code_identity(
            proposal,
            digest,
            owner_id=run.owner_id,
            run_id=UUID(run.id),
            input_versions=current_inputs,
            maximum_limits=CodeComputeLimits(
                cpu_seconds=self.settings.sandbox_cpu_seconds,
                wall_seconds=self.settings.sandbox_wall_seconds,
                memory_mb=self.settings.sandbox_memory_mb,
                disk_mb=self.settings.sandbox_disk_mb,
                stdout_bytes=self.settings.sandbox_max_output_bytes,
            ),
            now=utcnow(),
        )

    @staticmethod
    def _code_proposal_dto(row: AgentCodeProposal) -> dict:
        return {
            "id": row.id,
            "run_id": row.run_id,
            "state": row.state,
            "review_sha256": row.review_sha256,
            "proposal": dict(row.snapshot),
            "created_at": iso(row.created_at),
            "expires_at": iso(row.expires_at),
            "approval_granted": False,
            "code_executed": False,
        }

    def prepare_code_proposal(
        self, owner: str, run_id: str, proposal: CodeProposalEnvelope, request_key: str,
    ) -> tuple[dict, bool]:
        """Persist an exact review snapshot only; no approval or sandbox claim."""
        if proposal.owner_id != owner or str(proposal.run_id) != run_id:
            raise not_found()
        proposal = canonicalize_transport_code_proposal(proposal)
        digest = proposal.review_sha256()
        with self.sessions.begin() as db:
            run = self._run(db, owner, run_id, lock=True)
            self._verify_code_proposal(db, run, proposal, digest)
            previous = db.scalar(select(AgentCodeProposal).where(
                AgentCodeProposal.run_id == run.id,
                AgentCodeProposal.owner_id == owner,
                AgentCodeProposal.idempotency_key == request_key,
            ))
            if previous is not None:
                if previous.review_sha256 != digest:
                    raise CoworkerError(
                        "idempotency_conflict", "This code proposal key belongs to different source.", 409,
                    )
                if previous.state != "unreviewed":
                    raise CoworkerError(
                        "code_proposal_revoked", "This code proposal is no longer available.", 409,
                    )
                try:
                    saved = canonicalize_transport_code_proposal(
                        CodeProposalEnvelope.model_validate(previous.snapshot)
                    )
                    saved_digest = saved.review_sha256()
                except Exception:
                    raise CoworkerError(
                        "code_proposal_invalid", "Stored code proposal integrity failed.", 409,
                    ) from None
                if (
                    saved_digest != digest
                    or previous.state != "unreviewed"
                    or aware(previous.created_at) != saved.created_at
                    or aware(previous.expires_at) != saved.expires_at
                ):
                    raise CoworkerError(
                        "code_proposal_changed", "Stored proposal identity is invalid.", 409,
                    )
                return self._code_proposal_dto(previous), False
            # Cap retained private code snapshots per bounded run. The run
            # row is locked above, so concurrent submissions cannot evade it.
            count = db.scalar(select(func.count()).select_from(AgentCodeProposal).where(
                AgentCodeProposal.run_id == run.id,
                AgentCodeProposal.owner_id == owner,
            )) or 0
            if count >= 8:
                raise CoworkerError(
                    "code_proposal_limit",
                    "This Agent run already has the maximum review proposals.",
                    429,
                )
            row = AgentCodeProposal(
                id=str(uuid4()),
                run_id=run.id,
                owner_id=owner,
                idempotency_key=request_key,
                review_sha256=digest,
                snapshot=proposal.model_dump(mode="json"),
                state="unreviewed",
                created_at=proposal.created_at,
                expires_at=proposal.expires_at,
            )
            db.add(row)
            self._audit(db, owner, row.id, "agent.code_proposal.prepared")
            db.flush()
            return self._code_proposal_dto(row), True

    def preflight_model_code_proposal(
        self, owner: str, run_id: str, request_key: str,
    ) -> dict:
        """Verify live run scope before a metered code-generation provider call."""
        if not (
            self.settings.model_code_proposals_enabled
            and self.settings.agent_runtime_v3_enabled
            and self.settings.agent_sandbox_tool_enabled
            and self.settings.code_execution_enabled
        ):
            raise CoworkerError(
                "model_code_proposals_disabled",
                "Model code proposals are unavailable for this workspace.", 503,
            )
        with self.sessions.begin() as db:
            run = self._run(db, owner, run_id, lock=True)
            if run.runtime_version != 3 or run.cancel_requested or run.state not in ACTIVE_RUN_STATES:
                raise CoworkerError("code_run_closed", "This run cannot accept model code.", 409)
            self._assert_within_deadline(run)
            require_admitted_conversation_run_sources(db, run)
            if (
                run.input_versions or run.memory_namespaces or run.action_ids
                or run.connector_read_grant_ids or run.connector_snapshot_ids
            ):
                raise CoworkerError(
                    "code_context_unbound",
                    "Model code cannot access selected private or connected run context.", 409,
                )
            existing = db.scalar(select(AgentCodeProposal).where(
                AgentCodeProposal.run_id == run.id,
                AgentCodeProposal.owner_id == owner,
                AgentCodeProposal.idempotency_key == "model-v1:" + request_key,
            ))
            if existing is not None:
                if existing.state != "unreviewed" or aware(existing.expires_at) <= utcnow():
                    raise CoworkerError(
                        "code_proposal_revoked", "This model proposal is no longer reviewable.", 409,
                    )
                self._verify_persisted_code_review_source(db, run, existing)
                return {"existing": self._code_proposal_dto(existing)}
            return {"existing": None, "goal": run.goal, "deadline_at": iso(run.deadline_at)}

    def list_reviewable_code_proposals(self, owner: str, run_id: str) -> dict:
        """Discover only currently authorized owned code for explicit inspection.

        The list deliberately never contains source bytes. Each item is
        rechecked against the exact live document/message scope before even
        its review hash is returned. Deleted, expired, closed, revoked and
        tampered proposals stay undiscoverable.
        """
        with self.sessions() as db:
            run = self._run(db, owner, run_id)
            proposals = db.scalars(select(AgentCodeProposal).where(
                AgentCodeProposal.owner_id == owner,
                AgentCodeProposal.run_id == run.id,
                AgentCodeProposal.state == "unreviewed",
                AgentCodeProposal.expires_at > utcnow(),
            ).order_by(AgentCodeProposal.created_at.desc(), AgentCodeProposal.id)
                .limit(8)).all()
            reviewable: list[dict] = []
            for row in proposals:
                try:
                    self._verify_persisted_code_review_source(db, run, row)
                except CoworkerError:
                    # Do not show stale metadata when scope was withdrawn.
                    continue
                entry = {
                    "id": row.id,
                    "run_id": row.run_id,
                    "review_sha256": row.review_sha256,
                    "created_at": iso(row.created_at),
                    "expires_at": iso(row.expires_at),
                    "state": row.state,
                    "execution_authorized": False,
                    "code_executed": False,
                }
                review = db.get(AgentCodeReview, row.id)
                if review is not None:
                    entry["human_review"] = self._human_review_dto(review)
                reviewable.append(entry)
            return {"proposals": reviewable, "execution_authorized": False,
                    "generation_enabled": self.settings.model_code_proposals_enabled}

    def get_code_proposal(self, owner: str, run_id: str, proposal_id: str) -> dict:
        """Never return proposal code after an input revocation or expiry."""
        with self.sessions() as db:
            run = self._run(db, owner, run_id)
            row = db.scalar(select(AgentCodeProposal).where(
                AgentCodeProposal.id == proposal_id,
                AgentCodeProposal.run_id == run.id,
                AgentCodeProposal.owner_id == owner,
            ))
            if row is None:
                raise not_found()
            if row.state in {"revoked", "expired"}:
                raise CoworkerError(
                    "code_proposal_revoked" if row.state == "revoked" else "code_proposal_expired",
                    "This code proposal is no longer available.", 409,
                )
            try:
                proposal = canonicalize_transport_code_proposal(
                    CodeProposalEnvelope.model_validate(row.snapshot)
                )
                digest = proposal.review_sha256()
            except Exception:
                raise CoworkerError("code_proposal_invalid", "Stored code proposal integrity failed.", 409) from None
            if (
                digest != row.review_sha256
                or row.state != "unreviewed"
                or aware(row.created_at) != proposal.created_at
                or aware(row.expires_at) != proposal.expires_at
            ):
                raise CoworkerError("code_proposal_changed", "Stored proposal identity is invalid.", 409)
            self._verify_code_proposal(db, run, proposal, digest)
            result = self._code_proposal_dto(row)
            review = db.get(AgentCodeReview, row.id)
            if review is not None:
                result["human_review"] = self._human_review_dto(review)
            return result

    @staticmethod
    def _human_review_dto(review: AgentCodeReview) -> dict:
        return {
            "proposal_id": review.proposal_id,
            "review_sha256": review.review_sha256,
            "decision": review.decision,
            "decided_at": iso(review.decided_at),
            "expires_at": iso(review.expires_at),
            "revoked": review.revoked_at is not None,
            "expired": aware(review.expires_at) <= utcnow(),
            # Human review is data until the sandbox claim validates it.
            "execution_authorized": False,
            "code_executed": False,
        }

    def _verify_persisted_code_review_source(self, db, run: AgentRun, row: AgentCodeProposal) -> None:
        """Recheck canonical source and every admitted scope on original AND replay."""
        try:
            proposal = canonicalize_transport_code_proposal(
                CodeProposalEnvelope.model_validate(row.snapshot)
            )
        except Exception:
            raise CoworkerError(
                "code_proposal_invalid", "Stored code proposal integrity failed.", 409,
            ) from None
        if (
            proposal.review_sha256() != row.review_sha256
            or aware(row.created_at) != proposal.created_at
            or aware(row.expires_at) != proposal.expires_at
        ):
            raise CoworkerError(
                "code_proposal_changed", "Stored code proposal identity changed.", 409,
            )
        self._verify_code_proposal(db, run, proposal, row.review_sha256)

    def decide_code_proposal(
        self, owner: str, run_id: str, proposal_id: str, decision: CodeProposalHumanDecision,
    ) -> dict:
        """Persist one explicit owner review; NEVER admit a sandbox execution.

        No model/planner/worker consumes this review. Any future sandbox claim
        must atomically revalidate run, source, permission, hash and expiry.
        """
        with self.sessions.begin() as db:
            run = self._run(db, owner, run_id, lock=True)
            row = db.scalar(select(AgentCodeProposal).where(
                AgentCodeProposal.id == proposal_id,
                AgentCodeProposal.run_id == run.id,
                AgentCodeProposal.owner_id == owner,
            ).with_for_update())
            if row is None:
                raise not_found()
            if not hmac.compare_digest(row.review_sha256, decision.review_sha256):
                raise CoworkerError(
                    "code_proposal_changed", "The reviewed proposal identity changed.", 409,
                )
            previous = db.get(AgentCodeReview, row.id)
            expiry = decision.expires_at.astimezone(timezone.utc)
            if previous is not None:
                if (
                    previous.decision != decision.decision
                    or previous.review_sha256 != decision.review_sha256
                    or aware(previous.expires_at) != expiry
                ):
                    raise CoworkerError(
                        "code_review_conflict", "An immutable human review already exists.", 409,
                    )
                if previous.decision == "approve":
                    if (
                        row.state != "unreviewed"
                        or previous.revoked_at is not None
                        or aware(previous.expires_at) <= utcnow()
                    ):
                        raise CoworkerError(
                            "code_review_closed", "This human review is no longer usable.", 409,
                        )
                    self._verify_persisted_code_review_source(db, run, row)
                return self._human_review_dto(previous)

            if row.state != "unreviewed":
                raise CoworkerError(
                    "code_proposal_revoked", "This code proposal is no longer reviewable.", 409,
                )
            now = utcnow()
            if expiry <= now or expiry > now + timedelta(minutes=10) or expiry > aware(row.expires_at):
                raise CoworkerError(
                    "code_review_expiry", "The human review expiry exceeds the allowed period.", 409,
                )
            if decision.decision == "approve":
                self._verify_persisted_code_review_source(db, run, row)
            else:
                # Denial is valid even if the source has since been withdrawn.
                row.state = "revoked"
                row.snapshot = {}

            review = AgentCodeReview(
                proposal_id=row.id, run_id=run.id, owner_id=owner,
                review_sha256=row.review_sha256, decision=decision.decision,
                decided_at=now, expires_at=expiry,
                revoked_at=now if decision.decision == "reject" else None,
            )
            db.add(review)
            self._audit(db, owner, row.id, "agent.code_proposal.human_" + decision.decision)
            db.flush()
            return self._human_review_dto(review)

    @staticmethod
    def _code_proposal_erased_dto(row: AgentCodeProposal) -> dict:
        """Only non-private tombstone metadata survives owner revocation."""
        return {
            "id": row.id,
            "run_id": row.run_id,
            "state": row.state,
            "review_sha256": row.review_sha256,
            "source_erased": True,
            "approval_granted": False,
            "code_executed": False,
        }

    def revoke_code_proposal(
        self, owner: str, run_id: str, proposal_id: str, expected_review_sha256: str,
    ) -> dict:
        """Revoke and erase private code even when its owning run has stopped.

        The owner reviews the exact immutable digest. Revocation cannot approve,
        dispatch or authorize the worker. The tombstone retains its idempotency
        key so a concurrent/retried create cannot resurrect the same proposal.
        """
        with self.sessions.begin() as db:
            run = self._run(db, owner, run_id, lock=True)
            row = db.scalar(select(AgentCodeProposal).where(
                AgentCodeProposal.id == proposal_id,
                AgentCodeProposal.run_id == run.id,
                AgentCodeProposal.owner_id == owner,
            ).with_for_update())
            if row is None:
                raise not_found()
            if not hmac.compare_digest(expected_review_sha256, row.review_sha256):
                raise CoworkerError(
                    "code_proposal_changed", "The proposal review identity changed.", 409,
                )
            if row.state not in {"unreviewed", "revoked", "expired"}:
                raise CoworkerError(
                    "code_proposal_changed", "This proposal has an unsupported review state.", 409,
                )
            if row.state != "revoked" or row.snapshot:
                row.state = "revoked"
                row.snapshot = {}
                self._audit(db, owner, row.id, "agent.code_proposal.revoked")
            review = db.get(AgentCodeReview, row.id)
            if review is not None and review.revoked_at is None:
                review.revoked_at = utcnow()
            return self._code_proposal_erased_dto(row)

    def _workspace(self, db, owner: str) -> str:
        value = db.scalar(select(Workspace.id).where(Workspace.owner_id == owner))
        if value is None:
            raise not_found()
        return value

    def _audit(self, db, owner: str, resource: str, action: str):
        db.add(AuditEvent(id=str(uuid4()), owner_id=owner, resource_id=resource, action=action))

    def _checkpoint(
        self,
        db,
        run: AgentRun,
        kind: str,
        *,
        step: AgentStep | None = None,
        invocation: ToolInvocation | None = None,
        resource_type: str | None = None,
        resource_id: str | None = None,
        evidence: dict | None = None,
    ) -> AgentCheckpoint:
        ordinal = step.ordinal if step is not None else 0
        identity = resource_id or (invocation.id if invocation is not None else "-")
        key = f"{kind}:{ordinal}:{identity}"[:160]
        existing = db.scalar(select(AgentCheckpoint).where(
            AgentCheckpoint.run_id == run.id,
            AgentCheckpoint.checkpoint_key == key,
        ))
        if existing is not None:
            return existing
        row = AgentCheckpoint(
            id=str(uuid4()),
            run_id=run.id,
            owner_id=run.owner_id,
            step_id=step.id if step is not None else None,
            invocation_id=invocation.id if invocation is not None else None,
            checkpoint_key=key,
            kind=kind,
            resource_type=resource_type,
            resource_id=resource_id,
            evidence=evidence or {},
        )
        db.add(row)
        return row

    def checkpoints(self, owner: str, run_id: str) -> list[dict]:
        with self.sessions() as db:
            run = self._run(db, owner, run_id)
            rows = db.scalars(select(AgentCheckpoint).where(
                AgentCheckpoint.run_id == run.id,
                AgentCheckpoint.owner_id == owner,
            ).order_by(AgentCheckpoint.created_at, AgentCheckpoint.id)).all()
            return [{
                "id": row.id,
                "kind": row.kind,
                "step_id": row.step_id,
                "invocation_id": row.invocation_id,
                "resource_type": row.resource_type,
                "resource_id": row.resource_id,
                "evidence": row.evidence,
                "created_at": iso(row.created_at),
            } for row in rows]

    def _event(self, db, run: AgentRun, state: str, phase: str, message: str):
        run.state = state
        run.phase = phase
        run.message = message
        run.updated_at = utcnow()
        run.event_sequence += 1
        db.add(AgentEvent(run_id=run.id, sequence=run.event_sequence, owner_id=run.owner_id,
                          state=state, phase=phase, message=message))

    def _run(self, db, owner: str, run_id: str, lock: bool = False, *, nowait: bool = False) -> AgentRun:
        query = select(AgentRun).where(AgentRun.id == run_id, AgentRun.owner_id == owner)
        if lock:
            query = query.with_for_update(nowait=nowait)
        value = db.scalar(query)
        if value is None:
            raise not_found()
        return value

    def _run_document_ids(self, db, run: AgentRun) -> set[str]:
        if not run.input_versions:
            return set()
        return set(db.scalars(select(DocumentVersion.document_id).where(
            DocumentVersion.id.in_(run.input_versions), DocumentVersion.owner_id == run.owner_id,
        )))

    @staticmethod
    def _final_state(run: AgentRun, receipts: list[ToolReceipt], invocations: list[ToolInvocation]) -> str | None:
        completed = sum(1 for item in invocations if item.state == "completed")
        partial = completed > 0 and completed < len(invocations)
        missing = any(
            isinstance(item.summary, dict) and item.summary.get("has_missing_information") is True
            for item in receipts
        )
        if run.state == "completed":
            return "partially_completed" if missing else "completed"
        if run.state == "needs_input":
            return "waiting_for_user"
        if run.state == "awaiting_approval":
            return "waiting_for_approval"
        if run.state == "blocked":
            return "blocked"
        if run.state == "cancelled":
            return "cancelled"
        if run.state == "failed":
            return "partially_completed" if partial or completed > 0 else "failed"
        return None

    def _assert_within_deadline(self, run: AgentRun) -> None:
        if aware(run.deadline_at) <= utcnow():
            raise CoworkerError(
                "agent_deadline",
                "This bounded Agent run reached its task-level deadline.",
                409,
            )

    def expire_due_runs(self, limit: int = 50) -> list[str]:
        """Persist explicit deadline failures for runs that outlive Temporal/process execution."""
        expired: list[str] = []
        with self.sessions.begin() as db:
            now = utcnow()
            rows = db.scalars(
                select(AgentRun).where(
                    AgentRun.state.in_(ACTIVE_RUN_STATES),
                    AgentRun.deadline_at <= now,
                ).order_by(AgentRun.deadline_at).limit(limit).with_for_update(skip_locked=True)
            ).all()
            for run in rows:
                run.error_code = "agent_deadline"
                for action in db.scalars(select(ExternalAction).where(
                    ExternalAction.agent_run_id == run.id,
                    ExternalAction.owner_id == run.owner_id,
                    ExternalAction.state.in_({"awaiting_approval", "queued"}),
                ).with_for_update()):
                    action.state = "cancelled"
                    action.finished_at = now
                    self._audit(db, run.owner_id, action.id, "action.cancelled_agent_deadline")
                for task in db.scalars(select(Task).where(
                    Task.agent_run_id == run.id,
                    Task.owner_id == run.owner_id,
                    Task.state.not_in({"completed", "failed", "cancelled", "needs_input"}),
                ).with_for_update()):
                    task.cancel_requested = True
                for invocation, step in db.execute(
                    select(ToolInvocation, AgentStep).join(
                        AgentStep, AgentStep.id == ToolInvocation.step_id
                    ).where(
                        ToolInvocation.run_id == run.id,
                        ToolInvocation.state.in_({"prepared", "running", "awaiting_approval"}),
                    )
                ):
                    invocation.state = "failed"
                    invocation.finished_at = now
                    step.state = "failed"
                    step.error_code = "agent_deadline"
                    step.finished_at = now
                self._event(
                    db,
                    run,
                    "failed",
                    "deadline",
                    "Agent run stopped because its task-level deadline expired.",
                )
                self._audit(db, run.owner_id, run.id, "agent_run_deadline_expired")
                expired.append(run.id)
        return expired

    def public_idempotent_replay(
        self,
        owner: str,
        request: AgentRunCreate,
        idempotency_key: str,
    ) -> dict | None:
        """Resolve a public replay before capability routing can change its semantics."""
        payload = request.model_dump(mode="json")
        fingerprint = hashlib.sha256(
            json.dumps(payload, sort_keys=True).encode()
        ).hexdigest()
        with self.sessions() as db:
            previous = db.scalar(select(AgentRun).where(
                AgentRun.owner_id == owner,
                AgentRun.idempotency_key == idempotency_key,
            ))
            if previous is None:
                return None
            if previous.fingerprint != fingerprint:
                raise CoworkerError(
                    "idempotency_conflict",
                    "This request key belongs to a different agent goal.",
                    409,
                )
            return self._dto(db, previous)

    def _validate_automation_admission(
        self, db: Session, owner: str, occurrence_id: str,
        goal_id: str | None, goal_revision: int | None,
    ) -> tuple[Automation, AutomationOccurrence]:
        automation_id = db.scalar(select(AutomationOccurrence.automation_id).where(
            AutomationOccurrence.id == occurrence_id,
            AutomationOccurrence.owner_id == owner,
        ))
        # AgentRun.create already holds Account. An admission/update may hold
        # Automation and be requesting an Account FK key-share lock, so never
        # wait on either automation row here. Roll the entire AgentRun/outbox
        # transaction back and let the existing durable reclaimer retry.
        try:
            automation = db.scalar(select(Automation).where(
                Automation.id == automation_id, Automation.owner_id == owner,
            ).with_for_update(nowait=True))
            occurrence = db.scalar(select(AutomationOccurrence).where(
                AutomationOccurrence.id == occurrence_id,
                AutomationOccurrence.automation_id == automation_id,
                AutomationOccurrence.owner_id == owner,
            ).with_for_update(nowait=True))
        except OperationalError as error:
            if getattr(error.orig, "sqlstate", None) != "55P03":
                raise
            raise CoworkerError(
                "automation_admission_busy", "The reviewed schedule is changing. Retry admission.", 503,
            ) from None
        if automation is None or occurrence is None or occurrence.state != "accepting" or occurrence.run_id:
            raise CoworkerError("automation_admission_closed", "This occurrence is no longer admissible.", 409)
        if (
            automation.revision != occurrence.automation_revision
            or automation.goal_id != goal_id
            or automation.goal_revision != goal_revision
        ):
            raise CoworkerError("automation_admission_stale_revision", "The reviewed schedule changed.", 409)
        if automation.state != "active":
            raise CoworkerError("automation_admission_not_active", "This automation is no longer active.", 409)
        if automation.expires_at is not None and aware(automation.expires_at) <= utcnow():
            raise CoworkerError("automation_admission_expired", "The reviewed schedule expired.", 409)
        if not self.settings.automations_enabled:
            raise CoworkerError("automation_admission_kill_switch", "Automations are disabled.", 409)
        return automation, occurrence

    def create(
        self,
        owner: str,
        request: AgentRunCreate,
        idempotency_key: str,
        *,
        persistent_goal_id: str | None = None,
        persistent_goal_revision: int | None = None,
        tool_allowlist: list[str] | None = None,
        connector_snapshot_ids: list[str] | None = None,
        derived_goal: bool = False,
        automation_occurrence_id: str | None = None,
        finalize_automation: Callable[[Session, Automation, AutomationOccurrence, AgentRun], None] | None = None,
    ) -> tuple[dict, bool]:
        if (automation_occurrence_id is None) != (finalize_automation is None):
            raise ValueError("Automation admission requires its occurrence and transactional finalizer.")
        if not self.settings.agent_runtime_enabled:
            raise CoworkerError("agent_runtime_unavailable", "Agent runs are not enabled in this workspace yet.", 409)
        if request.memory_namespaces and not self.settings.agent_memory_enabled:
            raise CoworkerError("agent_memory_unavailable", "Structured memory is not enabled in this workspace yet.", 409)
        payload = request.model_dump(mode="json")
        normalized_tool_allowlist = list(dict.fromkeys(tool_allowlist or []))
        normalized_snapshot_ids = list(dict.fromkeys(connector_snapshot_ids or []))
        if len(normalized_snapshot_ids) > 8:
            raise CoworkerError(
                "agent_context_scope",
                "A bounded Agent run may freeze at most eight connected snapshots.",
                422,
            )
        if normalized_snapshot_ids:
            payload = payload | {"connector_snapshot_ids": normalized_snapshot_ids}
        if derived_goal and not normalized_tool_allowlist:
            raise CoworkerError(
                "agent_goal_scope",
                "A server-derived Agent objective requires an explicit non-consequential tool scope.",
                409,
            )
        if len(normalized_tool_allowlist) > 4:
            raise CoworkerError("agent_tool_scope", "A bounded Agent run may restrict at most four tools.", 422)
        if normalized_tool_allowlist:
            from .agent_tools import tool
            for tool_name in normalized_tool_allowlist:
                spec = tool(tool_name)
                if (
                    spec.kind != "task"
                    or spec.consequential
                    or spec.approval_required
                    or not spec.enabled(self.settings)
                ):
                    raise CoworkerError(
                        "agent_tool_scope",
                        "This run requested a tool outside its bounded non-consequential scope.",
                        409,
                    )
            payload = payload | {"tool_allowlist": normalized_tool_allowlist}
        if persistent_goal_id is not None:
            payload = payload | {
                "persistent_goal_id": persistent_goal_id,
                "persistent_goal_revision": persistent_goal_revision,
            }
        legacy_fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        if automation_occurrence_id is not None:
            # Bind new runs to the server-selected occurrence, not merely a key.
            payload = payload | {"automation_occurrence_id": automation_occurrence_id}
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        with self.sessions.begin() as db:
            if db.scalar(select(Account.id).where(Account.id == owner).with_for_update()) is None:
                raise not_found()
            previous = db.scalar(select(AgentRun).where(
                AgentRun.owner_id == owner, AgentRun.idempotency_key == idempotency_key,
            ))
            if previous is not None:
                if previous.fingerprint != fingerprint and not (
                    automation_occurrence_id is not None and previous.fingerprint == legacy_fingerprint
                ):
                    raise CoworkerError("idempotency_conflict", "This request key belongs to a different agent goal.", 409)
                return self._dto(db, previous), False

            admission = None
            if automation_occurrence_id is not None:
                # A new durable dispatch must still be authorized by the same
                # reviewed automation revision at the run creation boundary.
                # Existing idempotent rows above never create a new effect.
                admission = self._validate_automation_admission(
                    db, owner, automation_occurrence_id,
                    persistent_goal_id, persistent_goal_revision,
                )

            active = db.scalar(select(func.count()).select_from(AgentRun).where(
                AgentRun.owner_id == owner, AgentRun.state.in_(ACTIVE_RUN_STATES),
            ))
            if active >= self.settings.max_active_agent_runs:
                raise CoworkerError("active_agent_limit", "Your coworker already has the maximum active agent runs.", 429)

            if persistent_goal_id is not None:
                if not self.settings.personal_goals_enabled:
                    raise CoworkerError("personal_goals_unavailable", "Persistent goals are not enabled in this workspace yet.", 409)
                goal_row = db.scalar(select(PersonalGoal).where(
                    PersonalGoal.id == persistent_goal_id,
                    PersonalGoal.owner_id == owner,
                ).with_for_update())
                if goal_row is None:
                    raise not_found()
                if persistent_goal_revision != goal_row.revision:
                    raise CoworkerError("goal_revision_conflict", "This goal changed. Review the latest revision before starting more work.", 409)
                if goal_row.state != "active":
                    raise CoworkerError("goal_not_active", "Only an active goal can start a new bounded run.", 409)
                if goal_row.project_id and request.document_ids:
                    approved_document_ids = validate_project_document_scope(
                        db, owner, goal_row.project_id,
                        list(goal_row.authorized_resources or []),
                    )
                    if not set(map(str, request.document_ids)).issubset(set(approved_document_ids)):
                        raise CoworkerError(
                            "goal_document_scope",
                            "A project-bound goal can read only documents in its approved project scope.",
                            409,
                        )
                if request.goal != goal_row.objective and not derived_goal:
                    raise CoworkerError("goal_revision_conflict", "The run objective no longer matches this goal revision.", 409)
                max_runs = int((goal_row.budget if isinstance(goal_row.budget, dict) else {}).get("max_runs", 20))
                used_runs = db.scalar(select(func.count()).select_from(AgentRun).where(
                    AgentRun.owner_id == owner,
                    AgentRun.goal_id == persistent_goal_id,
                ))
                if used_runs >= max_runs:
                    raise CoworkerError("goal_run_budget", "This goal reached its configured bounded-run budget.", 409)

            versions: list[str] = []
            for document_id in request.document_ids:
                row = db.execute(select(DocumentVersion, Document).join(
                    Document, DocumentVersion.document_id == Document.id,
                ).where(
                    Document.id == str(document_id),
                    Document.owner_id == owner,
                    Document.deleted.is_(False),
                    DocumentVersion.owner_id == owner,
                    DocumentVersion.state == "uploaded",
                ).order_by(DocumentVersion.version.desc())).first()
                # Fail closed when the latest upload has expired; never silently
                # resurrect an older version that the goal owner did not review.
                if row is None or (row[0].expires_at is not None
                                   and aware(row[0].expires_at) <= utcnow()):
                    raise not_found()
                versions.append(row[0].id)

            connector_read_grant_ids: list[str] = []
            if request.connector_read_grant_ids and not self.settings.connector_reads_enabled:
                raise CoworkerError(
                    "connector_reads_disabled",
                    "Connected reads are not enabled in this deployment.",
                    503,
                )
            for grant_id in request.connector_read_grant_ids:
                grant = db.scalar(select(ConnectorReadGrant).where(
                    ConnectorReadGrant.id == str(grant_id),
                    ConnectorReadGrant.owner_id == owner,
                ))
                if grant is None:
                    raise not_found()
                connection = db.scalar(select(Connection).where(
                    Connection.id == grant.connection_id,
                    Connection.owner_id == owner,
                    Connection.active.is_(True),
                ))
                if (
                    connection is None
                    or grant.state != "active"
                    or aware(grant.expires_at) <= utcnow()
                    or grant.destination != "planner_context"
                    or grant.purpose != "agent_context"
                ):
                    raise CoworkerError(
                        "connector_read_unavailable",
                        "A selected connected read authorization is no longer active.",
                        409,
                    )
                connector_read_grant_ids.append(grant.id)

            if normalized_snapshot_ids:
                snapshots = list(db.scalars(select(ConnectorSnapshot).where(
                    ConnectorSnapshot.id.in_(normalized_snapshot_ids),
                    ConnectorSnapshot.owner_id == owner,
                    ConnectorSnapshot.state == "active",
                )).all())
                if (
                    len(snapshots) != len(normalized_snapshot_ids)
                    or any(item.grant_id not in connector_read_grant_ids for item in snapshots)
                ):
                    raise CoworkerError(
                        "connector_snapshot_unavailable",
                        "A selected connected snapshot is unavailable or outside the run's authorized read scope.",
                        409,
                    )

            run_id = str(uuid4())
            action_ids: list[str] = []
            if request.action_ids and not self.settings.actions_enabled:
                raise CoworkerError("actions_disabled", "Email and calendar actions are not available in this deployment.", 503)
            for action_id in request.action_ids:
                action = db.scalar(select(ExternalAction).where(
                    ExternalAction.id == str(action_id), ExternalAction.owner_id == owner,
                ))
                if action is None:
                    raise not_found()
                if action.state != "awaiting_approval":
                    raise CoworkerError("action_not_awaiting_approval", "Attach only actions that are still awaiting your approval.", 409)
                if action.kind not in {"email_send", "calendar_create"}:
                    raise CoworkerError(
                        "action_not_agent_selectable",
                        "This action type must remain under direct user review and cannot be attached to an Agent run.",
                        409,
                    )
                if action.agent_run_id is not None:
                    raise CoworkerError("action_already_bound", "This action is already attached to another agent run.", 409)
                action.agent_run_id = run_id
                action.agent_ready = False
                action_ids.append(action.id)

            now = utcnow()
            run = AgentRun(
                id=run_id,
                owner_id=owner,
                workspace_id=self._workspace(db, owner),
                goal_id=persistent_goal_id,
                goal_revision=persistent_goal_revision,
                idempotency_key=idempotency_key,
                fingerprint=fingerprint,
                goal=request.goal,
                output_language=request.output_language,
                input_versions=versions,
                action_ids=action_ids,
                memory_namespaces=list(request.memory_namespaces),
                connector_read_grant_ids=connector_read_grant_ids,
                connector_snapshot_ids=normalized_snapshot_ids,
                tool_allowlist=normalized_tool_allowlist,
                state="queued",
                phase="planning",
                message="Agent run created. Waiting for the bounded planner runtime.",
                runtime_version=(
                    3 if self.settings.agent_runtime_v3_enabled
                    else 2 if (
                        self.settings.agent_dependency_graph_enabled
                        and self.settings.agent_parallel_execution_enabled
                    )
                    else 1
                ),
                deadline_at=now + timedelta(seconds=self.settings.agent_run_timeout_seconds),
            )
            db.add(run)
            db.flush()
            db.add(AgentStep(
                id=str(uuid4()), run_id=run.id, owner_id=owner, ordinal=0,
                tool_name=None, state="queued",
                input={"kind": "goal", "output_language": request.output_language},
                output={},
            ))
            db.add(AgentOutbox(run_id=run.id))
            self._checkpoint(
                db, run, "run_created",
                evidence={"runtime_version": run.runtime_version, "deadline_at": iso(run.deadline_at)},
            )
            for bound_action_id in action_ids:
                bound_action = db.get(ExternalAction, bound_action_id)
                if bound_action is not None:
                    self._checkpoint(
                        db, run, "action_prepared",
                        resource_type="action", resource_id=bound_action.id,
                        evidence={
                            "action_state": bound_action.state,
                            "preview_hash": bound_action.preview_hash,
                            "approval_required": True,
                        },
                    )
            self._event(db, run, "queued", "planning", "Agent run created. Waiting for the bounded planner runtime.")
            self._audit(db, owner, run.id, "agent_run_created")
            if admission is not None and finalize_automation is not None:
                # Commit the occurrence link, required notice and dispatch together.
                # A finalizer error rolls back this entire transaction.
                automation, occurrence = admission
                # Reservation and final admission are separate transactions.
                # Never commit a new run/outbox after a connected read or
                # project source was revoked in that gap. Historical replays
                # have already returned the existing run above.
                require_admitted_briefing_sources(db, run, self.settings)
                finalize_automation(db, automation, occurrence, run)
            return self._dto(db, run), True

    @staticmethod
    def _proposal_dto(row: ActionProposal) -> dict:
        display_state = (
            "expired"
            if row.state == "suggested" and aware(row.expires_at) <= utcnow()
            else row.state
        )
        return {
            "id": row.id,
            "kind": row.kind,
            "payload": row.payload,
            "rationale": row.rationale,
            "proposal_hash": row.proposal_hash,
            "state": display_state,
            "promoted_action_id": row.promoted_action_id,
            "created_at": iso(row.created_at),
            "expires_at": iso(row.expires_at),
            "promoted_at": iso(row.promoted_at) if row.promoted_at else None,
            "dismissed_at": iso(row.dismissed_at) if row.dismissed_at else None,
        }

    def _dto(self, db, run: AgentRun) -> dict:
        steps = db.scalars(select(AgentStep).where(
            AgentStep.run_id == run.id, AgentStep.owner_id == run.owner_id,
        ).order_by(AgentStep.ordinal)).all()
        invocations = db.scalars(select(ToolInvocation).where(
            ToolInvocation.run_id == run.id, ToolInvocation.owner_id == run.owner_id,
        ).order_by(ToolInvocation.created_at)).all()
        receipts = db.scalars(select(ToolReceipt).where(
            ToolReceipt.run_id == run.id, ToolReceipt.owner_id == run.owner_id,
        )).all()
        receipt_by_invocation = {item.invocation_id: item for item in receipts}
        proposals = db.scalars(select(ActionProposal).where(
            ActionProposal.agent_run_id == run.id,
            ActionProposal.owner_id == run.owner_id,
        ).order_by(ActionProposal.created_at)).all()
        decisions = db.scalars(select(AgentDecision).where(
            AgentDecision.run_id == run.id,
            AgentDecision.owner_id == run.owner_id,
        ).order_by(AgentDecision.sequence)).all()
        documents = list(db.scalars(select(DocumentVersion.document_id).where(
            DocumentVersion.id.in_(run.input_versions), DocumentVersion.owner_id == run.owner_id,
        ))) if run.input_versions else []
        invocation_by_step = {item.step_id: item for item in invocations}
        completed_steps = [
            {
                "id": step.id,
                "ordinal": step.ordinal,
                "tool": step.tool_name,
                "invocation_id": invocation_by_step[step.id].id if step.id in invocation_by_step else None,
            }
            for step in steps
            if step.ordinal > 0 and step.state == "completed"
        ]
        current = next(
            (
                step for step in steps
                if step.ordinal > 0 and step.state in {"running", "awaiting_approval"}
            ),
            None,
        ) or next(
            (
                step for step in steps
                if step.ordinal > 0 and step.state in {"planned", "queued"}
            ),
            None,
        )
        current_invocation = invocation_by_step.get(current.id) if current is not None else None
        pending = next(
            (
                item for item in invocations
                if item.state == "awaiting_approval"
            ),
            None,
        )
        final_state = self._final_state(run, receipts, invocations)
        checkpoints = db.scalars(select(AgentCheckpoint).where(
            AgentCheckpoint.run_id == run.id,
            AgentCheckpoint.owner_id == run.owner_id,
        ).order_by(AgentCheckpoint.created_at, AgentCheckpoint.id)).all()
        tool_results = [
            {
                "invocation_id": receipt.invocation_id,
                "tool": receipt.tool_name,
                "status": receipt.status,
                "resource_type": receipt.resource_type,
                "resource_id": receipt.resource_id,
                "summary": receipt.summary,
                "created_at": iso(receipt.created_at),
            }
            for receipt in receipts
        ]
        return {
            "id": run.id,
            "persistent_goal_id": run.goal_id,
            "persistent_goal_revision": run.goal_revision,
            "goal": run.goal,
            "plan": [{
                "step_id": step.id,
                "ordinal": step.ordinal,
                "tool": step.tool_name,
                "state": step.state,
                "invocation_id": invocation_by_step[step.id].id if step.id in invocation_by_step else None,
                "depends_on": list(step.depends_on_ordinals),
            } for step in steps if step.ordinal > 0],
            "current_step": ({
                "step_id": current.id,
                "ordinal": current.ordinal,
                "tool": current.tool_name,
                "state": current.state,
                "invocation_id": current_invocation.id if current_invocation is not None else None,
            } if current is not None else None),
            "completed_steps": completed_steps,
            "tool_results": tool_results,
            "pending_approval": ({
                "invocation_id": pending.id,
                "step_id": pending.step_id,
                "tool": pending.tool_name,
            } if pending is not None else None),
            "retry_state": {
                "planner_calls_used": run.planner_calls,
                "planner_calls_remaining": max(
                    0,
                    (
                        self.settings.max_agent_v3_planner_calls
                        if run.runtime_version == 3
                        else self.settings.max_agent_planner_calls
                    ) - run.planner_calls,
                ),
                "planner_tokens_reserved": run.planner_tokens,
                "tool_steps_used": len(invocations),
                "tool_steps_remaining": max(
                    0, min(AGENT_MAX_TOOL_STEPS, self.settings.max_agent_tool_calls_per_run) - len(invocations)
                ),
                "temporal_activity_retries_bounded": True,
            },
            "final_state": final_state,
            "checkpoints": [{
                "id": item.id,
                "kind": item.kind,
                "step_id": item.step_id,
                "invocation_id": item.invocation_id,
                "resource_type": item.resource_type,
                "resource_id": item.resource_id,
                "evidence": item.evidence,
                "created_at": iso(item.created_at),
            } for item in checkpoints],
            "resume_from": (checkpoints[-1].kind if checkpoints else "run_created"),
            "evidence": {
                "verified_receipt_count": len(receipts),
                "verified_invocation_ids": [item.invocation_id for item in receipts],
                "deadline_at": iso(run.deadline_at),
                "planner_decision_count": len(decisions),
            },
            "output_language": run.output_language,
            "document_ids": documents,
            "input_version_ids": list(run.input_versions or []),  # Owner-scoped immutable source-pin evidence
            "artifact_ids": list(run.input_artifacts or []),
            "project_context": dict(run.project_context or {}),
            "reviewed_brief": dict(run.reviewed_brief or {}),
            "steering_revision": run.steering_revision,
            "steering_instructions": list(run.steering_instructions or []),
            "action_ids": list(run.action_ids),
            "action_proposals": [self._proposal_dto(item) for item in proposals],
            "memory_namespaces": list(run.memory_namespaces),
            "connector_read_grant_ids": list(run.connector_read_grant_ids or []),
            "connector_snapshot_ids": list(run.connector_snapshot_ids or []),
            "tool_allowlist": list(run.tool_allowlist or []),
            "state": run.state,
            "phase": run.phase,
            "message": run.message,
            "error_code": run.error_code,
            "cancel_requested": run.cancel_requested,
            "event_sequence": run.event_sequence,
            "planner_calls": run.planner_calls,
            "planner_tokens": run.planner_tokens,
            "planner_mode": run.planner_mode,
            "runtime_version": run.runtime_version,
            "planner_actual_tokens": run.planner_actual_tokens,
            "planner_cost_microusd": run.planner_cost_microusd,
            "decisions": [{
                "sequence": item.sequence,
                "planner_call": item.planner_call,
                "decision": item.decision_type,
                "payload": item.payload,
                "model": item.model,
                "prompt_sha256": item.prompt_sha256,
                "tool_schema_sha256": item.tool_schema_sha256,
                "observation_count": item.observation_count,
                "total_tokens": item.total_tokens,
                "cost_microusd": item.cost_microusd,
                "created_at": iso(item.created_at),
            } for item in decisions],
            "created_at": iso(run.created_at),
            "updated_at": iso(run.updated_at),
            "deadline_at": iso(run.deadline_at),
            "steps": [{
                "id": step.id,
                "ordinal": step.ordinal,
                "tool": step.tool_name,
                "state": step.state,
                "error_code": step.error_code,
                "depends_on": list(step.depends_on_ordinals),
            } for step in steps],
            "tool_invocations": [{
                "id": item.id,
                "step_id": item.step_id,
                "tool": item.tool_name,
                "version": item.tool_version,
                "state": item.state,
                "consequential": item.consequential,
                "approval_required": item.approval_required,
                "receipt": ({
                    "status": receipt_by_invocation[item.id].status,
                    "resource_type": receipt_by_invocation[item.id].resource_type,
                    "resource_id": receipt_by_invocation[item.id].resource_id,
                    "summary": receipt_by_invocation[item.id].summary,
                    "created_at": iso(receipt_by_invocation[item.id].created_at),
                } if item.id in receipt_by_invocation else None),
            } for item in invocations],
        }

    def get(self, owner: str, run_id: str) -> dict:
        with self.sessions() as db:
            return self._dto(db, self._run(db, owner, run_id))

    def events(self, owner: str, run_id: str, after: int = 0) -> dict:
        with self.sessions() as db:
            run = self._run(db, owner, run_id)
            rows = db.scalars(select(AgentEvent).where(
                AgentEvent.run_id == run.id, AgentEvent.owner_id == owner, AgentEvent.sequence > after,
            ).order_by(AgentEvent.sequence).limit(100)).all()
            return {
                "events": [{
                    "sequence": item.sequence,
                    "state": item.state,
                    "phase": item.phase,
                    "message": item.message,
                    "created_at": iso(item.created_at),
                } for item in rows],
                "terminal": run.state in AGENT_TERMINAL_STATES,
                "sequence": run.event_sequence,
            }

    def _child_model_usage(self, db, run_id: str) -> tuple[int, int]:
        attempts = list(db.scalars(
            select(ModelAttempt).join(Task, Task.id == ModelAttempt.task_id).where(
                Task.agent_run_id == run_id,
            )
        ).all())
        return len(attempts), sum(max(0, int(item.charged_tokens or 0)) for item in attempts)

    def _estimated_cost_microusd(self, tokens: int) -> int:
        rate = max(0, int(self.settings.agent_v3_planner_cost_microusd_per_1k_tokens))
        return (max(0, int(tokens)) * rate + 999) // 1000 if rate else 0

    @staticmethod
    def _goal_planner_tokens_remaining(db, run: AgentRun, *, lock: bool = False) -> int | None:
        if run.goal_id is None:
            return None
        query = select(PersonalGoal).where(
            PersonalGoal.id == run.goal_id,
            PersonalGoal.owner_id == run.owner_id,
        )
        if lock:
            # The caller already holds Run -> Account. Goal writers and
            # admission use Account -> Goal, including their owner FK writes.
            query = query.with_for_update()
        goal = db.scalar(query)
        if goal is None:
            raise not_found()
        budget = goal.budget if isinstance(goal.budget, dict) else {}
        limit = budget.get("max_planner_tokens")
        if limit is None:
            return None
        if type(limit) is not int or limit < 1:
            raise CoworkerError("goal_planner_budget", "This goal has an invalid planner token budget.", 409)
        # Reservations never refund on settlement, cancellation or revision.
        # Do not lock other runs: a contender may hold its run while waiting
        # for the Account lock that serializes all reservation increments.
        reserved = db.scalar(select(func.coalesce(func.sum(AgentRun.planner_tokens), 0)).where(
            AgentRun.owner_id == run.owner_id,
            AgentRun.goal_id == run.goal_id,
        ))
        return max(0, limit - int(reserved))

    def reserve_planner(self, run_id: str, reserve_tokens: int) -> dict:
        with self.sessions.begin() as db:
            run = db.scalar(select(AgentRun).where(AgentRun.id == run_id).with_for_update())
            if run is None:
                raise not_found()
            if run.cancel_requested or run.state == "cancelled":
                raise CoworkerError("agent_cancelled", "This agent run was cancelled.", 409)
            # Runtime v3 may replay an already committed activity result, but
            # must not reserve fresh provider capacity after a terminal event.
            # Locking this row prevents a concurrent terminal transition from
            # racing a new reservation; preserve existing v1/v2 behavior.
            if run.runtime_version == 3 and run.state in AGENT_TERMINAL_STATES:
                raise CoworkerError(
                    "agent_run_closed", "The Agent run is no longer accepting new model calls.", 409,
                )
            self._assert_within_deadline(run)
            max_calls = (
                self.settings.max_agent_v3_planner_calls
                if run.runtime_version == 3 else self.settings.max_agent_planner_calls
            )
            token_budget = (
                self.settings.agent_v3_planner_token_budget
                if run.runtime_version == 3 else self.settings.agent_planner_token_budget
            )
            child_calls, child_tokens = self._child_model_usage(db, run.id)
            if run.planner_calls + child_calls >= self.settings.max_agent_model_calls_per_run:
                raise CoworkerError(
                    "agent_model_call_limit",
                    "This Agent run reached its total model-call budget.",
                    429,
                )
            if run.planner_calls >= max_calls:
                raise CoworkerError("planner_call_limit", "This agent run reached its planner call limit.", 429)
            if reserve_tokens < 1 or run.planner_tokens + reserve_tokens > token_budget:
                raise CoworkerError("planner_budget", "This agent run reached its planner token budget.", 429)
            if run.planner_tokens + child_tokens + reserve_tokens > self.settings.max_agent_tokens_per_run:
                raise CoworkerError(
                    "agent_token_limit",
                    "This Agent run reached its total token budget.",
                    429,
                )
            accounted_cost = (
                max(
                    int(run.planner_cost_microusd or 0),
                    self._estimated_cost_microusd(run.planner_tokens),
                )
                + self._estimated_cost_microusd(child_tokens)
            )
            if accounted_cost + self._estimated_cost_microusd(reserve_tokens) > self.settings.max_agent_cost_microusd_per_run:
                raise CoworkerError(
                    "agent_cost_limit",
                    "This Agent run reached its total model-cost budget.",
                    402,
                )
            if db.scalar(select(Account.id).where(Account.id == run.owner_id).with_for_update()) is None:
                raise not_found()
            require_admitted_briefing_sources(db, run, self.settings)
            goal_remaining = self._goal_planner_tokens_remaining(db, run, lock=True)
            if goal_remaining is not None and reserve_tokens > goal_remaining:
                raise CoworkerError(
                    "goal_planner_budget",
                    "This goal reached its cumulative planner token budget.",
                    429,
                )
            day = utcnow().date().isoformat()
            daily = db.get(DailyUsage, (run.owner_id, day))
            if daily is None:
                daily = DailyUsage(owner_id=run.owner_id, day=day, allocated_tokens=0, task_count=0)
                db.add(daily)
            if daily.allocated_tokens + reserve_tokens > self.settings.daily_token_budget:
                raise CoworkerError("daily_limit", "Your daily coworker model budget has been reached.", 429)
            call = run.planner_calls + 1
            if call == 1:
                # New runs start with a complete zero baseline; any missing
                # provider direction on any call permanently makes the total unknown.
                run.planner_input_tokens = 0
                run.planner_output_tokens = 0
            acquire_provider_lease(
                db, self.settings, owner_id=run.owner_id, kind="planner",
                resource_id=run.id, sequence=call, reserved_tokens=reserve_tokens,
            )
            daily.allocated_tokens += reserve_tokens
            run.planner_calls = call
            run.planner_tokens += reserve_tokens
            run.planner_mode = "intelligent"
            self._audit(db, run.owner_id, run.id, "agent_planner_budget_reserved")
            return {"call": run.planner_calls, "reserved_tokens": reserve_tokens, "day": day}

    def settle_planner_capacity(
        self, run_id: str, call: int, actual_tokens: int | None,
        cost_microusd: int | None = None, *,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        _db=None,
    ) -> None:
        with (nullcontext(_db) if _db is not None else self.sessions.begin()) as db:
            run = db.scalar(select(AgentRun).where(AgentRun.id == run_id).with_for_update())
            if run is None:
                raise not_found()
            key = f"planner_capacity_settled:0:{call}"
            if db.scalar(select(AgentCheckpoint.id).where(
                AgentCheckpoint.run_id == run_id, AgentCheckpoint.checkpoint_key == key,
            )) is not None:
                return
            settle_provider_lease(
                db, kind="planner", resource_id=run_id, sequence=call,
                actual_tokens=actual_tokens,
            )
            if actual_tokens is not None:
                run.planner_actual_tokens += max(0, int(actual_tokens))
                if cost_microusd is not None:
                    run.planner_cost_microusd += max(0, int(cost_microusd))
            directions_valid = (
                type(input_tokens) is int and input_tokens >= 0
                and type(output_tokens) is int and output_tokens >= 0
            )
            if (
                directions_valid
                and run.planner_input_tokens is not None
                and run.planner_output_tokens is not None
            ):
                run.planner_input_tokens += input_tokens
                run.planner_output_tokens += output_tokens
            else:
                # One missing direction, a legacy call, or a pre-migration
                # history makes the run-level directional total unavailable.
                run.planner_input_tokens = None
                run.planner_output_tokens = None
            self._checkpoint(db, run, "planner_capacity_settled", resource_id=str(call))

    def release_planner_capacity(self, run_id: str, call: int) -> None:
        self.settle_planner_capacity(run_id, call, None)

    def set_planner_mode(self, run_id: str, mode: str):
        if mode not in {"deterministic", "intelligent", "fallback", "replanned", "v3"}:
            raise CoworkerError("planner_mode", "Unsupported planner mode.", 422)
        with self.sessions.begin() as db:
            run = db.scalar(select(AgentRun).where(AgentRun.id == run_id).with_for_update())
            if run is None:
                raise not_found()
            run.planner_mode = mode
            run.updated_at = utcnow()

    def _dependency_ordinals(self, db, run_id: str, owner: str, ordinal: int,
                             planned: AgentPlanStep) -> list[int]:
        """Derive a bounded dependency edge without trusting model-selected IDs."""
        if not self.settings.agent_dependency_graph_enabled or ordinal <= 1:
            return []
        spec = tool(planned.tool)
        # Consequential actions retain their explicit approval/action binding and do
        # not gain implicit content dependencies in this increment.
        if spec.kind == "approved_action" or spec.consequential or spec.approval_required:
            return []
        # Research is an upstream source producer, not a consumer of generated
        # task content. A later task depends on the nearest prior non-consequential
        # task step, skipping independent research/action nodes when necessary.
        if spec.skill_id == "research":
            return []
        prior = db.scalars(select(AgentStep).where(
            AgentStep.run_id == run_id,
            AgentStep.owner_id == owner,
            AgentStep.ordinal < ordinal,
        ).order_by(AgentStep.ordinal.desc())).all()
        research_fan_in: list[int] = []
        for candidate in prior:
            if candidate.tool_name is None:
                continue
            candidate_spec = tool(candidate.tool_name)
            if candidate_spec.kind != "task" or candidate_spec.consequential or candidate_spec.approval_required:
                continue
            if candidate_spec.skill_id == "research":
                research_fan_in.append(candidate.ordinal)
                continue
            if research_fan_in:
                return sorted(research_fan_in)
            return [candidate.ordinal]
        return sorted(research_fan_in)

    def dependency_state(self, owner: str, run_id: str, ordinal: int) -> dict:
        with self.sessions() as db:
            run = self._run(db, owner, run_id)
            current = db.scalar(select(AgentStep).where(
                AgentStep.run_id == run.id, AgentStep.owner_id == owner, AgentStep.ordinal == ordinal,
            ))
            if current is None:
                raise not_found()
            dependencies = list(current.depends_on_ordinals or [])
            if not dependencies:
                return {"ready": True, "depends_on": [], "blocked_by": []}
            rows = db.scalars(select(AgentStep).where(
                AgentStep.run_id == run.id,
                AgentStep.owner_id == owner,
                AgentStep.ordinal.in_(dependencies),
            )).all()
            states = {step.ordinal: step.state for step in rows}
            if len(states) != len(dependencies):
                raise CoworkerError("dependency_invalid", "An agent step dependency is missing.", 409)
            blocked = [value for value in dependencies if states.get(value) != "completed"]
            return {"ready": not blocked, "depends_on": dependencies, "blocked_by": blocked}

    def runnable_steps(self, run_id: str, limit: int) -> dict:
        """Return a deterministic server-owned scheduling snapshot for AgentWorkflow v2."""
        bounded = max(1, min(int(limit), self.settings.max_agent_parallel_steps))
        with self.sessions() as db:
            run = db.get(AgentRun, run_id)
            if run is None:
                raise not_found()
            if run.cancel_requested or run.state == "cancelled":
                raise CoworkerError("agent_cancelled", "This agent run was cancelled.", 409)
            self._assert_within_deadline(run)
            rows = db.execute(select(AgentStep, ToolInvocation).join(
                ToolInvocation, ToolInvocation.step_id == AgentStep.id,
            ).where(
                AgentStep.run_id == run.id,
                AgentStep.owner_id == run.owner_id,
                ToolInvocation.owner_id == run.owner_id,
            ).order_by(AgentStep.ordinal)).all()
            states = {step.ordinal: step.state for step, _invocation in rows}
            completed = [ordinal for ordinal, state in states.items() if state == "completed"]
            runnable = []
            blocked = {}
            replan_ordinal = None
            for step, invocation in rows:
                if invocation.state == "completed":
                    continue
                dependencies = list(step.depends_on_ordinals or [])
                if any(value >= step.ordinal for value in dependencies):
                    raise CoworkerError("dependency_invalid", "Agent dependencies must point to earlier steps.", 409)
                if any(value not in states for value in dependencies):
                    raise CoworkerError("dependency_invalid", "An agent step dependency is missing.", 409)
                failed = [value for value in dependencies if states[value] in {"failed", "cancelled"}]
                if failed:
                    blocked[step.ordinal] = failed
                    continue
                waiting = [value for value in dependencies if states[value] != "completed"]
                if waiting:
                    blocked[step.ordinal] = waiting
                    continue
                spec = tool(invocation.tool_name)
                if (spec.kind == "task" and not spec.enabled(self.settings)
                        and self.settings.intelligent_planner_enabled
                        and invocation.state == "prepared"):
                    replan_ordinal = step.ordinal
                    break
                runnable.append({
                    "ordinal": step.ordinal,
                    "approved_action": bool(
                        spec.kind == "approved_action" or invocation.consequential or invocation.approval_required
                    ),
                })
            if replan_ordinal is not None:
                return {
                    "runnable": [], "completed": completed, "blocked": blocked,
                    "replan_ordinal": replan_ordinal, "cancelled": False,
                }
            if not runnable:
                return {"runnable": [], "completed": completed, "blocked": blocked, "replan_ordinal": None, "cancelled": False}
            runnable.sort(key=lambda item: item["ordinal"])
            first_action = next((item for item in runnable if item["approved_action"]), None)
            if first_action is not None:
                before = [item for item in runnable if not item["approved_action"] and item["ordinal"] < first_action["ordinal"]]
                chosen = before[:bounded] if before else [first_action]
            else:
                chosen = runnable[:bounded]
            if self.settings.agent_outcome_replan_enabled:
                chosen = chosen[:1]
            return {
                "runnable": [item["ordinal"] for item in chosen],
                "completed": completed,
                "blocked": blocked,
                "replan_ordinal": None,
                "cancelled": False,
            }

    def replace_remaining_plan(self, owner: str, run_id: str, from_ordinal: int,
                               steps: list[AgentPlanStep]) -> dict:
        if not 1 <= len(steps) <= 8 or from_ordinal - 1 + len(steps) > 8:
            raise CoworkerError("invalid_plan", "An agent plan must contain at most eight total steps.", 422)
        with self.sessions.begin() as db:
            run = self._run(db, owner, run_id, lock=True)
            if run.cancel_requested or run.state == "cancelled":
                raise CoworkerError("agent_cancelled", "This agent run was cancelled.", 409)
            # Replanning cannot replace a terminal Runtime v3 decision.
            # Preserve existing legacy replan behavior for v1/v2.
            if run.runtime_version == 3 and run.state in AGENT_TERMINAL_STATES:
                raise CoworkerError(
                    "agent_run_closed", "This terminal Runtime v3 run cannot replace its plan.", 409,
                )
            self._assert_within_deadline(run)
            if from_ordinal < 1:
                raise CoworkerError("invalid_replan", "The replan boundary is invalid.", 422)
            prior = db.scalars(select(AgentStep).where(
                AgentStep.run_id == run_id, AgentStep.ordinal < from_ordinal,
            )).all()
            if any(step.state != "completed" for step in prior):
                raise CoworkerError("invalid_replan", "Only completed steps may precede a replan.", 409)
            remaining_steps = db.scalars(select(AgentStep).where(
                AgentStep.run_id == run_id, AgentStep.ordinal >= from_ordinal,
            ).order_by(AgentStep.ordinal).with_for_update()).all()
            for step in remaining_steps:
                invocation = db.scalar(select(ToolInvocation).where(ToolInvocation.step_id == step.id).with_for_update())
                if invocation is not None and invocation.state not in {"prepared"}:
                    raise CoworkerError("replan_started_step", "A started agent step cannot be replaced.", 409)
                if invocation is not None:
                    db.delete(invocation)
                    # There is intentionally no ORM relationship here. Flush the
                    # FK child before deleting its AgentStep parent.
                    db.flush()
                db.delete(step)
                db.flush()
            run_docs = self._run_document_ids(db, run)
            seen_replan_step_keys: set[str] = set()
            for offset, planned in enumerate(steps):
                ordinal = from_ordinal + offset
                spec = tool(planned.tool)
                # Only explicitly scoped non-consequential tools may enter this run;
                # attached consequential actions use their separate approval ledger.
                if run.tool_allowlist and spec.kind != "approved_action" and spec.name not in run.tool_allowlist:
                    raise CoworkerError(
                        "agent_tool_scope",
                        "This tool is outside the recorded run scope.",
                        409,
                    )
                if not spec.enabled(self.settings):
                    raise CoworkerError("tool_not_supported", "A required Agent tool is not enabled in this runtime.", 409)
                validated = spec.validate(planned.arguments)
                step_key = spec.name + ":" + json.dumps(
                    validated.model_dump(mode="json"),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                if step_key in seen_replan_step_keys:
                    raise CoworkerError(
                        "agent_duplicate_step",
                        "An agent replan cannot contain an identical repeated tool step.",
                        422,
                    )
                seen_replan_step_keys.add(step_key)
                if hasattr(validated, "document_ids"):
                    requested = {str(value) for value in validated.document_ids}
                    if not requested.issubset(run_docs):
                        raise CoworkerError("tool_source_scope", "An agent tool can use only sources attached to this run.", 409)
                if spec.kind == "approved_action":
                    if str(validated.action_id) not in set(run.action_ids):
                        raise CoworkerError("action_scope", "This action was not attached to the agent run.", 409)
                    action = db.scalar(select(ExternalAction).where(
                        ExternalAction.id == str(validated.action_id), ExternalAction.owner_id == owner,
                    ))
                    expected = "email_send" if spec.capability == "email" else "calendar_create"
                    if action is None or action.kind != expected or action.agent_run_id != run.id:
                        raise CoworkerError("action_scope", "The approved action is not available to this agent run.", 409)
                step = AgentStep(
                    id=str(uuid4()), run_id=run.id, owner_id=owner, ordinal=ordinal,
                    tool_name=spec.name, state="planned",
                    input={"arguments": validated.model_dump(mode="json")}, output={},
                    depends_on_ordinals=self._dependency_ordinals(db, run.id, owner, ordinal, planned),
                )
                db.add(step)
                db.flush()
                db.add(ToolInvocation(
                    id=str(uuid4()), run_id=run.id, step_id=step.id, owner_id=owner,
                    tool_name=spec.name, tool_version=spec.version,
                    arguments=validated.model_dump(mode="json"), state="prepared",
                    consequential=spec.consequential, approval_required=spec.approval_required,
                ))
            self._checkpoint(
                db, run, "plan_replaced",
                resource_type="plan", resource_id=f"from:{from_ordinal}",
                evidence={"from_ordinal": from_ordinal, "step_count": len(steps)},
            )
            self._event(db, run, "planning", "replanned", f"Plan updated from step {from_ordinal}.")
            self._audit(db, owner, run.id, "agent_plan_replanned")
            return self._dto(db, run)

    def save_plan(
        self,
        owner: str,
        run_id: str,
        steps: list[AgentPlanStep],
        action_proposals: list[AgentActionProposal] | None = None,
    ) -> dict:
        if not 1 <= len(steps) <= 8:
            raise CoworkerError("invalid_plan", "An agent plan must contain between one and eight steps.", 422)
        with self.sessions.begin() as db:
            run = self._run(db, owner, run_id, lock=True)
            if run.cancel_requested or run.state == "cancelled":
                raise CoworkerError("agent_cancelled", "This agent run was cancelled.", 409)
            if run.runtime_version == 3 and run.state in AGENT_TERMINAL_STATES:
                raise CoworkerError(
                    "agent_run_closed", "This terminal Runtime v3 run cannot accept another plan.", 409,
                )
            self._assert_within_deadline(run)
            existing = db.scalar(select(func.count()).select_from(ToolInvocation).where(
                ToolInvocation.run_id == run.id, ToolInvocation.owner_id == owner,
            ))
            if existing:
                raise CoworkerError("plan_already_saved", "This agent run already has a saved plan.", 409)
            run_docs = self._run_document_ids(db, run)
            seen_step_keys: set[str] = set()
            placeholder = db.scalar(select(AgentStep).where(
                AgentStep.run_id == run.id, AgentStep.owner_id == owner, AgentStep.ordinal == 0,
            ))
            if placeholder is not None:
                db.delete(placeholder)
                db.flush()
            for ordinal, planned in enumerate(steps, 1):
                spec = tool(planned.tool)
                # Only explicitly scoped non-consequential tools may enter this run;
                # attached consequential actions use their separate approval ledger.
                if run.tool_allowlist and spec.kind != "approved_action" and spec.name not in run.tool_allowlist:
                    raise CoworkerError(
                        "agent_tool_scope",
                        "This tool is outside the recorded run scope.",
                        409,
                    )
                if not spec.enabled(self.settings):
                    raise CoworkerError("tool_not_supported", "A required Agent tool is not enabled in this runtime.", 409)
                validated = spec.validate(planned.arguments)
                step_key = spec.name + ":" + json.dumps(
                    validated.model_dump(mode="json"),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                if step_key in seen_step_keys:
                    raise CoworkerError(
                        "agent_duplicate_step",
                        "An agent plan cannot contain an identical repeated tool step.",
                        422,
                    )
                seen_step_keys.add(step_key)
                if hasattr(validated, "document_ids"):
                    requested = {str(value) for value in validated.document_ids}
                    if not requested.issubset(run_docs):
                        raise CoworkerError("tool_source_scope", "An agent tool can use only sources attached to this run.", 409)
                if spec.kind == "approved_action":
                    if str(validated.action_id) not in set(run.action_ids):
                        raise CoworkerError("action_scope", "This action was not attached to the agent run.", 409)
                    action = db.scalar(select(ExternalAction).where(
                        ExternalAction.id == str(validated.action_id), ExternalAction.owner_id == owner,
                    ))
                    expected = "email_send" if spec.capability == "email" else "calendar_create"
                    if action is None or action.kind != expected or action.agent_run_id != run.id:
                        raise CoworkerError("action_scope", "The approved action is not available to this agent run.", 409)
                step = AgentStep(
                    id=str(uuid4()), run_id=run.id, owner_id=owner, ordinal=ordinal,
                    tool_name=spec.name, state="planned",
                    input={"arguments": validated.model_dump(mode="json")}, output={},
                    depends_on_ordinals=self._dependency_ordinals(db, run.id, owner, ordinal, planned),
                )
                db.add(step)
                db.flush()
                db.add(ToolInvocation(
                    id=str(uuid4()), run_id=run.id, step_id=step.id, owner_id=owner,
                    tool_name=spec.name, tool_version=spec.version,
                    arguments=validated.model_dump(mode="json"), state="prepared",
                    consequential=spec.consequential, approval_required=spec.approval_required,
                ))
            proposals = list(action_proposals or [])
            if proposals and not self.settings.agent_action_proposals_enabled:
                raise CoworkerError(
                    "action_proposals_disabled",
                    "Agent action proposals are not enabled in this deployment.",
                    409,
                )
            if len(proposals) > 2:
                raise CoworkerError(
                    "action_proposal_limit",
                    "An agent run may suggest at most two action proposals.",
                    422,
                )
            for proposed in proposals:
                payload = proposed.payload.model_dump(mode="json")
                if (
                    payload.get("kind") == "social_publish_linkedin"
                    and not self.settings.agent_linkedin_proposals_enabled
                ):
                    raise CoworkerError(
                        "linkedin_action_proposals_disabled",
                        "LinkedIn Agent proposals are not enabled in this deployment.",
                        409,
                    )
                assert_inert_proposal_payload(
                    payload,
                    allow_linkedin_action_proposals=self.settings.agent_linkedin_proposals_enabled,
                )
                proposal_id = str(uuid4())
                db.add(ActionProposal(
                    id=proposal_id,
                    owner_id=owner,
                    agent_run_id=run.id,
                    kind=payload["kind"],
                    payload=payload,
                    rationale=proposed.rationale,
                    proposal_hash=action_proposal_hash(
                        run.id,
                        payload,
                        proposed.rationale,
                    ),
                    state="suggested",
                    expires_at=utcnow() + timedelta(hours=24),
                ))
                self._audit(
                    db,
                    owner,
                    proposal_id,
                    "agent_action_proposal_suggested",
                )
            self._checkpoint(
                db, run, "plan_saved",
                evidence={"step_count": len(steps), "runtime_version": run.runtime_version},
            )
            self._event(db, run, "planning", "planned", f"Plan saved with {len(steps)} bounded steps.")
            self._audit(db, owner, run.id, "agent_plan_saved")
            return self._dto(db, run)


    def release_unselected_actions(self, run_id: str) -> list[str]:
        """Detach only still-unapproved bound actions that the saved plan did not select."""
        with self.sessions.begin() as db:
            run = db.scalar(select(AgentRun).where(AgentRun.id == run_id).with_for_update())
            if run is None:
                raise not_found()
            referenced: set[str] = set()
            rows = db.scalars(select(ToolInvocation).where(
                ToolInvocation.run_id == run.id,
                ToolInvocation.owner_id == run.owner_id,
                ToolInvocation.consequential.is_(True),
                ToolInvocation.approval_required.is_(True),
            )).all()
            for invocation in rows:
                action_id = invocation.arguments.get("action_id") if isinstance(invocation.arguments, dict) else None
                if isinstance(action_id, str):
                    referenced.add(action_id)

            kept: list[str] = []
            released: list[str] = []
            for action_id in list(run.action_ids):
                action = db.scalar(select(ExternalAction).where(
                    ExternalAction.id == action_id,
                    ExternalAction.owner_id == run.owner_id,
                ).with_for_update())
                if action is None:
                    continue
                if (
                    action.id not in referenced
                    and action.state == "awaiting_approval"
                    and action.agent_run_id == run.id
                    and not action.agent_ready
                ):
                    action.agent_run_id = None
                    action.agent_ready = False
                    released.append(action.id)
                    self._audit(db, run.owner_id, action.id, "action.released_unselected")
                    continue
                kept.append(action.id)
            if released:
                run.action_ids = kept
                run.updated_at = utcnow()
                self._audit(db, run.owner_id, run.id, "agent_action_selection_pruned")
            return released

    def dismiss_action_proposal(
        self,
        owner: str,
        run_id: str,
        proposal_id: str,
        proposal_hash: str,
    ) -> dict:
        with self.sessions.begin() as db:
            self._run(db, owner, run_id)
            row = db.scalar(select(ActionProposal).where(
                ActionProposal.id == proposal_id,
                ActionProposal.owner_id == owner,
                ActionProposal.agent_run_id == run_id,
            ).with_for_update())
            if row is None:
                raise not_found()
            if row.proposal_hash != proposal_hash:
                raise CoworkerError(
                    "proposal_changed",
                    "This proposal changed. Review it again.",
                    409,
                )
            if row.state == "suggested" and aware(row.expires_at) <= utcnow():
                row.state = "expired"
            if row.state == "dismissed":
                return self._proposal_dto(row)
            if row.state != "suggested":
                raise CoworkerError(
                    "proposal_unavailable",
                    "This proposal can no longer be dismissed.",
                    409,
                )
            row.state = "dismissed"
            row.dismissed_at = utcnow()
            self._audit(
                db,
                owner,
                row.id,
                "agent_action_proposal_dismissed",
            )
            return self._proposal_dto(row)

    def list(self, owner: str) -> list[dict]:
        with self.sessions() as db:
            rows = db.scalars(select(AgentRun).where(
                AgentRun.owner_id == owner,
            ).order_by(AgentRun.created_at.desc()).limit(30))
            return [self._dto(db, row) for row in rows]

    def cancel(self, owner: str, run_id: str) -> dict:
        with self.sessions.begin() as db:
            return self.cancel_in_session(db, owner, run_id)

    def cancel_in_session(self, db, owner: str, run_id: str, *, nowait: bool = False) -> dict:
        """Cancel through the existing state/tool ledger inside an owned transaction.

        Account-first conversation control passes nowait to avoid holding the
        Account lock while a worker owns a child that needs an Account FK.
        """
        run = self._run(db, owner, run_id, lock=True, nowait=nowait)
        if run.state in AGENT_TERMINAL_STATES:
            return self._dto(db, run)
        run.cancel_requested = True
        for step in db.scalars(select(AgentStep).where(
            AgentStep.run_id == run.id, AgentStep.owner_id == owner,
            AgentStep.state.in_({"queued", "planned", "running", "awaiting_approval"}),
        )):
            if step.output.get("resource_type") == "browser_session":
                _settle_agent_browser_session(
                    db, owner, step.output["resource_id"], completed=False, nowait=nowait,
                )
            if step.output.get("resource_type") == "action":
                action_row = db.scalar(select(ExternalAction).where(
                    ExternalAction.id == step.output.get("resource_id"), ExternalAction.owner_id == owner,
                ).with_for_update(nowait=nowait))
                if action_row is not None and action_row.state in {"awaiting_approval", "queued"}:
                    action_row.state, action_row.finished_at = "cancelled", utcnow()
                    self._audit(db, owner, action_row.id, "action.cancelled_agent")
            if step.state == "running" and step.output.get("resource_type") == "task":
                task_row = db.scalar(select(Task).where(
                    Task.id == step.output.get("resource_id"), Task.owner_id == owner,
                ).with_for_update(nowait=nowait))
                if task_row is not None and task_row.state not in {"completed", "failed", "cancelled", "needs_input"}:
                    task_row.cancel_requested = True
            step.state = "cancelled"
            step.finished_at = utcnow()
        self._event(db, run, "cancelled", "cancelled", "Agent run cancelled.")
        # Cancelled queued runs must not be admitted by a still-pending outbox.
        outbox = db.get(AgentOutbox, run.id)
        if outbox is not None:
            outbox.delivered = True
        self._audit(db, owner, run.id, "agent_run_cancelled")
        return self._dto(db, run)

    def tools(self) -> list[dict]:
        if not self.settings.agent_runtime_enabled:
            return []
        return available_tools(self.settings)


    # Trusted worker/dispatcher boundary.
    def claim_outbox(
        self, limit: int = 10, *, worker_id: str | None = None,
        run_ids: list[str] | None = None,
    ) -> list[str]:
        # Agent dispatch must be attributable to a live registered worker.
        if worker_id is None or run_ids == []:
            return []
        with self.sessions.begin() as db:
            now = utcnow()
            worker = lock_running_worker(
                db,
                worker_id=worker_id,
                task_queue=self.settings.task_queue,
                now=now,
                heartbeat_ttl_seconds=WORKER_HEARTBEAT_TTL_SECONDS,
            )
            if worker is None:
                return []
            query = select(AgentOutbox).where(
                AgentOutbox.delivered.is_(False),
                or_(AgentOutbox.lease_until.is_(None), AgentOutbox.lease_until < now),
            )
            if run_ids is not None:
                query = query.where(AgentOutbox.run_id.in_(run_ids))
            rows = db.scalars(
                query.limit(limit).with_for_update(skip_locked=True)
            ).all()
            for row in rows:
                row.lease_until = now + timedelta(seconds=30)
                row.attempts += 1
                add_worker_claim(
                    db, worker=worker, claim_type="agent_dispatch",
                    resource_id=row.run_id, now=now,
                )
            return [row.run_id for row in rows]

    def delivered(self, run_id: str):
        with self.sessions.begin() as db:
            row = db.get(AgentOutbox, run_id)
            if row is not None:
                row.delivered = True

    def owner_for_cleanup(self, run_id: str) -> str:
        """Resolve only trusted worker ownership; revocation must not block cleanup."""
        with self.sessions() as db:
            owner = db.scalar(select(AgentRun.owner_id).where(AgentRun.id == run_id))
            if owner is None:
                raise not_found()
            return owner

    def worker_run(self, run_id: str) -> dict:
        with self.sessions() as db:
            run = db.get(AgentRun, run_id)
            if run is None:
                raise not_found()
            require_admitted_conversation_run_sources(db, run)
            documents = list(db.scalars(select(DocumentVersion.document_id).where(
                DocumentVersion.id.in_(run.input_versions), DocumentVersion.owner_id == run.owner_id,
            ))) if run.input_versions else []
            action_rows = {action.id: action for action in db.scalars(select(ExternalAction).where(
                ExternalAction.id.in_(run.action_ids), ExternalAction.owner_id == run.owner_id,
            ))} if run.action_ids else {}
            return {
                "id": run.id, "owner_id": run.owner_id, "goal": run.goal,
                "persistent_goal_id": run.goal_id, "persistent_goal_revision": run.goal_revision,
                "output_language": run.output_language, "document_ids": documents,
                "artifact_ids": list(run.input_artifacts or []),
                "project_context": dict(run.project_context or {}),
            "reviewed_brief": dict(run.reviewed_brief or {}),
                "steering_revision": run.steering_revision,
                "steering_instructions": list(run.steering_instructions or []),
                "tool_allowlist": list(run.tool_allowlist or []),
                "actions": [{"id": action_rows[action_id].id, "kind": action_rows[action_id].kind,
                             "state": action_rows[action_id].state}
                            for action_id in run.action_ids if action_id in action_rows],
                "state": run.state, "phase": run.phase, "cancel_requested": run.cancel_requested,
                "runtime_version": run.runtime_version,
            }

    def handoff_context(self, owner: str, run_id: str, step_id: str) -> dict:
        if not self.settings.agent_handoffs_enabled:
            return {"sources": [], "provenance": []}
        with self.sessions() as db:
            current = db.scalar(select(AgentStep).where(
                AgentStep.id == step_id,
                AgentStep.run_id == run_id,
                AgentStep.owner_id == owner,
            ))
            if current is None:
                raise CoworkerError("handoff_scope", "The agent handoff step is not available.", 409)
            prior_steps = db.scalars(select(AgentStep).where(
                AgentStep.run_id == run_id,
                AgentStep.owner_id == owner,
                AgentStep.ordinal < current.ordinal,
                AgentStep.state == "completed",
            ).order_by(AgentStep.ordinal.desc())).all()
            source_limit = (
                min(self.settings.max_agent_handoff_sources, 2)
                if self.settings.agent_multi_handoffs_enabled else 1
            )
            remaining = self.settings.max_agent_handoff_bytes
            sources = []
            provenance = []
            for prior in prior_steps:
                if len(sources) >= source_limit or remaining <= 0:
                    break
                invocation = db.scalar(select(ToolInvocation).where(
                    ToolInvocation.step_id == prior.id,
                    ToolInvocation.owner_id == owner,
                    ToolInvocation.state == "completed",
                    ToolInvocation.consequential.is_(False),
                    ToolInvocation.approval_required.is_(False),
                ))
                if invocation is None:
                    continue
                receipt = db.scalar(select(ToolReceipt).where(
                    ToolReceipt.invocation_id == invocation.id,
                    ToolReceipt.owner_id == owner,
                    ToolReceipt.status == "completed",
                    ToolReceipt.resource_type == "task",
                ))
                if receipt is None or not receipt.resource_id:
                    continue
                task = db.scalar(select(Task).where(
                    Task.id == receipt.resource_id,
                    Task.owner_id == owner,
                    Task.agent_run_id == run_id,
                    Task.agent_step_id == prior.id,
                ))
                if task is None or task.state not in {"completed", "needs_input"}:
                    raise CoworkerError("handoff_scope", "The upstream agent task could not be verified.", 409)
                draft = db.get(Step, (task.id, "draft"))
                if draft is None or not isinstance(draft.output.get("draft"), dict):
                    raise CoworkerError("handoff_missing", "The upstream agent result could not be recovered.", 409)
                raw = json.dumps(
                    draft.output["draft"], ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
                truncated = len(raw) > remaining
                text_value = raw[:remaining].decode("utf-8", errors="ignore")
                if not text_value:
                    break
                if truncated:
                    marker = "\n[handoff truncated]"
                    marker_bytes = marker.encode("utf-8")
                    if len(text_value.encode("utf-8")) + len(marker_bytes) <= remaining:
                        text_value += marker
                text_bytes = text_value.encode("utf-8")
                remaining -= len(text_bytes)
                source_id = "agent-step-" + invocation.id
                sources.append({
                    "id": source_id,
                    "label": f"Prior {invocation.tool_name} result",
                    "text": text_value,
                    "sha256": hashlib.sha256(text_bytes).hexdigest(),
                    "upstream_sha256": hashlib.sha256(raw).hexdigest(),
                    "agent_invocation_id": invocation.id,
                    "task_id": task.id,
                    "tool": invocation.tool_name,
                })
                provenance.append({
                    "invocation_id": invocation.id,
                    "task_id": task.id,
                    "tool": invocation.tool_name,
                    "ordinal": prior.ordinal,
                    "truncated": truncated,
                })
            sources.reverse()
            provenance.reverse()
            return {"sources": sources, "provenance": provenance}

    def invocation_for_step(self, run_id: str, ordinal: int) -> dict:
        with self.sessions() as db:
            row = db.execute(select(ToolInvocation, AgentStep).join(
                AgentStep, AgentStep.id == ToolInvocation.step_id,
            ).where(
                ToolInvocation.run_id == run_id,
                AgentStep.ordinal == ordinal,
            )).first()
            if row is None:
                raise CoworkerError("agent_step_missing", "The planned agent step could not be recovered.", 409)
            invocation, step = row
            return {
                "id": invocation.id, "run_id": invocation.run_id, "step_id": step.id,
                "ordinal": step.ordinal, "tool": invocation.tool_name,
                "arguments": invocation.arguments, "state": invocation.state,
                "consequential": invocation.consequential,
                "approval_required": invocation.approval_required,
            }

    def verified_observations(self, owner: str, run_id: str) -> list[dict]:
        """Return bounded, owner-scoped evidence from persisted receipts only."""
        with self.sessions() as db:
            run = self._run(db, owner, run_id)
            rows = db.execute(select(AgentStep, ToolInvocation, ToolReceipt).join(
                ToolInvocation, ToolInvocation.step_id == AgentStep.id,
            ).join(
                ToolReceipt, ToolReceipt.invocation_id == ToolInvocation.id,
            ).where(
                AgentStep.run_id == run.id,
                AgentStep.owner_id == owner,
                ToolInvocation.owner_id == owner,
                ToolReceipt.owner_id == owner,
                ToolReceipt.status == "completed",
            ).order_by(AgentStep.ordinal)).all()
            result = []
            for step, invocation, receipt in rows[:8]:
                summary = receipt.summary if isinstance(receipt.summary, dict) else {}
                safe_summary = {
                    key: summary[key]
                    for key in (
                        "task_state", "artifact_count", "has_missing_information",
                        "action_state", "provider_confirmed",
                        "sandbox_state", "exit_code", "stdout_excerpt", "stderr_excerpt",
                        "stdout_sha256", "stderr_sha256", "sandbox_destroyed", "output_trust",
                        "artifact_id", "artifact_sha256",
                        "browser_state", "observation_scope", "observation_trust",
                        "source_url", "source_sha256", "capture_time",
                        "untrusted_page_title", "untrusted_page_text_excerpt",
                        "source_byte_size", "source_truncated", "source_deleted", "submission_performed",
                    )
                    if key in summary and isinstance(summary[key], (str, int, bool, type(None)))
                }
                if receipt.resource_type == "task" and receipt.resource_id:
                    task = db.scalar(select(Task).where(
                        Task.id == receipt.resource_id,
                        Task.owner_id == owner,
                        Task.agent_run_id == run.id,
                        Task.agent_step_id == step.id,
                    ))
                    draft = db.get(Step, (task.id, "draft")) if task is not None else None
                    if task is not None and draft is not None and isinstance(draft.output.get("draft"), dict):
                        encoded = json.dumps(
                            draft.output["draft"], ensure_ascii=False, sort_keys=True, separators=(",", ":")
                        )
                        safe_summary["result_excerpt"] = encoded[:1800]
                        if step.input.get("reviewed_deliverable"):
                            safe_summary["deliverable"] = step.input["reviewed_deliverable"]
                            safe_summary["output_language"] = task.output_language
                status = (
                    "provider_confirmed"
                    if receipt.resource_type == "action" and safe_summary.get("provider_confirmed") is True
                    else "needs_input"
                    if safe_summary.get("has_missing_information") is True
                    else "completed"
                )
                result.append({
                    "ordinal": step.ordinal,
                    "tool": invocation.tool_name,
                    "status": status,
                    "resource_type": receipt.resource_type,
                    "summary": safe_summary,
                })
            return result

    def assert_within_deadline(self, run_id: str) -> None:
        with self.sessions() as db:
            run = db.get(AgentRun, run_id)
            if run is None:
                raise not_found()
            self._assert_within_deadline(run)

    def assert_v3_within_deadline(self, run_id: str) -> None:
        self.assert_within_deadline(run_id)

    def v3_remaining_budget(self, run_id: str) -> dict:
        with self.sessions() as db:
            run = db.get(AgentRun, run_id)
            if run is None:
                raise not_found()
            step_count = db.scalar(select(func.count()).select_from(ToolInvocation).where(
                ToolInvocation.run_id == run.id,
            ))
            planner_remaining = max(0, self.settings.agent_v3_planner_token_budget - run.planner_tokens)
            goal_remaining = self._goal_planner_tokens_remaining(db, run)
            if goal_remaining is not None:
                planner_remaining = min(planner_remaining, goal_remaining)
            return {
                "tool_steps_remaining": max(
                    0,
                    min(AGENT_MAX_TOOL_STEPS, self.settings.max_agent_tool_calls_per_run)
                    - int(step_count or 0),
                ),
                "planner_calls_remaining": max(
                    0, self.settings.max_agent_v3_planner_calls - run.planner_calls
                ),
                "planner_tokens_remaining": planner_remaining,
            }

    def v3_activity_result(self, run_id: str, activity_key: str) -> dict | None:
        identity = hashlib.sha256(activity_key.encode("utf-8")).hexdigest()
        with self.sessions() as db:
            row = db.scalar(select(AgentCheckpoint).where(
                AgentCheckpoint.run_id == run_id,
                AgentCheckpoint.checkpoint_key == f"v3_activity_result:0:{identity}",
            ))
            return dict(row.evidence["result"]) if row is not None else None

    def block_v3_unavailable_tools(self, run_id: str, *, activity_key: str | None = None) -> dict:
        """Atomically persist a no-tool terminal result for one logical v3 activity.

        An already-committed result may be replayed by the same activity. A
        competing cancellation or terminal transition must never be overwritten
        or misreported as this activity's result.
        """
        identity = hashlib.sha256(activity_key.encode("utf-8")).hexdigest() if activity_key else None
        with self.sessions.begin() as db:
            run = db.scalar(select(AgentRun).where(AgentRun.id == run_id).with_for_update())
            if run is None:
                raise not_found()
            if run.runtime_version != 3:
                raise CoworkerError("runtime_version", "This run is not assigned to Agent Runtime v3.", 409)
            if run.cancel_requested or run.state == "cancelled":
                raise CoworkerError("agent_cancelled", "This agent run was cancelled.", 409)
            if identity:
                existing = db.scalar(select(AgentCheckpoint).where(
                    AgentCheckpoint.run_id == run_id,
                    AgentCheckpoint.checkpoint_key == f"v3_activity_result:0:{identity}",
                ))
                if existing is not None:
                    # A competing attempt may have committed the result before
                    # the deadline elapsed; never create a second terminal event.
                    return dict(existing.evidence["result"])
            self._assert_within_deadline(run)
            if run.state in AGENT_TERMINAL_STATES:
                raise CoworkerError(
                    "agent_run_closed", "A different terminal transition already closed this Agent run.", 409,
                )
            require_admitted_conversation_run_sources(db, run)
            message = "No registered tool is currently available for this bounded run."
            self._event(db, run, "blocked", "blocked", message)
            self._audit(db, run.owner_id, run.id, "agent_run_blocked")
            result = {"decision": "blocked"}
            if identity:
                self._checkpoint(
                    db, run, "v3_activity_result", resource_id=identity,
                    evidence={"result": result},
                )
            return result

    def commit_v3_decision(
        self, run_id: str, decision: AgentV3Decision, *, activity_key: str | None,
        planner_call: int, model: str, prompt_sha256: str, tool_schema_sha256: str,
        observation_count: int, total_tokens: int | None, cost_microusd: int | None,
        memory_repository, context_sources: dict, expected_steering_revision: int | None = None,
        latency_ms: int | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
    ) -> dict:
        """Commit a decision, its local effects and retry result as one run transaction.

        Provider inference happens outside this transaction. An interrupted uncommitted
        attempt may infer again within its budget; committed work is replayed exactly.
        """
        identity = hashlib.sha256(activity_key.encode("utf-8")).hexdigest() if activity_key else None
        with self.sessions.begin() as db:
            run = db.scalar(select(AgentRun).where(AgentRun.id == run_id).with_for_update())
            if run is None:
                raise not_found()
            if run.cancel_requested or run.state == "cancelled":
                raise CoworkerError("agent_cancelled", "This agent run was cancelled.", 409)
            if identity:
                existing = db.scalar(select(AgentCheckpoint).where(
                    AgentCheckpoint.run_id == run_id,
                    AgentCheckpoint.checkpoint_key == f"v3_activity_result:0:{identity}",
                ))
                if existing is not None:
                    # A concurrent attempt may have inferred too; charge that actual
                    # attempt while reusing the winning local decision and effects.
                    self.settle_planner_capacity(
                        run_id, planner_call, total_tokens, cost_microusd,
                        input_tokens=input_tokens, output_tokens=output_tokens, _db=db,
                    )
                    return dict(existing.evidence["result"])
            if (
                expected_steering_revision is not None
                and run.steering_revision != expected_steering_revision
            ):
                raise CoworkerError(
                    "agent_steering_changed",
                    "A newer user instruction arrived while the planner was working; replan before committing.",
                    409,
                )
            self.record_v3_decision(
                run_id, decision, planner_call=planner_call, model=model,
                prompt_sha256=prompt_sha256, tool_schema_sha256=tool_schema_sha256,
                observation_count=observation_count, total_tokens=total_tokens,
                cost_microusd=cost_microusd, latency_ms=latency_ms, _db=db,
            )
            run.planner_mode = "v3"
            if decision.memory_proposal is not None:
                memory_repository.propose_from_agent(
                    run.owner_id, run_id, decision.memory_proposal, context_sources, _db=db,
                )
            result = {"decision": decision.decision}
            if decision.decision == "next_step":
                result["ordinal"] = self.append_v3_step(
                    run.owner_id, run_id, decision.tool, decision.objective,
                    output_language=decision.output_language, _db=db,
                )
            elif decision.decision == "complete":
                if not self.v3_can_complete(run_id, _db=db):
                    raise CoworkerError("agent_unverified_completion", "Runtime v3 requested completion without verified tool receipts.", 409)
            elif decision.decision in {"needs_input", "blocked"}:
                self.v3_terminal(run_id, decision.decision, decision.message, _db=db)
            elif decision.decision == "awaiting_approval":
                if not self.v3_approval_waiting(run_id, _db=db):
                    raise CoworkerError("approval_state_unverified", "Runtime v3 cannot claim an approval wait without a persisted waiting action.", 409)
            else:
                result["wait_seconds"] = int(decision.wait_seconds)
            self.settle_planner_capacity(
                run_id, planner_call, total_tokens, cost_microusd,
                input_tokens=input_tokens, output_tokens=output_tokens, _db=db,
            )
            if identity:
                self._checkpoint(db, run, "v3_activity_result", resource_id=identity, evidence={"result": result})
            return result

    def append_v3_step(
        self, owner: str, run_id: str, tool_name: str, objective: str, *,
        output_language: str | None = None, _db=None,
    ) -> int:
        """Translate one model-selected registered tool into server-owned arguments."""
        from .agent_planner import action_selection_candidates, exact_user_python_source, explicit_browser_url, intelligent_tool_names

        with (nullcontext(_db) if _db is not None else self.sessions.begin()) as db:
            run = self._run(db, owner, run_id, lock=True)
            if run.runtime_version != 3:
                raise CoworkerError("runtime_version", "This run is not assigned to Agent Runtime v3.", 409)
            if run.cancel_requested or run.state == "cancelled":
                raise CoworkerError("agent_cancelled", "This agent run was cancelled.", 409)
            if run.state in AGENT_TERMINAL_STATES:
                raise CoworkerError(
                    "agent_run_closed", "This terminal Runtime v3 run cannot accept new tool steps.", 409,
                )
            self._assert_within_deadline(run)
            placeholder = db.scalar(select(AgentStep).where(
                AgentStep.run_id == run.id, AgentStep.owner_id == owner, AgentStep.ordinal == 0,
            ))
            if placeholder is not None:
                db.delete(placeholder)
                db.flush()
            existing = db.scalar(select(func.count()).select_from(ToolInvocation).where(
                ToolInvocation.run_id == run.id,
            ))
            tool_limit = min(AGENT_MAX_TOOL_STEPS, self.settings.max_agent_tool_calls_per_run)
            if existing >= tool_limit:
                raise CoworkerError("agent_step_limit", "This agent run reached its tool-step limit.", 429)
            action_rows = {action.id: action for action in db.scalars(select(ExternalAction).where(
                ExternalAction.id.in_(run.action_ids), ExternalAction.owner_id == owner,
            ))} if run.action_ids else {}
            actions = [{
                "id": action_rows[action_id].id,
                "kind": action_rows[action_id].kind,
                "state": action_rows[action_id].state,
            } for action_id in run.action_ids if action_id in action_rows]
            allowed = set(intelligent_tool_names(
                self.settings,
                actions,
                goal=run.goal,
                runtime_version=run.runtime_version,
                tool_allowlist=list(run.tool_allowlist or []),
            ))
            if tool_name not in allowed:
                raise CoworkerError("planner_tool_scope", "The planner selected a tool outside the allowed registry.", 409)

            candidates = action_selection_candidates(actions) if self.settings.agent_action_selection_enabled else {}
            selected = candidates.get(tool_name)
            if selected is not None:
                actual_name = "email.send" if selected["kind"] == "email_send" else "calendar.create"
                arguments = {"action_id": selected["id"]}
            else:
                actual_name = tool_name
                if actual_name == "browser.read":
                    url = explicit_browser_url(run.goal)
                    if url is None:
                        raise CoworkerError(
                            "planner_tool_scope",
                            "Browser reading requires one explicit safe HTTPS URL in the user request.",
                            409,
                        )
                    arguments = {"url": url, "purpose": "research"}
                elif actual_name == "sandbox.execute_python":
                    source = exact_user_python_source(run.goal, self.settings)
                    if source is None:
                        raise CoworkerError(
                            "planner_tool_scope",
                            "Sandbox execution requires one exact user-supplied fenced Python block.",
                            409,
                        )
                    arguments = {"source": source}
                else:
                    run_docs = list(self._run_document_ids(db, run))
                    arguments = {
                        "instruction": objective,
                        "notes": run.goal if actual_name == "report.create" else "",
                        "document_ids": run_docs,
                        "output_language": output_language or run.output_language,
                    }
                    if actual_name == "research.search":
                        arguments["query"] = objective[:400]
                        arguments["time_range"] = "any"

            spec = tool(actual_name)
            if output_language is not None and spec.kind != "task":
                raise CoworkerError(
                    "planner_tool_scope",
                    "A per-step output language is allowed only for content-generation tasks.",
                    409,
                )
            if not spec.enabled(self.settings):
                raise CoworkerError("tool_not_supported", "A required Agent tool is not enabled in this runtime.", 409)
            # Language selections are part of the reviewed, durable task contract.
            raw_brief = (run.reviewed_brief or {}).get("brief")
            brief = TaskBrief.model_validate(raw_brief) if raw_brief else None
            bound_deliverable = None
            if brief is not None and brief.deliverable_languages and spec.kind == "task":
                if objective in brief.deliverables:
                    bound_deliverable = objective
                    expected_language = brief.deliverable_languages.get(objective, run.output_language)
                    if output_language is not None and output_language.lower() != expected_language.lower():
                        raise CoworkerError("reviewed_language_mismatch", "The selected language differs from the reviewed deliverable.", 409)
                    if actual_name == "report.create" and len(brief.deliverables) > 1:
                        raise CoworkerError("reviewed_deliverable_scope", "Use separate tools for separately reviewed deliverables.", 409)
                    previous = db.scalars(select(AgentStep).where(
                        AgentStep.run_id == run.id, AgentStep.owner_id == owner,
                    )).all()
                    if any(item.input.get("reviewed_deliverable") == objective for item in previous):
                        raise CoworkerError("reviewed_deliverable_duplicate", "This deliverable already has a durable step.", 409)
                    arguments["output_language"] = expected_language
                elif spec.skill_id != "research":
                    raise CoworkerError("reviewed_deliverable_scope", "Select an exact reviewed deliverable name.", 409)
            validated = spec.validate(arguments)
            normalized_arguments = validated.model_dump(mode="json")
            prior_invocations = db.scalars(select(ToolInvocation).where(
                ToolInvocation.run_id == run.id,
                ToolInvocation.owner_id == owner,
                ToolInvocation.tool_name == spec.name,
            )).all()
            if any(item.arguments == normalized_arguments for item in prior_invocations):
                raise CoworkerError(
                    "agent_loop_detected",
                    "The planner repeated an identical tool step; the bounded run was stopped to prevent a loop.",
                    409,
                )
            ordinal = int(existing or 0) + 1
            planned = AgentPlanStep(tool=actual_name, arguments=normalized_arguments)
            step = AgentStep(
                id=str(uuid4()), run_id=run.id, owner_id=owner, ordinal=ordinal,
                tool_name=spec.name, state="planned",
                input={"arguments": normalized_arguments, "v3_objective": objective,
                       **({"reviewed_deliverable": bound_deliverable} if bound_deliverable is not None else {})},
                output={},
                depends_on_ordinals=self._dependency_ordinals(db, run.id, owner, ordinal, planned),
            )
            db.add(step); db.flush()
            db.add(ToolInvocation(
                id=str(uuid4()), run_id=run.id, step_id=step.id, owner_id=owner,
                tool_name=spec.name, tool_version=spec.version,
                arguments=normalized_arguments, state="prepared",
                consequential=spec.consequential, approval_required=spec.approval_required,
            ))
            self._event(db, run, "planning", "v3_decision", f"Runtime v3 selected bounded step {ordinal}.")
            return ordinal

    def record_v3_decision(
        self,
        run_id: str,
        decision: AgentV3Decision,
        *,
        planner_call: int,
        model: str,
        prompt_sha256: str,
        tool_schema_sha256: str,
        observation_count: int,
        total_tokens: int | None,
        cost_microusd: int | None,
        latency_ms: int | None = None,
        _db=None,
    ) -> None:
        with (nullcontext(_db) if _db is not None else self.sessions.begin()) as db:
            run = db.scalar(select(AgentRun).where(AgentRun.id == run_id).with_for_update())
            if run is None:
                raise not_found()
            if run.runtime_version != 3:
                raise CoworkerError("runtime_version", "This run is not assigned to Agent Runtime v3.", 409)
            existing = db.scalar(select(AgentDecision).where(
                AgentDecision.run_id == run.id,
                AgentDecision.planner_call == planner_call,
            ))
            if existing is not None:
                # Preserve idempotent replay of a decision committed before cancellation.
                return
            # The planner response may have been produced while this run was active,
            # then arrive after cancellation or another terminal transition. The run
            # row lock makes this check atomic with cancel()/terminal-state changes.
            if run.cancel_requested or run.state in AGENT_TERMINAL_STATES:
                raise CoworkerError(
                    "agent_cancelled",
                    "The Agent run is no longer active.",
                    409,
                )
            # The provider runs outside this transaction. A reservation made
            # before the deadline never authorizes a late *new* decision;
            # duplicate committed planner calls returned above stay replayable.
            self._assert_within_deadline(run)
            # Inference may outlive the selected document, original message,
            # or explicitly pinned memory version. Recheck before retaining a
            # *new* model decision; already-committed decisions replay above.
            require_admitted_conversation_run_sources(db, run)
            require_admitted_briefing_sources(db, run, self.settings, lock_owner=True)
            project_context = run.project_context or {}
            if "memory_pins" in project_context:
                # Import locally to preserve the existing repository dependency
                # direction. Empty selections remain valid with memory disabled.
                from .memory_repository import require_current_memory_pins
                require_current_memory_pins(
                    db, run.owner_id, run.workspace_id,
                    project_context["memory_pins"], self.settings,
                )
            sequence = db.scalar(select(func.count()).select_from(AgentDecision).where(
                AgentDecision.run_id == run.id,
            )) + 1
            db.add(AgentDecision(
                run_id=run.id, sequence=sequence, owner_id=run.owner_id,
                planner_call=planner_call, decision_type=decision.decision,
                payload=decision.model_dump(mode="json", exclude_none=True),
                model=model[:120], prompt_sha256=prompt_sha256,
                tool_schema_sha256=tool_schema_sha256,
                observation_count=observation_count,
                total_tokens=total_tokens, cost_microusd=cost_microusd,
                latency_ms=(max(0, int(latency_ms)) if isinstance(latency_ms, int) else None),
            ))
            self._checkpoint(
                db, run, "analysis_decision",
                resource_type="planner", resource_id=str(planner_call),
                evidence={
                    "decision": decision.decision,
                    "planner_call": planner_call,
                    "observation_count": observation_count,
                },
            )
            self._audit(db, run.owner_id, run.id, "agent_v3_decision_recorded")

    def v3_can_complete(self, run_id: str, *, _db=None) -> bool:
        with (nullcontext(_db) if _db is not None else self.sessions()) as db:
            run = db.get(AgentRun, run_id)
            if run is None:
                raise not_found()
            invocations = db.scalar(select(func.count()).select_from(ToolInvocation).where(
                ToolInvocation.run_id == run.id,
            ))
            if not invocations:
                return False
            incomplete = db.scalar(select(func.count()).select_from(ToolInvocation).where(
                ToolInvocation.run_id == run.id, ToolInvocation.state != "completed",
            ))
            receipt_rows = db.scalars(select(ToolReceipt).where(
                ToolReceipt.run_id == run.id, ToolReceipt.status == "completed",
            )).all()
            if len(receipt_rows) != invocations:
                return False
            for receipt in receipt_rows:
                summary = receipt.summary if isinstance(receipt.summary, dict) else {}
                if summary.get("has_missing_information") is True:
                    return False
                if receipt.resource_type == "action" and summary.get("provider_confirmed") is not True:
                    return False
            raw_brief = (run.reviewed_brief or {}).get("brief")
            brief = TaskBrief.model_validate(raw_brief) if raw_brief else None
            if brief is not None and brief.deliverable_languages:
                verified = set()
                for receipt in receipt_rows:
                    invocation = db.get(ToolInvocation, receipt.invocation_id)
                    step = db.get(AgentStep, invocation.step_id) if invocation is not None else None
                    name = step.input.get("reviewed_deliverable") if step is not None else None
                    if name not in brief.deliverables:
                        continue
                    task = db.get(Task, receipt.resource_id) if receipt.resource_type == "task" else None
                    expected = brief.deliverable_languages.get(name, run.output_language)
                    if (name in verified or receipt.owner_id != run.owner_id or
                            invocation.owner_id != run.owner_id or step.owner_id != run.owner_id or
                            invocation.run_id != run.id or step.run_id != run.id or
                            task is None or task.owner_id != run.owner_id or task.agent_run_id != run.id or
                            task.agent_step_id != step.id or task.state != "completed" or
                            task.output_language.lower() != expected.lower()):
                        return False
                    count = receipt.summary.get("artifact_count") if isinstance(receipt.summary, dict) else None
                    if type(count) is not int or count < 1:
                        return False
                    persisted = db.scalar(select(func.count()).select_from(Artifact).where(
                        Artifact.task_id == task.id, Artifact.owner_id == run.owner_id,
                    ))
                    if persisted != count:
                        return False
                    verified.add(name)
                if verified != set(brief.deliverables):
                    return False
            return incomplete == 0

    def v3_terminal(self, run_id: str, state: str, message: str, *, _db=None) -> None:
        if state not in {"needs_input", "blocked"}:
            raise CoworkerError("agent_state", "Unsupported Runtime v3 terminal state.", 422)
        with (nullcontext(_db) if _db is not None else self.sessions.begin()) as db:
            run = db.scalar(select(AgentRun).where(AgentRun.id == run_id).with_for_update())
            if run is None:
                raise not_found()
            if run.state in {"completed", "failed", "cancelled", "needs_input", "blocked"}:
                return
            self._event(db, run, state, state, message[:300])
            self._audit(db, run.owner_id, run.id, f"agent_run_{state}")

    def v3_approval_waiting(self, run_id: str, *, _db=None) -> bool:
        with (nullcontext(_db) if _db is not None else self.sessions()) as db:
            return db.scalar(select(func.count()).select_from(ToolInvocation).where(
                ToolInvocation.run_id == run_id,
                ToolInvocation.state == "awaiting_approval",
            )) > 0

    def _require_selected_memory_for_new_effect(self, db, run: AgentRun) -> None:
        # Conversation source selection predates explicit memory pins and is
        # independently revalidated for legacy admitted runs as well.
        require_admitted_conversation_run_sources(db, run)
        require_admitted_briefing_sources(db, run, self.settings, lock_owner=True)
        context = run.project_context or {}
        reviewed = run.reviewed_brief or {}
        if "memory_pins" not in context and reviewed.get("schema_version") != MEMORY_BOUND_BRIEF_VERSION:
            return  # Legacy runs retain their original namespace semantics.
        # The caller already holds the run lock, matching planner commit.
        # Use the same row locks as planner and child-task publication. A
        # successful earlier inference/receipt does not grant fresh authority
        # after a selected fact is corrected, deleted or expired.
        from .memory_repository import require_current_memory_pins
        require_current_memory_pins(db, run.owner_id, run.workspace_id,
                                    context.get("memory_pins"), self.settings)

    def begin_invocation(self, run_id: str, ordinal: int):
        with self.sessions.begin() as db:
            run = db.scalar(select(AgentRun).where(AgentRun.id == run_id).with_for_update())
            if run is None:
                raise not_found()
            if run.cancel_requested or run.state == "cancelled":
                raise CoworkerError("agent_cancelled", "This agent run was cancelled.", 409)
            if run.runtime_version == 3 and run.state in AGENT_TERMINAL_STATES:
                raise CoworkerError(
                    "agent_run_closed", "This terminal Runtime v3 run cannot start a tool invocation.", 409,
                )
            self._assert_within_deadline(run)
            step = db.scalar(select(AgentStep).where(
                AgentStep.run_id == run_id, AgentStep.ordinal == ordinal,
            ).with_for_update())
            invocation = db.scalar(select(ToolInvocation).where(
                ToolInvocation.step_id == step.id,
            ).with_for_update()) if step is not None else None
            if step is None or invocation is None:
                raise CoworkerError("agent_step_missing", "The planned agent step could not be recovered.", 409)
            if invocation.state == "completed":
                return
            if invocation.consequential or invocation.approval_required:
                raise CoworkerError("approval_required", "This agent runtime cannot execute consequential tools yet.", 409)
            self._require_selected_memory_for_new_effect(db, run)
            now = utcnow()
            invocation.state = "running"
            invocation.started_at = invocation.started_at or now
            step.state = "running"
            step.started_at = step.started_at or now
            self._checkpoint(
                db, run, "tool_call_started",
                step=step, invocation=invocation,
                evidence={"tool": invocation.tool_name, "consequential": False},
            )
            self._event(db, run, "running", f"step_{ordinal}", f"Running agent step {ordinal}.")

    def step_resource(self, run_id: str, ordinal: int) -> dict | None:
        with self.sessions() as db:
            step = db.scalar(select(AgentStep).where(
                AgentStep.run_id == run_id, AgentStep.ordinal == ordinal,
            ))
            return dict(step.output) if step is not None and step.output else None

    def link_invocation_resource(self, run_id: str, ordinal: int, resource_type: str, resource_id: str):
        with self.sessions.begin() as db:
            # Match cancel_in_session's run -> step locking order.
            run = db.scalar(select(AgentRun).where(
                AgentRun.id == run_id,
            ).with_for_update())
            if run is None or run.cancel_requested or run.state in AGENT_TERMINAL_STATES:
                raise CoworkerError("agent_cancelled", "The Agent run is no longer active.", 409)
            step = db.scalar(select(AgentStep).where(
                AgentStep.run_id == run_id, AgentStep.ordinal == ordinal,
            ).with_for_update())
            if step is None:
                raise CoworkerError("agent_step_missing", "The planned agent step could not be recovered.", 409)
            step.output = {"resource_type": resource_type, "resource_id": resource_id}
            invocation = db.scalar(select(ToolInvocation).where(
                ToolInvocation.step_id == step.id,
            ))
            if run is not None and invocation is not None:
                self._checkpoint(
                    db, run, "tool_resource_linked",
                    step=step, invocation=invocation,
                    resource_type=resource_type, resource_id=resource_id,
                )

    def record_tool_retry(self, run_id: str, ordinal: int, attempt: int, error_code: str) -> None:
        with self.sessions.begin() as db:
            run = db.scalar(select(AgentRun).where(AgentRun.id == run_id).with_for_update())
            step = db.scalar(select(AgentStep).where(
                AgentStep.run_id == run_id, AgentStep.ordinal == ordinal,
            ))
            invocation = db.scalar(select(ToolInvocation).where(
                ToolInvocation.step_id == step.id,
            )) if step is not None else None
            if run is None or step is None or invocation is None:
                raise CoworkerError("agent_step_missing", "The planned agent step could not be recovered.", 409)
            self._checkpoint(
                db,
                run,
                "tool_retry",
                step=step,
                invocation=invocation,
                resource_type="invocation",
                resource_id=f"{invocation.id}:{attempt}",
                evidence={"attempt": attempt, "error_code": error_code[:60]},
            )
            self._audit(db, run.owner_id, run.id, "agent_tool_retry_recorded")

    def action_waiting(self, run_id: str, ordinal: int, action_id: str, action_state: str):
        with self.sessions.begin() as db:
            run = db.scalar(select(AgentRun).where(AgentRun.id == run_id).with_for_update())
            step = db.scalar(select(AgentStep).where(
                AgentStep.run_id == run_id, AgentStep.ordinal == ordinal,
            ).with_for_update())
            invocation = db.scalar(select(ToolInvocation).where(
                ToolInvocation.step_id == step.id,
            ).with_for_update()) if step is not None else None
            if run is None or step is None or invocation is None:
                raise CoworkerError("agent_step_missing", "The planned agent step could not be recovered.", 409)
            if run.cancel_requested or run.state == "cancelled":
                raise CoworkerError("agent_cancelled", "This agent run was cancelled.", 409)
            if run.runtime_version == 3 and run.state in AGENT_TERMINAL_STATES:
                raise CoworkerError(
                    "agent_run_closed", "This terminal Runtime v3 run cannot re-arm an action.", 409,
                )
            action = db.scalar(select(ExternalAction).where(
                ExternalAction.id == action_id,
                ExternalAction.owner_id == run.owner_id,
            ).with_for_update())
            if action is None or action.agent_run_id != run_id or action_id not in set(run.action_ids):
                raise CoworkerError("action_scope", "This action is not bound to the agent run.", 409)
            action.agent_ready = True
            step.output = {"resource_type": "action", "resource_id": action_id}
            if action_state == "awaiting_approval":
                self._checkpoint(
                    db, run, "wait_for_approval",
                    step=step, invocation=invocation,
                    resource_type="action", resource_id=action_id,
                    evidence={"action_state": "awaiting_approval"},
                )
                changed = invocation.state != "awaiting_approval" or run.state != "awaiting_approval"
                invocation.state = "awaiting_approval"
                step.state = "awaiting_approval"
                if changed:
                    self._event(db, run, "awaiting_approval", f"step_{ordinal}", "Review and approve the attached action to continue.")
            elif action_state in {"queued", "executing"}:
                # Approval and execution-claim checkpoints are written by
                # ActionRepository in the same transactions that change the
                # action state. This observer must not create competing copies.
                changed = invocation.state != "running" or run.state != "running"
                invocation.state = "running"
                step.state = "running"
                invocation.started_at = invocation.started_at or utcnow()
                step.started_at = step.started_at or utcnow()
                if changed:
                    self._event(db, run, "running", f"step_{ordinal}", "Approved action is executing.")

    def finish_invocation(
        self, run_id: str, ordinal: int, resource_type: str,
        resource_id: str, summary: dict, *, browser_source_bytes: bytes | None = None,
    ):
        if browser_source_bytes is not None and resource_type != "browser_command":
            raise CoworkerError("browser_source_scope", "Only browser reads can retain captured sources.", 409)
        with self.sessions.begin() as db:
            run = db.scalar(select(AgentRun).where(AgentRun.id == run_id).with_for_update())
            step = db.scalar(select(AgentStep).where(
                AgentStep.run_id == run_id, AgentStep.ordinal == ordinal,
            ).with_for_update())
            invocation = db.scalar(select(ToolInvocation).where(
                ToolInvocation.step_id == step.id,
            ).with_for_update()) if step is not None else None
            if run is None or step is None or invocation is None:
                raise CoworkerError("agent_step_missing", "The planned agent step could not be recovered.", 409)
            if run.cancel_requested or run.state == "cancelled":
                raise CoworkerError("agent_cancelled", "This agent run was cancelled.", 409)
            # The tool completed late: never revive a terminal v3 run or
            # attribute its observation to a different winning outcome.
            if run.runtime_version == 3 and run.state in AGENT_TERMINAL_STATES:
                raise CoworkerError(
                    "agent_run_closed", "This terminal Runtime v3 run cannot accept a late receipt.", 409,
                )
            if db.get(ToolReceipt, invocation.id) is None:
                # A provider action receipt must still record what actually
                # occurred under its independent approval/reconciliation path.
                if not (resource_type == "action" and invocation.consequential and invocation.approval_required):
                    self._require_selected_memory_for_new_effect(db, run)
                db.add(ToolReceipt(
                    invocation_id=invocation.id, run_id=run_id, owner_id=run.owner_id,
                    tool_name=invocation.tool_name, status="completed",
                    resource_type=resource_type, resource_id=resource_id, summary=summary,
                ))
            now = utcnow()
            if resource_type == "sandbox_execution":
                bound = step.output or {}
                if (
                    invocation.tool_name != "sandbox.execute_python"
                    or bound.get("resource_type") != "sandbox_session"
                    or not bound.get("resource_id")
                ):
                    raise CoworkerError(
                        "sandbox_agent_scope",
                        "The sandbox receipt is not bound to the owning Agent step.",
                        409,
                    )
                # Check within the same transaction that inserts the receipt.
                # Worker completion cannot silently substitute source or
                # results between a previous Agent poll and this commit.
                session_id = str(bound["resource_id"])
                sandbox_session = db.scalar(select(SandboxSession).where(
                    SandboxSession.id == session_id,
                    SandboxSession.owner_id == run.owner_id,
                    SandboxSession.idempotency_key == f"agent:{run_id}:{ordinal}",
                ).with_for_update())
                if (
                    sandbox_session is None or sandbox_session.cancel_requested
                    or aware(sandbox_session.expires_at) <= utcnow()
                    or sandbox_session.state in {"cancelled", "expired", "failed", "completed"}
                ):
                    raise CoworkerError(
                        "sandbox_session_closed",
                        "The Agent sandbox session is not eligible for receipt settlement.",
                        409,
                    )
                execution = db.scalar(select(SandboxExecution).where(
                    SandboxExecution.id == resource_id,
                    SandboxExecution.session_id == session_id,
                    SandboxExecution.owner_id == run.owner_id,
                    SandboxExecution.state == "succeeded",
                ).with_for_update(skip_locked=True))
                # Session -> Execution matches current sandbox workers. Keep
                # settlement nonblocking for busy rows, including an older
                # in-flight worker, and retry after its observation settles.
                current_source = (invocation.arguments or {}).get("source")
                if not isinstance(current_source, str) or not current_source:
                    raise CoworkerError(
                        "sandbox_source_binding_mismatch",
                        "The Agent sandbox source is unavailable or invalid.", 409,
                    )
                exact_source = current_source.encode("utf-8")
                if (
                    execution is None
                    or execution.source_bytes != len(exact_source)
                    or execution.source_sha256 != hashlib.sha256(exact_source).hexdigest()
                    or db.scalar(select(func.count()).select_from(SandboxExecution).where(
                        SandboxExecution.session_id == session_id,
                        SandboxExecution.owner_id == run.owner_id,
                    )) != 1
                ):
                    raise CoworkerError(
                        "sandbox_source_binding_mismatch",
                        "The sandbox result does not match exactly one owned Agent source.",
                        409,
                    )
                result = execution.result or {}
                result_artifact = result.get("artifact") if isinstance(result.get("artifact"), dict) else {}
                if (
                    result.get("sandbox_destroyed") is not True
                    or result.get("network_isolated") is not True
                    or result.get("filesystem_isolated") is not True
                    or result.get("environment_sanitized") is not True
                    or result.get("exit_code") != 0
                    or summary.get("sandbox_state") != "succeeded"
                    or summary.get("sandbox_destroyed") is not True
                    or summary.get("exit_code") != result.get("exit_code")
                    or summary.get("stdout_sha256") != result.get("stdout_sha256")
                    or summary.get("stderr_sha256") != result.get("stderr_sha256")
                    or summary.get("stdout_excerpt") != str(result.get("stdout") or "")[:1800]
                    or summary.get("stderr_excerpt") != str(result.get("stderr") or "")[:800]
                    or summary.get("output_trust") != "untrusted"
                    or summary.get("artifact_id") != result_artifact.get("id")
                    or summary.get("artifact_sha256") != result_artifact.get("sha256")
                ):
                    raise CoworkerError(
                        "sandbox_receipt_unverified",
                        "The sandbox result lacks matching verified isolation evidence.",
                        409,
                    )
            if resource_type == "browser_command":
                bound = step.output or {}
                if bound.get("resource_type") != "browser_session" or not bound.get("resource_id"):
                    raise CoworkerError(
                        "browser_agent_scope", "The Agent receipt has no matching broker session.", 409,
                    )
                # Canonical order is AgentRun -> AgentStep -> ToolInvocation
                # -> BrowserSession -> BrowserCommand. Browser cancellation,
                # worker control and worker completion all lock the session
                # before its commands. Resolve only from the already-owned
                # Agent step; never trust a model-supplied session identity.
                session_id = bound["resource_id"]
                session = db.scalar(select(BrowserSession).where(
                    BrowserSession.id == session_id,
                    BrowserSession.owner_id == run.owner_id,
                    BrowserSession.idempotency_key.like("agent:%"),
                ).with_for_update())
                if session is None or session.cancel_requested or session.state in {
                    "cancelled", "completed", "expired", "failed",
                } or aware(session.expires_at) <= utcnow():
                    raise CoworkerError(
                        "browser_session_closed",
                        "The supervised browser session was revoked before its receipt could settle.", 409,
                    )
                command = db.scalar(select(BrowserCommand).where(
                    BrowserCommand.id == resource_id,
                    BrowserCommand.owner_id == run.owner_id,
                    BrowserCommand.session_id == session_id,
                    BrowserCommand.state == "succeeded",
                ).with_for_update())
                if command is None:
                    raise CoworkerError(
                        "browser_observation_unverified",
                        "The owned broker observation has not succeeded.", 409,
                    )
                if browser_source_bytes is not None:
                    # Bind private source bytes to this exact claimed command;
                    # the Artifact and ToolReceipt commit atomically.
                    if not isinstance(browser_source_bytes, bytes) or not browser_source_bytes:
                        raise CoworkerError("browser_source_invalid", "The browser source is invalid.", 409)
                    source_size = len(browser_source_bytes)
                    source_hash = hashlib.sha256(browser_source_bytes).hexdigest()
                    result = command.result or {}
                    if (
                        (command.payload or {}).get("agent_read_only") is not True
                        or source_size > 8192
                        or result.get("agent_page_text_sealed") is None
                        or result.get("agent_page_text_sha256") != source_hash
                        or result.get("agent_page_text_bytes") != source_size
                        or summary.get("source_sha256") != source_hash
                        or summary.get("source_byte_size") != source_size
                        or summary.get("source_truncated") != result.get("agent_page_text_truncated")
                        or summary.get("observation_scope") != "captured_text_excerpt"
                        or summary.get("observation_trust") != "untrusted"
                        or summary.get("browser_state") != "succeeded"
                        or summary.get("submission_performed") is not False
                        or summary.get("untrusted_page_text_excerpt") != browser_source_bytes[:1200].decode("utf-8", "ignore")
                        or summary.get("source_url") != result.get("final_url")
                    ):
                        raise CoworkerError(
                            "browser_source_mismatch",
                            "The source does not match the verified browser command.", 409,
                        )
                    artifact_id, key, filename = browser_source_identity(run.owner_id, command.id)
                    if summary.get("artifact_id") != artifact_id or summary.get("artifact_sha256") != source_hash:
                        raise CoworkerError(
                            "browser_source_mismatch", "The source artifact identity is invalid.", 409,
                        )
                    prior = db.get(Artifact, artifact_id)
                    if prior is not None:
                        if (
                            prior.owner_id != run.owner_id or prior.artifact_class != "browser_source"
                            or prior.sha256 != source_hash or prior.byte_size != source_size
                            or prior.object_key != key
                        ):
                            raise CoworkerError("browser_source_conflict", "The source identity conflicts with an existing artifact.", 409)
                    else:
                        db.add(Artifact(
                            id=artifact_id, owner_id=run.owner_id, artifact_class="browser_source",
                            filename=filename, content_type=BROWSER_SOURCE_MEDIA_TYPE,
                            object_key=key, sha256=source_hash, byte_size=source_size,
                            expires_at=None,
                        ))
                elif "artifact_id" in summary or "artifact_sha256" in summary:
                    raise CoworkerError(
                        "browser_source_mismatch", "The browser source artifact was not verified.", 409,
                    )
                _settle_agent_browser_session(
                    db, run.owner_id, session_id, completed=True,
                )
            invocation.state = "completed"
            invocation.finished_at = now
            step.state = "completed"
            step.finished_at = now
            step.output = {"resource_type": resource_type, "resource_id": resource_id}
            self._checkpoint(
                db, run,
                "verify_result" if resource_type == "action" else "tool_observed",
                step=step, invocation=invocation,
                resource_type=resource_type, resource_id=resource_id,
                evidence={
                    "verified": True,
                    "provider_confirmed": summary.get("provider_confirmed") is True,
                },
            )
            self._event(db, run, "running", f"step_{ordinal}", f"Agent step {ordinal} completed.")

    def fail_run(self, run_id: str, code: str, message: str):
        with self.sessions.begin() as db:
            run = db.scalar(select(AgentRun).where(AgentRun.id == run_id).with_for_update())
            if run is None or run.state in AGENT_TERMINAL_STATES:
                return
            run.error_code = code
            now = utcnow()
            for action in db.scalars(select(ExternalAction).where(
                ExternalAction.agent_run_id == run_id,
                ExternalAction.state.in_({"awaiting_approval", "queued"}),
            ).with_for_update()):
                action.state, action.finished_at = "cancelled", now
                self._audit(db, run.owner_id, action.id, "action.cancelled_agent_failure")
            for invocation, step in db.execute(select(ToolInvocation, AgentStep).join(
                AgentStep, AgentStep.id == ToolInvocation.step_id,
            ).where(
                ToolInvocation.run_id == run_id,
                ToolInvocation.state.in_({"prepared", "running", "awaiting_approval"}),
            )):
                if (step.output or {}).get("resource_type") == "browser_session":
                    _settle_agent_browser_session(
                        db, run.owner_id, step.output["resource_id"], completed=False,
                    )
                invocation.state = "failed"
                invocation.finished_at = now
                step.state = "failed"
                step.error_code = code
                step.finished_at = now
            self._event(db, run, "failed", run.phase, message[:300])
            self._audit(db, run.owner_id, run.id, "agent_run_failed")

    def complete_run(self, run_id: str):
        with self.sessions.begin() as db:
            run = db.scalar(select(AgentRun).where(AgentRun.id == run_id).with_for_update())
            if run is None:
                # An unknown run is not a successfully finalized run. The
                # completion activity must fail closed instead of confirming
                # absent work to the durable coordinator.
                raise not_found()
            if run.state == "completed":
                # A committed completion remains safe to replay.
                return
            if run.cancel_requested or run.state == "cancelled":
                # Legacy coordinators have always treated this as a no-op.
                # Runtime v3 must not acknowledge a competing cancellation
                # as a successful completion activity.
                if run.runtime_version == 3:
                    raise CoworkerError(
                        "agent_cancelled", "This Agent run was cancelled.", 409,
                    )
                return
            # The completed-state retry remains a no-op above. A different
            # terminal v3 outcome is final even when all receipts happen to
            # match; a late completion must not overwrite needs_input/blocked.
            if run.runtime_version == 3 and run.state in AGENT_TERMINAL_STATES:
                raise CoworkerError(
                    "agent_run_closed", "This terminal Runtime v3 run cannot be completed again.", 409,
                )
            remaining = db.scalar(select(func.count()).select_from(ToolInvocation).where(
                ToolInvocation.run_id == run_id, ToolInvocation.state != "completed",
            ))
            if remaining:
                raise CoworkerError("agent_incomplete", "The agent run still has unfinished steps.", 409)
            completed_invocations = db.scalar(select(func.count()).select_from(ToolInvocation).where(
                ToolInvocation.run_id == run_id, ToolInvocation.state == "completed",
            ))
            verified_receipts = db.scalar(select(func.count()).select_from(ToolReceipt).where(
                ToolReceipt.run_id == run_id, ToolReceipt.status == "completed",
            ))
            if completed_invocations != verified_receipts:
                raise CoworkerError(
                    "agent_unverified_completion",
                    "The agent run cannot complete without one verified receipt per completed tool.",
                    409,
                )
            # Finalization is a separate retried activity from the planner.
            # Recheck its v3 result contract under the same run lock: matching
            # counts alone allow empty runs or incomplete/unconfirmed results.
            # Legacy runtimes retain their existing partial-outcome semantics.
            if run.runtime_version == 3 and not self.v3_can_complete(run_id, _db=db):
                raise CoworkerError(
                    "agent_unverified_completion",
                    "Runtime v3 cannot complete without verified successful tool results.",
                    409,
                )
            # Finalization is independently retried after the last decision;
            # don't publish a newly completed run using invalidated memory.
            # The historical completed-state replay already returned above.
            self._require_selected_memory_for_new_effect(db, run)
            self._checkpoint(
                db, run, "complete",
                evidence={
                    "completed_invocations": int(completed_invocations or 0),
                    "verified_receipts": int(verified_receipts or 0),
                },
            )
            self._event(db, run, "completed", "complete", "Agent run completed.")
            self._audit(db, run.owner_id, run.id, "agent_run_completed")
