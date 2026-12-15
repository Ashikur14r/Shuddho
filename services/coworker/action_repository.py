"""Durable approvals and one external mutation attempt per approved action.

Lock order: account (user mutations), connection, action. Worker paths never
lock the account. PostgreSQL row locks are required for concurrent production.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import func, or_, select, update

from .action_registry import action_spec, build_approval_scope, transaction_binding_manifest, transaction_operation_key, validate_approval_scope
from .action_schemas import ActionPrepare
from .action_security import TokenVault
from .connector_registry import CONNECTOR_ACTION_AUDIENCE, CONNECTOR_READ_AUDIENCE
from .errors import CoworkerError
from .models import Account, ActionProposal, AgentCheckpoint, Artifact, AuditEvent, Connection, ConnectorReadGrant, ConnectorSubscription, ExecutionGrant, ExternalAction, NegotiationCase, NegotiationOffer, NegotiationProposal, OAuthAttempt, Transaction, TransactionExecutionLink, TransactionTermsSnapshot, utcnow
from .repository import aware, iso, not_found
from .reviewed_skill_registry import WORKER_HEARTBEAT_TTL_SECONDS
from .transaction_integrity import verify_stored_terms_snapshot_integrity
from .worker_claims import add_worker_claim, lock_running_worker

TERMINAL = {"succeeded", "failed", "cancelled", "expired", "outcome_unknown"}

ATTACHMENT_MAX_COUNT = 3
ATTACHMENT_MAX_TOTAL_BYTES = 2 * 1024 * 1024
DOCUMENT_SHARE_MAX_BYTES = 8 * 1024 * 1024
ATTACHMENT_CONTENT_TYPES = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "text/plain": ".txt",
}

MESSAGES = {
    "awaiting_approval": "Review every detail before approving.",
    "queued": "Approved. Waiting to execute.",
    "executing": "Contacting your connected service. Do not repeat this action.",
    "succeeded": "The provider confirmed this action. See the receipt below.",
    "failed": "The action was not completed. Review the connection and prepare a new action.",
    "cancelled": "Cancelled before execution.",
    "expired": "The approval window expired before execution. Prepare a new preview.",
    "outcome_unknown": "The provider result is uncertain. Check the connected service before creating another action. Shuddho will not automatically repeat it.",
}


def digest(value: dict) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def connection_dto(row):
    return {"id": row.id, "provider": row.provider, "capability": row.capability,
            "email": row.email, "active": row.active, "created_at": iso(row.created_at)}


def _action_time(value: datetime | None) -> str | None:
    # A replay can read the same instant through a different PostgreSQL timezone.
    return aware(value).astimezone(timezone.utc).isoformat() if value is not None else None


def action_dto(row):
    return {"id": row.id, "connection_id": row.connection_id, "kind": row.kind, "state": row.state,
            "preview": row.preview, "preview_hash": row.preview_hash, "message": MESSAGES[row.state],
            "receipt": row.receipt, "error_code": row.error_code, "created_at": _action_time(row.created_at),
            "expires_at": _action_time(row.expires_at), "approved_at": _action_time(row.approved_at),
            "finished_at": _action_time(row.finished_at)}


class ActionRepository:
    def _agent_checkpoint(self, db, row: ExternalAction, kind: str, evidence: dict | None = None) -> None:
        if not row.agent_run_id:
            return
        key = f"{kind}:0:{row.id}"[:160]
        existing = db.scalar(select(AgentCheckpoint).where(
            AgentCheckpoint.run_id == row.agent_run_id,
            AgentCheckpoint.checkpoint_key == key,
        ))
        if existing is not None:
            return
        db.add(AgentCheckpoint(
            id=str(uuid4()),
            run_id=row.agent_run_id,
            owner_id=row.owner_id,
            step_id=None,
            invocation_id=None,
            checkpoint_key=key,
            kind=kind,
            resource_type="action",
            resource_id=row.id,
            evidence=evidence or {},
        ))

    def __init__(self, sessions, settings):
        self.sessions, self.settings = sessions, settings

    def enabled(self):
        if not self.settings.actions_enabled:
            raise CoworkerError("actions_disabled", "Email and calendar actions are not available in this deployment.", 503)

    def _optional_feature_error(self, spec, provider: str | None = None):
        if spec.attachments_allowed and not self.settings.action_attachments_enabled:
            return (
                "action_attachments_disabled",
                "Email attachments are not enabled in this deployment.",
            )
        if spec.reminders != "none" and not self.settings.action_reminders_enabled:
            return (
                "action_reminders_disabled",
                "Calendar reminders are not enabled in this deployment.",
            )
        if spec.owned_artifact_required and not self.settings.action_document_sharing_enabled:
            return (
                "action_document_sharing_disabled",
                "Document sharing is not enabled in this deployment.",
            )
        if spec.thread_reply and not self.settings.action_email_threading_enabled:
            return (
                "action_email_threading_disabled",
                "Email threading is not enabled in this deployment.",
            )
        if spec.social_publish and not self.settings.action_social_publishing_enabled:
            return (
                "action_social_publishing_disabled",
                "Social publishing is not enabled in this deployment.",
            )
        if (
            spec.kind == "restaurant_reservation_create"
            and not self.settings.restaurant_reservations_enabled
        ):
            return (
                "restaurant_reservations_disabled",
                "Restaurant reservations are not enabled in this deployment.",
            )
        if spec.transaction_class is not None:
            if not self.settings.personal_transactions_enabled:
                return (
                    "personal_transactions_disabled",
                    "Binding personal transactions are not enabled in this deployment.",
                )
            if provider is None or transaction_operation_key(provider, spec.kind) not in self.settings.transaction_operations:
                return (
                    "personal_transaction_operation_disabled",
                    "This provider transaction operation has not been individually qualified for this deployment.",
                )
        return None

    def _require_optional_feature(self, spec, provider: str | None = None):
        failure = self._optional_feature_error(spec, provider)
        if failure is not None:
            raise CoworkerError(failure[0], failure[1], 503)

    @staticmethod
    def _validate_transaction_source_binding(
        db,
        owner: str,
        action_id: str,
        preview: dict,
        *,
        allowed_states: set[str] | None = None,
        require_fresh_terms: bool = False,
    ) -> None:
        binding = preview.get("transaction_binding")
        if binding is None:
            return
        spec = validate_approval_scope(preview)
        manifest = transaction_binding_manifest(preview, spec)
        if manifest is None:
            raise CoworkerError(
                "transaction_action_binding_changed",
                "The transaction execution binding is missing.",
                409,
            )
        transaction = db.scalar(
            select(Transaction).where(
                Transaction.id == manifest["transaction_id"],
                Transaction.owner_id == owner,
            ).with_for_update()
        )
        link = db.scalar(
            select(TransactionExecutionLink).where(
                TransactionExecutionLink.transaction_id == manifest["transaction_id"],
                TransactionExecutionLink.owner_id == owner,
                TransactionExecutionLink.external_action_id == action_id,
            )
        )
        terms = (
            db.get(
                TransactionTermsSnapshot,
                (manifest["transaction_id"], manifest["terms_revision"]),
            )
            if transaction is not None
            else None
        )
        if (
            transaction is None
            or link is None
            or terms is None
            or terms.owner_id != owner
        ):
            raise CoworkerError(
                "transaction_action_binding_changed",
                "The reviewed transaction no longer matches this external action.",
                409,
            )
        verify_stored_terms_snapshot_integrity(terms)
        if (
            transaction.current_terms_revision != manifest["terms_revision"]
            or terms.terms_sha256 != manifest["terms_sha256"]
            or link.transaction_revision != manifest["transaction_revision"]
            or link.terms_revision != manifest["terms_revision"]
            or link.terms_sha256 != manifest["terms_sha256"]
            or link.preview_hash != digest(preview)
            or link.provider != preview.get("provider")
            or link.action_kind != (preview.get("payload") or {}).get("kind")
        ):
            raise CoworkerError(
                "transaction_action_binding_changed",
                "The reviewed transaction no longer matches this external action.",
                409,
            )
        if allowed_states is not None and transaction.state not in allowed_states:
            raise CoworkerError(
                "transaction_action_binding_changed",
                "The transaction state no longer permits this external action.",
                409,
            )
        if (
            transaction.state == "awaiting_approval"
            and transaction.revision != manifest["transaction_revision"]
        ):
            raise CoworkerError(
                "transaction_action_binding_changed",
                "The transaction review revision changed after this action was prepared.",
                409,
            )
        if require_fresh_terms and aware(terms.quote_expires_at) <= utcnow():
            raise CoworkerError(
                "transaction_quote_expired",
                "The reviewed provider quote expired before external execution.",
                409,
            )

    @staticmethod
    def _require_live_reminder(payload):
        if payload.get("kind") != "calendar_create_with_reminder":
            return
        try:
            start = datetime.fromisoformat(payload["start_at"])
            minutes = int(payload["reminder_minutes_before_start"])
        except (KeyError, TypeError, ValueError):
            raise CoworkerError(
                "reminder_time",
                "The approved reminder timing is invalid.",
                422,
            ) from None
        if start - timedelta(minutes=minutes) <= utcnow():
            raise CoworkerError(
                "reminder_time",
                "Choose a reminder that is still in the future.",
                422,
            )

    def vault(self):
        return TokenVault(self.settings.connector_encryption_key)

    @staticmethod
    def _account(db, owner):
        if not db.scalar(select(Account).where(Account.id == owner).with_for_update()):
            raise not_found()

    @staticmethod
    def _audit(db, owner, resource, action):
        db.add(AuditEvent(id=str(uuid4()), owner_id=owner, resource_id=resource, action=action))

    @staticmethod
    def _connection(db, owner, connection_id):
        row = db.scalar(select(Connection).where(Connection.id == connection_id, Connection.owner_id == owner).with_for_update())
        if not row:
            raise not_found()
        return row

    @staticmethod
    def _action(db, owner, action_id, lock=True):
        query = select(ExternalAction).where(ExternalAction.id == action_id, ExternalAction.owner_id == owner)
        row = db.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)
        if not row:
            raise not_found()
        return row


    def _validate_negotiation_source_binding(
        self,
        db,
        owner: str,
        action_id: str,
        preview: dict,
    ) -> None:
        binding = preview.get("source_binding")
        if binding is None:
            return
        if not self.settings.negotiation_proposal_promotion_enabled:
            raise CoworkerError(
                "negotiation_proposal_promotion_disabled",
                "Negotiation proposal promotion is disabled in this deployment.",
                503,
            )
        required = {
            "type",
            "proposal_id",
            "proposal_hash",
            "case_id",
            "case_revision",
            "history_sequence",
        }
        if (
            not isinstance(binding, dict)
            or set(binding) != required
            or binding.get("type") != "negotiation_proposal"
            or not isinstance(binding.get("proposal_id"), str)
            or not isinstance(binding.get("proposal_hash"), str)
            or not isinstance(binding.get("case_id"), str)
            or type(binding.get("case_revision")) is not int
            or type(binding.get("history_sequence")) is not int
        ):
            raise CoworkerError(
                "approval_changed",
                "The negotiation proposal source binding is invalid.",
                409,
            )
        proposal = db.scalar(
            select(NegotiationProposal).where(
                NegotiationProposal.id == binding["proposal_id"],
                NegotiationProposal.owner_id == owner,
            )
        )
        case = db.scalar(
            select(NegotiationCase).where(
                NegotiationCase.id == binding["case_id"],
                NegotiationCase.owner_id == owner,
            )
        )
        if (
            proposal is None
            or case is None
            or proposal.case_id != case.id
            or proposal.state != "promoted"
            or proposal.promoted_action_id != action_id
            or proposal.case_revision != binding["case_revision"]
            or proposal.history_sequence != binding["history_sequence"]
            or not hmac.compare_digest(proposal.proposal_hash, binding["proposal_hash"])
        ):
            raise CoworkerError(
                "approval_changed",
                "The negotiation proposal source could not be verified.",
                409,
            )
        history_sequence = int(
            db.scalar(
                select(func.coalesce(func.max(NegotiationOffer.sequence), 0)).where(
                    NegotiationOffer.case_id == case.id,
                    NegotiationOffer.owner_id == owner,
                )
            )
            or 0
        )
        if (
            case.state != "active"
            or case.revision != binding["case_revision"]
            or history_sequence != binding["history_sequence"]
        ):
            raise CoworkerError(
                "negotiation_proposal_stale",
                "The negotiation changed after this preview was prepared. Review a fresh proposal.",
                409,
            )
        payload = preview.get("payload")
        expected_payload = {
            "kind": "negotiation_commitment_email",
            "to": [case.counterparty_address],
            "cc": [],
            "bcc": [],
            "subject": case.subject,
            "body": proposal.message,
            "counterparty": case.counterparty_name,
            "commitment_summary": proposal.summary,
            "terms": list(proposal.terms),
        }
        if (
            preview.get("provider") != case.provider
            or preview.get("connection_id") != case.connection_id
            or payload != expected_payload
        ):
            raise CoworkerError(
                "approval_changed",
                "The negotiation proposal preview no longer matches its bound source.",
                409,
            )

    @staticmethod
    def _attachment_manifest(db, owner, attachment_ids):
        ids = [str(value) for value in attachment_ids]
        if not ids:
            return []
        if len(ids) > ATTACHMENT_MAX_COUNT or len(ids) != len(set(ids)):
            raise CoworkerError(
                "attachment_invalid",
                "Choose up to three unique Shuddho artifacts.",
                422,
            )
        rows = db.scalars(select(Artifact).where(
            Artifact.owner_id == owner,
            Artifact.id.in_(ids),
        )).all()
        by_id = {row.id: row for row in rows}
        if set(by_id) != set(ids):
            raise not_found()
        result = []
        total = 0
        for artifact_id in ids:
            row = by_id[artifact_id]
            base_type = row.content_type.split(";", 1)[0].strip().lower()
            extension = ATTACHMENT_CONTENT_TYPES.get(base_type)
            if (
                extension is None
                or not row.filename.lower().endswith(extension)
                or row.byte_size < 1
            ):
                raise CoworkerError(
                    "attachment_type",
                    "This Shuddho artifact cannot be attached to email.",
                    415,
                )
            total += row.byte_size
            if total > ATTACHMENT_MAX_TOTAL_BYTES:
                raise CoworkerError(
                    "attachment_size",
                    "Selected attachments exceed the 2 MB action limit.",
                    413,
                )
            result.append({
                "id": row.id,
                "filename": row.filename,
                "content_type": base_type,
                "byte_size": row.byte_size,
                "sha256": row.sha256,
            })
        return result

    @staticmethod
    def _shared_artifact_manifest(db, owner, artifact_ids):
        ids = [str(value) for value in artifact_ids]
        if len(ids) != 1:
            raise CoworkerError(
                "document_share_artifact",
                "Select exactly one owned Shuddho artifact.",
                422,
            )
        row = db.scalar(select(Artifact).where(
            Artifact.owner_id == owner,
            Artifact.id == ids[0],
        ))
        if row is None:
            raise not_found()
        base_type = row.content_type.split(";", 1)[0].strip().lower()
        extension = ATTACHMENT_CONTENT_TYPES.get(base_type)
        if (
            extension is None
            or not row.filename.lower().endswith(extension)
            or row.byte_size < 1
        ):
            raise CoworkerError(
                "document_share_type",
                "This Shuddho artifact cannot be shared to Google Drive.",
                415,
            )
        if row.byte_size > DOCUMENT_SHARE_MAX_BYTES:
            raise CoworkerError(
                "document_share_size",
                "The selected artifact exceeds the 8 MB document-sharing limit.",
                413,
            )
        return {
            "id": row.id,
            "filename": row.filename,
            "content_type": base_type,
            "byte_size": row.byte_size,
            "sha256": row.sha256,
        }

    def execution_shared_artifact(self, action):
        validate_approval_scope(action["preview"])
        manifest = action["preview"].get("shared_artifact")
        if action["kind"] != "document_share":
            if manifest is not None:
                raise CoworkerError(
                    "approval_changed",
                    "Unexpected shared-document metadata was found on this action.",
                    409,
                )
            return None
        with self.sessions() as db:
            current = self._shared_artifact_manifest(
                db,
                action["owner_id"],
                [manifest["id"]] if isinstance(manifest, dict) else [],
            )
            if not hmac.compare_digest(
                digest({"shared_artifact": current}),
                digest({"shared_artifact": manifest}),
            ):
                raise CoworkerError(
                    "document_share_changed",
                    "The approved document changed or is no longer available.",
                    409,
                )
            row = db.scalar(select(Artifact).where(
                Artifact.owner_id == action["owner_id"],
                Artifact.id == current["id"],
            ))
            if row is None:
                raise not_found()
            return dict(current) | {"object_key": row.object_key}

    def execution_attachments(self, action):
        validate_approval_scope(action["preview"])
        manifest = action["preview"].get("attachments", [])
        if action["kind"] != "email_send_with_attachments":
            if manifest != []:
                raise CoworkerError(
                    "approval_changed",
                    "Unexpected attachments were found on this action.",
                    409,
                )
            return []
        with self.sessions() as db:
            current = self._attachment_manifest(
                db,
                action["owner_id"],
                [item["id"] for item in manifest],
            )
            if not hmac.compare_digest(
                digest({"attachments": current}),
                digest({"attachments": manifest}),
            ):
                raise CoworkerError(
                    "attachment_changed",
                    "An approved attachment changed or is no longer available.",
                    409,
                )
            rows = {
                row.id: row
                for row in db.scalars(select(Artifact).where(
                    Artifact.owner_id == action["owner_id"],
                    Artifact.id.in_([item["id"] for item in manifest]),
                ))
            }
            return [
                dict(item) | {"object_key": rows[item["id"]].object_key}
                for item in manifest
            ]

    def start_oauth(self, owner, capability, provider="google"):
        self.enabled()
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        state_hash = hashlib.sha256(state.encode()).hexdigest()
        with self.sessions.begin() as db:
            self._account(db, owner)
            today = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
            if db.scalar(select(func.count()).select_from(OAuthAttempt).where(OAuthAttempt.owner_id == owner, OAuthAttempt.created_at >= today)) >= 20:
                raise CoworkerError("connection_limit", "Too many connection attempts today. Please try tomorrow.", 429)
            # One outstanding OAuth flow per account. Late callbacks cannot
            # replace a newer connection or undo a disconnect.
            db.execute(update(OAuthAttempt).where(OAuthAttempt.owner_id == owner).values(consumed=True, verifier_ciphertext=""))
            db.add(OAuthAttempt(state_hash=state_hash, owner_id=owner, capability=capability, provider=provider,
                               verifier_ciphertext=self.vault().seal({"verifier": verifier}, owner + ":oauth:" + state_hash),
                               expires_at=utcnow() + timedelta(minutes=10)))
        return state, verifier

    def consume_oauth(self, owner, state):
        self.enabled()
        state_hash = hashlib.sha256(state.encode()).hexdigest()
        with self.sessions.begin() as db:
            self._account(db, owner)
            row = db.scalar(select(OAuthAttempt).where(OAuthAttempt.state_hash == state_hash, OAuthAttempt.owner_id == owner).with_for_update())
            if not row or row.consumed or aware(row.expires_at) <= utcnow():
                raise CoworkerError("oauth_expired", "This connection request expired or was already used. Start again.", 409)
            value = self.vault().open(row.verifier_ciphertext, owner + ":oauth:" + state_hash)
            row.consumed, row.verifier_ciphertext = True, ""
            return {"state_hash": state_hash, "verifier": value["verifier"], "capability": row.capability, "provider": row.provider}

    def finish_connection(self, owner, attempt, profile, credentials, scopes):
        self.enabled()
        with self.sessions.begin() as db:
            self._account(db, owner)
            # Disconnect/new connect invalidates in-flight exchanges too.
            row = db.get(OAuthAttempt, attempt["state_hash"])
            if not row or aware(row.expires_at) <= utcnow():
                raise CoworkerError("oauth_expired", "Start a new connection request.", 409)
            latest = db.scalar(select(OAuthAttempt.state_hash).where(OAuthAttempt.owner_id == owner).order_by(OAuthAttempt.created_at.desc()).limit(1))
            if latest != row.state_hash:
                raise CoworkerError("oauth_expired", "A newer connection request replaced this one.", 409)
            old = db.scalars(select(Connection).where(
                Connection.owner_id == owner,
                Connection.capability == row.capability,
                Connection.provider == row.provider,
                Connection.active.is_(True),
            ).with_for_update()).all()
            for connection in old:
                self._disconnect(db, connection)
            connection_id = str(uuid4())
            if attempt.get("provider") != row.provider:
                raise CoworkerError("oauth_expired", "The connection provider changed. Start again.", 409)
            if isinstance(credentials, str):
                credentials = {"refresh_token": credentials}
            if not isinstance(credentials, dict) or not credentials:
                raise CoworkerError("connection_failed", "The connected service returned no usable credentials.", 409)
            connection = Connection(id=connection_id, owner_id=owner, provider=row.provider, capability=attempt["capability"],
                                    subject=profile["sub"], email=profile["email"], scopes=scopes,
                                    token_ciphertext=self.vault().seal(credentials, owner + ":connection:" + connection_id))
            db.add(connection)
            row.expires_at = utcnow()  # Prevent a second finish after exchange.
            self._audit(db, owner, connection_id, "connection.created")
            db.flush()
            return connection_dto(connection)

    def ensure_service_connection(
        self,
        owner: str,
        *,
        provider: str,
        capability: str,
        subject: str,
        account: str,
        scopes: list[str],
    ) -> dict:
        """Create/reuse a server-owned connector identity without user OAuth.

        TX-06 uses this only for OpenTable partner credentials. No provider
        secret is persisted in the owner-scoped connection row.
        """
        self.enabled()
        if provider != "opentable" or capability != "restaurant_reservation":
            raise CoworkerError(
                "connection_provider_disabled",
                "This service connection is not registered.",
                409,
            )
        if not self.settings.restaurant_reservations_enabled:
            raise CoworkerError(
                "restaurant_reservations_disabled",
                "Restaurant reservations are not enabled in this deployment.",
                503,
            )
        with self.sessions.begin() as db:
            self._account(db, owner)
            existing = db.scalar(
                select(Connection).where(
                    Connection.owner_id == owner,
                    Connection.provider == provider,
                    Connection.capability == capability,
                    Connection.active.is_(True),
                ).with_for_update()
            )
            if existing is not None:
                if (
                    existing.subject != subject
                    or existing.email != account
                    or list(existing.scopes or []) != list(scopes)
                ):
                    raise CoworkerError(
                        "connection_identity_changed",
                        "The restaurant reservation service identity changed.",
                        409,
                    )
                return connection_dto(existing)
            connection_id = str(uuid4())
            row = Connection(
                id=connection_id,
                owner_id=owner,
                provider=provider,
                capability=capability,
                subject=subject,
                email=account,
                scopes=list(scopes),
                token_ciphertext=self.vault().seal(
                    {"service": "opentable"},
                    owner + ":connection:" + connection_id,
                ),
            )
            db.add(row)
            self._audit(db, owner, connection_id, "connection.service_created")
            db.flush()
            return connection_dto(row)

    def connections(self, owner):
        with self.sessions() as db:
            return [connection_dto(row) for row in db.scalars(select(Connection).where(Connection.owner_id == owner, Connection.active.is_(True)).order_by(Connection.created_at.desc()))]

    def _disconnect(self, db, connection):
        now = utcnow()
        connection.active, connection.token_ciphertext = False, ""
        for grant in db.scalars(select(ExecutionGrant).where(
            ExecutionGrant.connection_id == connection.id,
            ExecutionGrant.owner_id == connection.owner_id,
            ExecutionGrant.state == "active",
        ).with_for_update()):
            grant.state = "revoked"
            grant.revoked_at = now
        for grant in db.scalars(select(ConnectorReadGrant).where(
            ConnectorReadGrant.connection_id == connection.id,
            ConnectorReadGrant.owner_id == connection.owner_id,
            ConnectorReadGrant.state == "active",
        ).with_for_update()):
            grant.state = "revoked"
            grant.revoked_at = now
        for subscription in db.scalars(select(ConnectorSubscription).where(
            ConnectorSubscription.connection_id == connection.id,
            ConnectorSubscription.owner_id == connection.owner_id,
            ConnectorSubscription.state.in_(["pending", "active", "renewing"]),
        ).with_for_update()):
            subscription.state = "revoked"
            subscription.claim_until = None
            subscription.updated_at = now
        for action in db.scalars(select(ExternalAction).where(ExternalAction.connection_id == connection.id, ExternalAction.state.in_(["awaiting_approval", "queued"])).with_for_update()):
            action.state, action.finished_at = "cancelled", now
            self._audit(db, connection.owner_id, action.id, "action.cancelled_disconnect")
        self._audit(db, connection.owner_id, connection.id, "connection.disconnected")

    def disconnect(self, owner, connection_id):
        with self.sessions.begin() as db:
            self._account(db, owner)
            row = self._connection(db, owner, connection_id)
            self._disconnect(db, row)
            db.execute(update(OAuthAttempt).where(OAuthAttempt.owner_id == owner).values(expires_at=utcnow(), consumed=True, verifier_ciphertext=""))
        return {"message": "Disconnected from Shuddho. Pending actions were cancelled; an action already executing may still finish. You can also revoke Shuddho in the connected provider's account settings."}

    @staticmethod
    def _trusted_grant(db, row, execution_grant_id, required_scopes):
        if not execution_grant_id:
            raise CoworkerError(
                "connector_direct_credential_access",
                "Connector credentials require a valid execution grant.",
                403,
            )
        grant = db.scalar(select(ExecutionGrant).where(
            ExecutionGrant.id == execution_grant_id,
            ExecutionGrant.owner_id == row.owner_id,
            ExecutionGrant.connection_id == row.id,
            ExecutionGrant.state == "active",
            ExecutionGrant.audience == CONNECTOR_ACTION_AUDIENCE,
        ))
        if (
            grant is None
            or aware(grant.expires_at) <= utcnow()
            or required_scopes is not None
            and list(grant.required_scopes or []) != list(required_scopes)
        ):
            raise CoworkerError(
                "connector_direct_credential_access",
                "Connector credentials require a valid execution grant.",
                403,
            )
        return grant

    @staticmethod
    def _trusted_read_grant(db, row, read_grant_id, required_scopes):
        if not read_grant_id:
            raise CoworkerError(
                "connector_direct_credential_access",
                "Connector read credentials require a valid read grant.",
                403,
            )
        grant = db.scalar(select(ConnectorReadGrant).where(
            ConnectorReadGrant.id == read_grant_id,
            ConnectorReadGrant.owner_id == row.owner_id,
            ConnectorReadGrant.connection_id == row.id,
            ConnectorReadGrant.state == "active",
            ConnectorReadGrant.audience == CONNECTOR_READ_AUDIENCE,
        ))
        if (
            grant is None
            or aware(grant.expires_at) <= utcnow()
            or required_scopes is not None
            and list(grant.required_scopes or []) != list(required_scopes)
        ):
            raise CoworkerError(
                "connector_direct_credential_access",
                "Connector read credentials require a valid read grant.",
                403,
            )
        return grant

    def credentials(
        self,
        connection_id,
        *,
        owner_id=None,
        required_scopes=None,
        execution_grant_id=None,
        read_grant_id=None,
    ):
        # Trusted connector/credential boundary only; never serialized to an API.
        with self.sessions() as db:
            row = db.get(Connection, connection_id)
            if (
                not row
                or not row.active
                or owner_id is not None and row.owner_id != owner_id
            ):
                raise CoworkerError("connection_removed", "Reconnect your connected account.", 409)
            if self.settings.connector_trust_boundary_enabled:
                if read_grant_id is not None:
                    self._trusted_read_grant(
                        db,
                        row,
                        read_grant_id,
                        required_scopes,
                    )
                else:
                    self._trusted_grant(
                        db,
                        row,
                        execution_grant_id,
                        required_scopes,
                    )
            scopes = list(row.scopes or [])
            if required_scopes is not None and any(scope not in scopes for scope in required_scopes):
                raise CoworkerError(
                    "connector_scope_missing",
                    "The connected account no longer has the required permission.",
                    409,
                )
            secret = self.vault().open(row.token_ciphertext, row.owner_id + ":connection:" + row.id)
            if not isinstance(secret, dict):
                raise CoworkerError("connection_removed", "Reconnect your connected account.", 409)
            return dict(secret) | {"scopes": scopes}

    def rotate_token(
        self,
        connection_id,
        refresh_token,
        *,
        owner_id=None,
        execution_grant_id=None,
        read_grant_id=None,
    ):
        with self.sessions.begin() as db:
            row = db.scalar(select(Connection).where(Connection.id == connection_id).with_for_update())
            if row and row.active and (owner_id is None or row.owner_id == owner_id):
                if self.settings.connector_trust_boundary_enabled:
                    if read_grant_id is not None:
                        self._trusted_read_grant(
                            db,
                            row,
                            read_grant_id,
                            None,
                        )
                    else:
                        self._trusted_grant(
                            db,
                            row,
                            execution_grant_id,
                            None,
                        )
                current = self.vault().open(row.token_ciphertext, row.owner_id + ":connection:" + row.id)
                if not isinstance(current, dict):
                    current = {}
                current["refresh_token"] = refresh_token
                row.token_ciphertext = self.vault().seal(current, row.owner_id + ":connection:" + row.id)

    def prepare(
        self,
        owner,
        request: ActionPrepare,
        key,
        *,
        source_binding: dict | None = None,
        transaction_binding: dict | None = None,
    ):
        body = request.model_dump(mode="json")
        if transaction_binding is None:
            # Preserve historical PA-09 idempotency exactly.
            fingerprint_value = (
                body
                if source_binding is None
                else {"request": body, "source_binding": source_binding}
            )
        else:
            fingerprint_value = {
                "request": body,
                **({"source_binding": source_binding} if source_binding is not None else {}),
                "transaction_binding": transaction_binding,
            }
        fingerprint = digest(fingerprint_value)
        with self.sessions.begin() as db:
            self._account(db, owner)
            old = db.scalar(select(ExternalAction).where(ExternalAction.owner_id == owner, ExternalAction.idempotency_key == key))
            if old:
                if not hmac.compare_digest(old.fingerprint, fingerprint):
                    raise CoworkerError("idempotency_conflict", "These details changed. Prepare a fresh preview.", 409)
                return action_dto(old)
            self.enabled()
            connection = self._connection(db, owner, str(request.connection_id))
            if (
                connection.provider == "microsoft"
                and not self.settings.microsoft_actions_enabled
            ):
                raise CoworkerError(
                    "connection_provider_disabled",
                    "Microsoft actions are not enabled in this deployment.",
                    503,
                )
            spec = action_spec(request.payload.kind, connection.provider)
            if source_binding is not None and (
                spec.kind != "negotiation_commitment_email"
                or not isinstance(source_binding, dict)
                or source_binding.get("type") != "negotiation_proposal"
            ):
                raise CoworkerError(
                    "approval_changed",
                    "Only a negotiation commitment may carry a negotiation proposal source binding.",
                    409,
                )
            if (
                spec.transaction is not None
                and spec.transaction.requires_transaction_binding
                and transaction_binding is None
            ):
                raise CoworkerError(
                    "transaction_binding_required",
                    "This transaction action must be prepared from an exact reviewed transaction.",
                    409,
                )
            if transaction_binding is not None:
                if spec.transaction is None:
                    raise CoworkerError(
                        "approval_changed",
                        "This action kind cannot carry transaction authority.",
                        409,
                    )
                # The registry performs exact shape/value validation and later
                # binds this manifest into approval_scope and preview_hash.
                from .action_registry import transaction_binding_manifest
                transaction_binding = transaction_binding_manifest(
                    {"transaction_binding": transaction_binding},
                    spec,
                )
            self._require_optional_feature(spec, connection.provider)
            reply_context = None
            if spec.thread_reply:
                parent_id = str(request.payload.parent_action_id)
                parent = self._action(db, owner, parent_id, lock=False)
                if (
                    parent.state != "succeeded"
                    or parent.kind not in {"email_send", "email_send_with_attachments", "email_thread_reply"}
                    or parent.connection_id != connection.id
                    or parent.preview.get("provider") != "google"
                    or not isinstance(parent.receipt, dict)
                    or parent.receipt.get("provider") != "google"
                    or parent.receipt.get("status") != "accepted_by_gmail"
                    or not isinstance(parent.receipt.get("provider_id"), str)
                    or not isinstance(parent.receipt.get("message_id"), str)
                    or not isinstance(parent.receipt.get("thread_id"), str)
                ):
                    raise CoworkerError(
                        "thread_parent_unavailable",
                        "Choose a confirmed Gmail email previously sent by Shuddho from this same connection.",
                        409,
                    )
                parent_payload = parent.preview.get("payload")
                if not isinstance(parent_payload, dict):
                    raise CoworkerError("thread_parent_unavailable", "The parent email cannot be verified.", 409)
                current_payload = body["payload"]
                if (
                    current_payload.get("subject") != parent_payload.get("subject")
                    or current_payload.get("to") != parent_payload.get("to")
                    or current_payload.get("cc") != parent_payload.get("cc")
                    or current_payload.get("bcc") != []
                ):
                    raise CoworkerError(
                        "thread_reply_changed",
                        "Thread replies must keep the parent subject and exact To/Cc recipients, with no Bcc.",
                        422,
                    )
                parent_context = parent.preview.get("reply_context")
                references = list(parent_context["references"]) if isinstance(parent_context, dict) and isinstance(parent_context.get("references"), list) else [parent.receipt["message_id"]]
                if references[-1] != parent.receipt["message_id"]:
                    references.append(parent.receipt["message_id"])
                if len(references) > 20:
                    references = [references[0], *references[-19:]]
                root_action_id = (
                    parent_context.get("root_action_id")
                    if isinstance(parent_context, dict)
                    else parent.id
                )
                reply_context = {
                    "parent_action_id": parent.id,
                    "root_action_id": root_action_id,
                    "thread_id": parent.receipt["thread_id"],
                    "parent_message_id": parent.receipt["message_id"],
                    "parent_provider_id": parent.receipt["provider_id"],
                    "references": references,
                }
            attachments = self._attachment_manifest(
                db,
                owner,
                request.attachment_ids,
            )
            if bool(attachments) != spec.attachments_allowed:
                raise CoworkerError(
                    "attachment_invalid",
                    "Attachment selection does not match this action.",
                    422,
                )
            shared_artifact = (
                self._shared_artifact_manifest(db, owner, request.artifact_ids)
                if spec.owned_artifact_required
                else None
            )
            if not spec.owned_artifact_required and request.artifact_ids:
                raise CoworkerError(
                    "document_share_artifact",
                    "Shared artifact selection does not match this action.",
                    422,
                )
            capability = spec.capability
            if not connection.active or connection.capability != capability:
                raise CoworkerError("connection_removed", "Connect the matching service before preparing this action.", 409)
            today = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
            count = db.scalar(select(func.count()).select_from(ExternalAction).where(ExternalAction.owner_id == owner, ExternalAction.created_at >= today))
            if count >= 100:
                raise CoworkerError("preview_limit", "Your daily action-preview limit has been reached.", 429)
            if spec.requires_future_start:
                self._future(request.payload.start_at)
                self._require_live_reminder(body["payload"])
            action_id = str(uuid4())
            expires = utcnow() + timedelta(seconds=spec.approval_ttl_seconds)
            preview = {
                "version": 7 if transaction_binding is not None else 6 if spec.transaction_class is not None else 5 if spec.social_publish else 4 if spec.owned_artifact_required else 3 if spec.attachments_allowed else 2,
                "provider": connection.provider,
                "connection_id": connection.id,
                "account": connection.email,
                "subject_id": connection.subject,
                "payload": body["payload"],
                **spec.policy_manifest(),
                "attachments": attachments,
                **({"shared_artifact": shared_artifact} if spec.owned_artifact_required else {}),
                **({"reply_context": reply_context} if spec.thread_reply else {}),
                **({"source_binding": dict(source_binding)} if source_binding is not None else {}),
                **({"transaction_binding": dict(transaction_binding)} if transaction_binding is not None else {}),
                "expires_at": iso(expires),
            }
            preview["approval_scope"] = build_approval_scope(preview)
            row = ExternalAction(id=action_id, owner_id=owner, connection_id=connection.id, idempotency_key=key,
                                 fingerprint=fingerprint, kind=request.payload.kind, preview=preview,
                                 preview_hash=digest(preview), expires_at=expires)
            db.add(row)
            self._audit(db, owner, action_id, "action.prepared")
            db.flush()
            return action_dto(row)

    def promote_proposal(
        self,
        owner: str,
        run_id: str,
        proposal_id: str,
        proposal_hash: str,
        connection_id: str,
    ):
        if not self.settings.agent_action_proposals_enabled:
            raise CoworkerError(
                "action_proposals_disabled",
                "Agent action proposals are not enabled in this deployment.",
                503,
            )
        self.enabled()
        with self.sessions.begin() as db:
            self._account(db, owner)
            proposal = db.scalar(select(ActionProposal).where(
                ActionProposal.id == proposal_id,
                ActionProposal.owner_id == owner,
                ActionProposal.agent_run_id == run_id,
            ).with_for_update())
            if proposal is None:
                raise not_found()
            if not hmac.compare_digest(proposal.proposal_hash, proposal_hash):
                raise CoworkerError(
                    "proposal_changed",
                    "This proposal changed. Review it again before promoting.",
                    409,
                )
            if (
                proposal.kind == "social_publish_linkedin"
                and not self.settings.agent_linkedin_proposals_enabled
            ):
                raise CoworkerError(
                    "linkedin_action_proposals_disabled",
                    "LinkedIn Agent proposals are not enabled in this deployment.",
                    503,
                )
            if proposal.state == "promoted":
                if (
                    proposal.promotion_connection_id != connection_id
                    or not proposal.promoted_action_id
                ):
                    raise CoworkerError(
                        "proposal_already_promoted",
                        "This proposal was already promoted with a different connection.",
                        409,
                    )
                action = self._action(
                    db,
                    owner,
                    proposal.promoted_action_id,
                    lock=False,
                )
                return action_dto(action)
            if proposal.state == "suggested" and aware(proposal.expires_at) <= utcnow():
                proposal.state = "expired"
            if proposal.state in {"dismissed", "expired"}:
                raise CoworkerError(
                    "proposal_unavailable",
                    "This proposal is no longer available for promotion.",
                    409,
                )
            if proposal.state == "promoting":
                if proposal.promotion_connection_id != connection_id:
                    raise CoworkerError(
                        "proposal_promotion_in_progress",
                        "This proposal is already being promoted with another connection.",
                        409,
                    )
            elif proposal.state == "suggested":
                proposal.state = "promoting"
                proposal.promotion_connection_id = connection_id
                self._audit(
                    db,
                    owner,
                    proposal.id,
                    "agent_action_proposal_promotion_reserved",
                )
            else:
                raise CoworkerError(
                    "proposal_unavailable",
                    "This proposal is not available for promotion.",
                    409,
                )
            payload = dict(proposal.payload)

        try:
            request = ActionPrepare.model_validate({
                "connection_id": connection_id,
                "payload": payload,
            })
            action = self.prepare(
                owner,
                request,
                "agent-proposal:" + proposal_id,
            )
        except Exception:
            with self.sessions.begin() as db:
                proposal = db.scalar(select(ActionProposal).where(
                    ActionProposal.id == proposal_id,
                    ActionProposal.owner_id == owner,
                    ActionProposal.agent_run_id == run_id,
                ).with_for_update())
                if (
                    proposal is not None
                    and proposal.state == "promoting"
                    and proposal.promoted_action_id is None
                    and proposal.promotion_connection_id == connection_id
                ):
                    proposal.state = "suggested"
                    proposal.promotion_connection_id = None
            raise

        with self.sessions.begin() as db:
            proposal = db.scalar(select(ActionProposal).where(
                ActionProposal.id == proposal_id,
                ActionProposal.owner_id == owner,
                ActionProposal.agent_run_id == run_id,
            ).with_for_update())
            if proposal is None:
                raise not_found()
            if proposal.state == "promoted":
                if proposal.promoted_action_id != action["id"]:
                    raise CoworkerError(
                        "proposal_promotion_conflict",
                        "This proposal promotion could not be reconciled.",
                        409,
                    )
                return action
            if (
                proposal.state != "promoting"
                or proposal.promotion_connection_id != connection_id
            ):
                raise CoworkerError(
                    "proposal_promotion_conflict",
                    "This proposal promotion could not be reconciled.",
                    409,
                )
            proposal.state = "promoted"
            proposal.promoted_action_id = action["id"]
            proposal.promoted_at = utcnow()
            self._audit(
                db,
                owner,
                proposal.id,
                "agent_action_proposal_promoted",
            )
            return action

    @staticmethod
    def _future(start):
        if not utcnow() < start < utcnow() + timedelta(days=366):
            raise CoworkerError("event_time", "Choose a future event within the next year.", 422)

    def approve(self, owner, action_id, preview_hash):
        with self.sessions.begin() as db:
            self._account(db, owner)
            snapshot = self._action(db, owner, action_id, lock=False)
            connection = self._connection(db, owner, snapshot.connection_id)
            row = self._action(db, owner, action_id)
            if not hmac.compare_digest(row.preview_hash, preview_hash) or digest(row.preview) != row.preview_hash:
                raise CoworkerError("approval_changed", "The preview changed. Review it again before approving.", 409)
            spec = validate_approval_scope(row.preview)
            self._validate_negotiation_source_binding(db, owner, row.id, row.preview)
            self._validate_transaction_source_binding(
                db,
                owner,
                row.id,
                row.preview,
                allowed_states=None if row.approved_at else {"awaiting_approval"},
                require_fresh_terms=row.approved_at is None,
            )
            if row.approved_at:  # Replayed approval never dispatches a new action.
                return action_dto(row)
            self.enabled()
            self._require_optional_feature(spec, connection.provider)
            if row.state != "awaiting_approval" or aware(row.expires_at) <= utcnow() or not connection.active:
                raise CoworkerError("approval_expired", "This preview is no longer available for approval. Prepare a new one.", 409)
            if spec.requires_future_start:
                self._future(datetime.fromisoformat(row.preview["payload"]["start_at"]))
                self._require_live_reminder(row.preview["payload"])
            today = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
            count = db.scalar(select(func.count()).select_from(ExternalAction).where(ExternalAction.owner_id == owner, ExternalAction.approved_at >= today))
            if count >= self.settings.max_daily_actions:
                raise CoworkerError("action_limit", "Your daily external-action limit has been reached.", 429)
            row.state, row.approved_at = "queued", utcnow()
            row.expires_at = min(
                aware(row.expires_at),
                utcnow() + timedelta(seconds=spec.execution_ttl_seconds),
            )
            self._agent_checkpoint(
                db,
                row,
                "action_approved",
                {
                    "action_state": "queued",
                    "preview_hash": row.preview_hash,
                    "blind_retry_allowed": False,
                },
            )
            self._audit(db, owner, action_id, "action.approved")
            return action_dto(row)

    def cancel(self, owner, action_id):
        with self.sessions.begin() as db:
            row = self._action(db, owner, action_id)
            if row.state in {"awaiting_approval", "queued"}:
                row.state, row.finished_at = "cancelled", utcnow()
                self._audit(db, owner, action_id, "action.cancelled")
            elif row.state != "cancelled":
                raise CoworkerError("execution_started", "Execution may already have started. Check the action result before making changes.", 409)
            return action_dto(row)

    def list(self, owner):
        with self.sessions() as db:
            return [action_dto(row) for row in db.scalars(select(ExternalAction).where(ExternalAction.owner_id == owner).order_by(ExternalAction.created_at.desc()).limit(50))]

    def get(self, owner, action_id):
        with self.sessions() as db:
            row = self._action(db, owner, action_id, lock=False)
            result = action_dto(row)
            result["audit"] = [{"action": event.action, "created_at": _action_time(event.created_at)} for event in db.scalars(
                select(AuditEvent).where(AuditEvent.owner_id == owner, AuditEvent.resource_id == action_id).order_by(AuditEvent.created_at))]
            return result

    def worker_get(self, action_id):
        with self.sessions() as db:
            row = db.get(ExternalAction, action_id)
            if not row:
                raise not_found()
            return action_dto(row) | {"owner_id": row.owner_id}

    def reserve_reconciliation(self, owner, action_id):
        with self.sessions.begin() as db:
            row = self._action(db, owner, action_id)
            spec = validate_approval_scope(row.preview)
            if row.state != "outcome_unknown" or not spec.reconcile_supported:
                raise CoworkerError("reconciliation_unavailable", "This uncertain action cannot be reconciled with its connected service.", 409)
            checks = db.scalars(select(AuditEvent).where(AuditEvent.owner_id == owner, AuditEvent.resource_id == action_id,
                                AuditEvent.action == "action.reconciliation_requested").order_by(AuditEvent.created_at.desc()).limit(10)).all()
            if len(checks) >= 10 or checks and aware(checks[0].created_at) > utcnow() - timedelta(minutes=1):
                raise CoworkerError("reconciliation_limit", "Wait a minute between result checks. After ten checks, inspect the connected service directly.", 429)
            self._audit(db, owner, action_id, "action.reconciliation_requested")
            return action_dto(row)

    def claim_execution(self, action_id):
        """Commit BEFORE any provider mutation; no path resets this claim."""
        self.enabled()
        with self.sessions.begin() as db:
            snapshot = db.get(ExternalAction, action_id)
            if not snapshot:
                raise not_found()
            connection = self._connection(db, snapshot.owner_id, snapshot.connection_id)
            row = self._action(db, snapshot.owner_id, action_id)
            if row.state != "queued":
                return None
            if not connection.active:
                row.state, row.finished_at = "cancelled", utcnow()
                return None
            if aware(row.expires_at) <= utcnow():
                row.state, row.finished_at = "expired", utcnow()
                self._audit(db, row.owner_id, row.id, "action.expired")
                return None
            if (not row.approved_at or digest(row.preview) != row.preview_hash or
                    row.preview["connection_id"] != connection.id or row.preview["account"] != connection.email or
                    row.preview["subject_id"] != connection.subject):
                raise CoworkerError("approval_changed", "Action approval could not be verified.", 409)
            spec = validate_approval_scope(row.preview)
            try:
                self._validate_negotiation_source_binding(
                    db,
                    row.owner_id,
                    row.id,
                    row.preview,
                )
                self._validate_transaction_source_binding(
                    db,
                    row.owner_id,
                    row.id,
                    row.preview,
                    allowed_states={"awaiting_approval", "approved", "executing"},
                    require_fresh_terms=True,
                )
            except CoworkerError as error:
                row.state, row.finished_at, row.error_code = (
                    "cancelled",
                    utcnow(),
                    error.code,
                )
                self._audit(db, row.owner_id, row.id, "action.cancelled")
                return None
            if connection.provider not in spec.providers or connection.capability != spec.capability:
                raise CoworkerError("approval_changed", "Action authorization no longer matches the connection.", 409)
            optional_failure = self._optional_feature_error(spec, connection.provider)
            if optional_failure is not None:
                row.state, row.finished_at, row.error_code = (
                    "cancelled",
                    utcnow(),
                    optional_failure[0],
                )
                self._audit(db, row.owner_id, row.id, "action.cancelled")
                return None
            if spec.requires_future_start:
                try:
                    self._future(datetime.fromisoformat(row.preview["payload"]["start_at"]))
                    self._require_live_reminder(row.preview["payload"])
                except CoworkerError as error:
                    row.state, row.finished_at, row.error_code = (
                        "failed",
                        utcnow(),
                        error.code,
                    )
                    self._audit(db, row.owner_id, row.id, "action.failed")
                    return None
            row.state, row.started_at = "executing", utcnow()
            self._agent_checkpoint(
                db,
                row,
                "action_execution_claimed",
                {
                    "action_state": "executing",
                    "preview_hash": row.preview_hash,
                    "blind_retry_allowed": False,
                    "recovery_policy": "reconcile_only",
                },
            )
            self._audit(db, row.owner_id, row.id, "action.execution_started")
            return action_dto(row)

    def finish(self, action_id, state, receipt=None, error_code=None, unstarted=False):
        if state not in {"succeeded", "failed", "outcome_unknown"}:
            raise ValueError("Invalid action result")
        with self.sessions.begin() as db:
            row = db.scalar(select(ExternalAction).where(ExternalAction.id == action_id).with_for_update())
            if not row or row.state not in {"queued", "executing", "outcome_unknown"} or unstarted and row.state != "queued":
                return
            # An unverified late failure or another inconclusive provider
            # reconciliation cannot establish a new outcome. Keep the original
            # error, finish time, checkpoint, audit, and transaction evidence
            # stable until a confirmed provider receipt resolves uncertainty.
            # No authenticated negative-outcome evidence contract exists.
            if row.state == "outcome_unknown" and state != "succeeded":
                return
            # A late confirmed response may resolve a previously uncertain
            # attempt. Unknown outcomes never overwrite confirmed receipts.
            if state == "succeeded" and (not row.started_at or not receipt):
                raise ValueError("A provider receipt is required")
            if row.state == "queued" and state == "outcome_unknown":
                state = "failed"  # No execution claim: no provider mutation.
            row.state, row.receipt, row.error_code, row.finished_at = state, receipt, error_code, utcnow()
            if state == "succeeded":
                self._agent_checkpoint(
                    db,
                    row,
                    "action_result_verified",
                    {
                        "action_state": "succeeded",
                        "provider_confirmed": True,
                        "receipt_sha256": digest(receipt) if receipt else None,
                        "blind_retry_allowed": False,
                    },
                )
            elif state == "outcome_unknown":
                self._agent_checkpoint(
                    db,
                    row,
                    "action_outcome_unknown",
                    {
                        "action_state": "outcome_unknown",
                        "error_code": error_code,
                        "blind_retry_allowed": False,
                        "recovery_policy": "reconcile_or_manual_verify",
                    },
                )
            self._audit(db, row.owner_id, row.id, "action." + state)

    def claim_outbox(self, *, worker_id: str | None = None, limit: int = 20):
        now = utcnow()
        with self.sessions.begin() as db:
            # Lock the worker before any dispatchable action rows. Drain requests
            # use the same worker-first order, so no new claim can cross the
            # running -> draining transition.
            worker = (
                lock_running_worker(
                    db,
                    worker_id=worker_id,
                    task_queue=self.settings.task_queue,
                    now=now,
                    heartbeat_ttl_seconds=WORKER_HEARTBEAT_TTL_SECONDS,
                )
                if worker_id is not None
                else None
            )
            # Deadline and lost-activity reconciliation is not new dispatch
            # authority, so it remains available even with no worker identity.
            for row in db.scalars(select(ExternalAction).where(ExternalAction.state.in_(["awaiting_approval", "queued"]), ExternalAction.expires_at <= now).with_for_update(skip_locked=True)):
                row.state, row.finished_at = "expired", now
                self._audit(db, row.owner_id, row.id, "action.expired")
            # A lost workflow/activity cannot leave a claimed send displaying
            # "executing" forever. Reconciliation is read-only afterward.
            for row in db.scalars(select(ExternalAction).where(ExternalAction.state == "executing", ExternalAction.started_at < now - timedelta(minutes=10)).with_for_update(skip_locked=True)):
                row.state, row.finished_at, row.error_code = "outcome_unknown", now, "worker_interrupted"
                self._agent_checkpoint(
                    db,
                    row,
                    "action_outcome_unknown",
                    {
                        "action_state": "outcome_unknown",
                        "error_code": "worker_interrupted",
                        "blind_retry_allowed": False,
                        "recovery_policy": "reconcile_or_manual_verify",
                    },
                )
                self._audit(db, row.owner_id, row.id, "action.outcome_unknown")
            db.execute(update(OAuthAttempt).where(OAuthAttempt.expires_at <= now, OAuthAttempt.verifier_ciphertext != "").values(verifier_ciphertext="", consumed=True))
            if not self.settings.actions_enabled or worker is None:
                return []
            rows = db.scalars(select(ExternalAction).where(
                ExternalAction.state == "queued",
                ExternalAction.delivered.is_(False),
                or_(ExternalAction.agent_run_id.is_(None), ExternalAction.agent_ready.is_(True)),
                or_(ExternalAction.lease_until.is_(None), ExternalAction.lease_until < now),
            ).order_by(ExternalAction.created_at).limit(limit).with_for_update(skip_locked=True)).all()
            for row in rows:
                row.lease_until = now + timedelta(seconds=30)
                add_worker_claim(
                    db, worker=worker, claim_type="action_dispatch",
                    resource_id=row.id, now=now,
                )
            return [row.id for row in rows]

    def delivered(self, action_id):
        with self.sessions.begin() as db:
            db.execute(update(ExternalAction).where(ExternalAction.id == action_id).values(delivered=True))
