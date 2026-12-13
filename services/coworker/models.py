from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, Integer, JSON, String, Text, UniqueConstraint, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Account(Base):
    __tablename__ = "cw_accounts"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    issuer: Mapped[str] = mapped_column(String(512))
    subject: Mapped[str] = mapped_column(String(128))
    storage_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    preferences: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (UniqueConstraint("issuer", "subject"),)


class Workspace(Base):
    __tablename__ = "cw_workspaces"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), unique=True)
    name: Mapped[str] = mapped_column(String(100), default="My workspace")


class Project(Base):
    __tablename__ = "cw_projects"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(Text, default="")
    revision: Mapped[int] = mapped_column(Integer, default=1)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint("owner_id", "idempotency_key", name="uq_cw_projects_owner_key"),
        UniqueConstraint("id", "owner_id", name="uq_cw_projects_id_owner"),
    )


class ProjectResource(Base):
    __tablename__ = "cw_project_resources"
    project_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    resource_type: Mapped[str] = mapped_column(String(16), primary_key=True)
    resource_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    __table_args__ = (
        ForeignKeyConstraint(["project_id", "owner_id"], ["cw_projects.id", "cw_projects.owner_id"]),
        CheckConstraint("resource_type IN ('conversation', 'document')", name="ck_cw_project_resource_type"),
    )


class GitHubConnectAttempt(Base):
    __tablename__ = "cw_github_connect_attempts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    project_id: Mapped[str] = mapped_column(String(36))
    state_hash: Mapped[str] = mapped_column(String(64), unique=True)
    stage: Mapped[str] = mapped_column(String(24))
    code_verifier_ciphertext: Mapped[str] = mapped_column(Text, default="")
    user_access_token_ciphertext: Mapped[str] = mapped_column(Text, default="")
    github_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    github_login: Mapped[str] = mapped_column(String(39), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        ForeignKeyConstraint(["project_id", "owner_id"], ["cw_projects.id", "cw_projects.owner_id"]),
        Index("cw_github_connect_attempts_owner_created", "owner_id", "created_at"),
        Index("cw_github_connect_attempts_expiry", "stage", "expires_at"),
    )


class GitHubInstallation(Base):
    __tablename__ = "cw_github_installations"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    installation_id: Mapped[int] = mapped_column(BigInteger)
    github_user_id: Mapped[int] = mapped_column(BigInteger)
    github_login: Mapped[str] = mapped_column(String(39))
    account_id: Mapped[int] = mapped_column(BigInteger)
    account_login: Mapped[str] = mapped_column(String(255))
    account_type: Mapped[str] = mapped_column(String(16))
    permissions: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    user_token_bundle_ciphertext: Mapped[str] = mapped_column(Text, default="")
    access_token_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    refresh_token_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint("owner_id", "installation_id", name="uq_cw_github_install_owner_install"),
        UniqueConstraint("id", "owner_id", name="uq_cw_github_install_id_owner"),
        Index("cw_github_install_owner_active", "owner_id", "active"),
    )


class GitHubRepositoryBinding(Base):
    __tablename__ = "cw_github_repository_bindings"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    project_id: Mapped[str] = mapped_column(String(36))
    installation_record_id: Mapped[str] = mapped_column(String(36))
    repository_id: Mapped[int] = mapped_column(BigInteger)
    full_name: Mapped[str] = mapped_column(String(255))
    default_branch: Mapped[str] = mapped_column(String(255))
    permissions: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        ForeignKeyConstraint(["project_id", "owner_id"], ["cw_projects.id", "cw_projects.owner_id"]),
        ForeignKeyConstraint(["installation_record_id", "owner_id"], ["cw_github_installations.id", "cw_github_installations.owner_id"]),
        UniqueConstraint("owner_id", "project_id", name="uq_cw_github_binding_owner_project"),
        Index("cw_github_binding_owner_project", "owner_id", "project_id", "active"),
    )


class Conversation(Base):
    __tablename__ = "cw_conversations"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(160))
    message_sequence: Mapped[int] = mapped_column(Integer, default=0)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint("owner_id", "idempotency_key", name="uq_cw_conversations_owner_key"),
        UniqueConstraint("id", "owner_id", name="uq_cw_conversations_id_owner"),
    )


class ConversationMessage(Base):
    __tablename__ = "cw_conversation_messages"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String(36), index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    client_request_key: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))
    sequence: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    selected_sources: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    resource_links: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    assistant_reply: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        ForeignKeyConstraint(["conversation_id", "owner_id"], ["cw_conversations.id", "cw_conversations.owner_id"]),
        UniqueConstraint("conversation_id", "client_request_key", name="uq_cw_messages_conversation_key"),
        UniqueConstraint("conversation_id", "sequence", name="uq_cw_messages_conversation_sequence"),
    )


class Document(Base):
    __tablename__ = "cw_documents"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("cw_workspaces.id"))
    filename: Mapped[str] = mapped_column(String(160))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)


class DocumentVersion(Base):
    __tablename__ = "cw_document_versions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    document_id: Mapped[str] = mapped_column(ForeignKey("cw_documents.id"), index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    kind: Mapped[str] = mapped_column(String(10))
    byte_size: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64))
    object_key: Mapped[str] = mapped_column(String(512))
    state: Mapped[str] = mapped_column(String(30), default="awaiting_upload")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (UniqueConstraint("document_id", "version"),)


class Task(Base):
    __tablename__ = "cw_tasks"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"))
    workspace_id: Mapped[str] = mapped_column(ForeignKey("cw_workspaces.id"))
    idempotency_key: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))
    workflow_version: Mapped[str] = mapped_column(String(40), default="report_email_v1")
    instruction: Mapped[str] = mapped_column(Text)
    notes: Mapped[str] = mapped_column(Text)
    output_language: Mapped[str] = mapped_column(String(35))
    input_versions: Mapped[list[str]] = mapped_column(JSON, default=list)
    agent_run_id: Mapped[str | None] = mapped_column(String(36), index=True)
    agent_step_id: Mapped[str | None] = mapped_column(String(36), index=True)
    state: Mapped[str] = mapped_column(String(30), default="queued")
    phase: Mapped[str] = mapped_column(String(30), default="queued")
    event_sequence: Mapped[int] = mapped_column(Integer, default=0)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    error_code: Mapped[str | None] = mapped_column(String(60))
    message: Mapped[str] = mapped_column(String(300), default="Queued for your coworker.")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("owner_id", "idempotency_key"),
        Index("cw_tasks_owner_created", "owner_id", "created_at"),
        Index("cw_tasks_state_deadline", "state", "deadline_at"),
    )


class Step(Base):
    __tablename__ = "cw_steps"
    task_id: Mapped[str] = mapped_column(ForeignKey("cw_tasks.id"), primary_key=True)
    phase: Mapped[str] = mapped_column(String(30), primary_key=True)
    output: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReviewedSkillPublication(Base):
    __tablename__ = "cw_reviewed_skill_publications"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    skill_name: Mapped[str] = mapped_column(String(60))
    publication_version: Mapped[str] = mapped_column(String(80))
    task_workflow_version: Mapped[str] = mapped_column(String(80))
    manifest_version: Mapped[str] = mapped_column(String(80))
    review_sha256: Mapped[str] = mapped_column(String(64))
    publication_sha256: Mapped[str] = mapped_column(String(64))
    source_revision: Mapped[str] = mapped_column(String(40))
    tool_names: Mapped[list[str]] = mapped_column(JSON, default=list)
    resource_limits: Mapped[dict[str, int]] = mapped_column(JSON, default=dict)
    manifest: Mapped[dict[str, Any]] = mapped_column(JSON)
    rollback_target_version: Mapped[str | None] = mapped_column(String(80))
    state: Mapped[str] = mapped_column(String(20), default="published")
    published_by: Mapped[str] = mapped_column(String(200), nullable=False, default="operator")
    publication_reason: Mapped[str] = mapped_column(String(500), nullable=False, default="reviewed publication")
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint(
            "skill_name", "publication_version",
            name="uq_cw_reviewed_skill_publication_version",
        ),
        Index(
            "cw_reviewed_skill_publications_skill_state",
            "skill_name", "state",
        ),
    )


class ReviewedSkillRegistryEvent(Base):
    """Append-only operator control history for reviewed-skill release actions."""
    __tablename__ = "cw_reviewed_skill_registry_events"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    skill_name: Mapped[str] = mapped_column(String(60))
    publication_id: Mapped[str | None] = mapped_column(
        ForeignKey("cw_reviewed_skill_publications.id")
    )
    event_type: Mapped[str] = mapped_column(String(60))
    actor_reference: Mapped[str] = mapped_column(String(200))
    reason: Mapped[str] = mapped_column(String(500))
    # ``metadata`` is reserved by SQLAlchemy DeclarativeBase; keep the
    # existing database column name while using a safe Python attribute.
    event_metadata: Mapped[dict[str, Any]] = mapped_column("metadata", JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        Index(
            "cw_reviewed_skill_registry_events_skill_created",
            "skill_name", "created_at",
        ),
    )


class ReviewedSkillSelection(Base):
    __tablename__ = "cw_reviewed_skill_selections"
    skill_name: Mapped[str] = mapped_column(String(60), primary_key=True)
    publication_id: Mapped[str] = mapped_column(
        ForeignKey("cw_reviewed_skill_publications.id"),
        unique=True,
    )
    generation: Mapped[int] = mapped_column(Integer, default=1)
    state: Mapped[str] = mapped_column(String(20), default="selected")
    updated_by: Mapped[str] = mapped_column(String(200))
    reason: Mapped[str] = mapped_column(String(500))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Outbox(Base):
    __tablename__ = "cw_outbox"
    task_id: Mapped[str] = mapped_column(ForeignKey("cw_tasks.id"), primary_key=True)
    delivered: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)


class WorkerInstance(Base):
    __tablename__ = "cw_worker_instances"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    task_queue: Mapped[str] = mapped_column(String(160), index=True)
    source_revision: Mapped[str] = mapped_column(String(40))
    build_digest: Mapped[str | None] = mapped_column(String(64))
    schema_revision: Mapped[str | None] = mapped_column(String(32))
    model_provider: Mapped[str | None] = mapped_column(String(32))
    model_id: Mapped[str | None] = mapped_column(String(120))
    runtime_identity_sha256: Mapped[str | None] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(20), default="starting")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    drain_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    drain_requested_by: Mapped[str | None] = mapped_column(String(200))
    drain_reason: Mapped[str | None] = mapped_column(String(500))
    drained_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        Index(
            "cw_worker_instances_queue_state_heartbeat",
            "task_queue", "state", "heartbeat_at",
        ),
        Index(
            "cw_worker_instances_revision_state",
            "source_revision", "state",
        ),
    )


class WorkerClaim(Base):
    """Durable dispatch-attempt ledger; active rows block worker drain certification."""

    __tablename__ = "cw_worker_claims"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    worker_id: Mapped[str] = mapped_column(
        ForeignKey("cw_worker_instances.id"),
    )
    task_queue: Mapped[str] = mapped_column(String(160))
    claim_type: Mapped[str] = mapped_column(String(30))
    resource_id: Mapped[str] = mapped_column(String(128))
    state: Mapped[str] = mapped_column(String(20), default="active")
    claimed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        CheckConstraint(
            "claim_type IN ('task_dispatch','agent_dispatch','action_dispatch')",
            name="ck_cw_worker_claims_claim_type",
        ),
        CheckConstraint(
            "state IN ('active','completed')",
            name="ck_cw_worker_claims_state",
        ),
        Index(
            "cw_worker_claims_worker_state_claimed",
            "worker_id", "state", "claimed_at",
        ),
        Index(
            "cw_worker_claims_queue_state",
            "task_queue", "state",
        ),
        Index(
            "uq_cw_worker_claims_active_resource",
            "worker_id", "claim_type", "resource_id",
            unique=True,
            postgresql_where=text("state = 'active'"),
            sqlite_where=text("state = 'active'"),
        ),
    )


class TaskEvent(Base):
    __tablename__ = "cw_task_events"
    task_id: Mapped[str] = mapped_column(ForeignKey("cw_tasks.id"), primary_key=True)
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True)
    state: Mapped[str] = mapped_column(String(30))
    phase: Mapped[str] = mapped_column(String(30))
    message: Mapped[str] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Artifact(Base):
    __tablename__ = "cw_artifacts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    task_id: Mapped[str | None] = mapped_column(ForeignKey("cw_tasks.id"), index=True)
    sandbox_execution_id: Mapped[str | None] = mapped_column(
        ForeignKey("cw_sandbox_executions.id"), index=True
    )
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    artifact_class: Mapped[str] = mapped_column(String(30), default="task_output")
    filename: Mapped[str] = mapped_column(String(160))
    content_type: Mapped[str] = mapped_column(String(100))
    object_key: Mapped[str] = mapped_column(String(512))
    sha256: Mapped[str] = mapped_column(String(64))
    byte_size: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("task_id", "filename"),
        UniqueConstraint(
            "sandbox_execution_id", "filename",
            name="uq_cw_artifacts_sandbox_execution_filename",
        ),
        Index("cw_artifacts_owner_class_expiry", "owner_id", "artifact_class", "expires_at"),
    )


class DailyUsage(Base):
    __tablename__ = "cw_daily_usage"
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), primary_key=True)
    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    allocated_tokens: Mapped[int] = mapped_column(Integer, default=0)
    task_count: Mapped[int] = mapped_column(Integer, default=0)


class ModelAttempt(Base):
    __tablename__ = "cw_model_attempts"
    task_id: Mapped[str] = mapped_column(ForeignKey("cw_tasks.id"), primary_key=True)
    attempt: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"))
    day: Mapped[str] = mapped_column(String(10))
    reserved_tokens: Mapped[int] = mapped_column(Integer)
    charged_tokens: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(30), default="reserved")
    model: Mapped[str] = mapped_column(String(120))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ProviderDailyUsage(Base):
    __tablename__ = "cw_provider_daily_usage"
    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    allocated_tokens: Mapped[int] = mapped_column(BigInteger, default=0)


class ProviderLease(Base):
    __tablename__ = "cw_provider_leases"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    lease_key: Mapped[str] = mapped_column(String(160), unique=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20))
    resource_id: Mapped[str] = mapped_column(String(64))
    sequence: Mapped[int] = mapped_column(Integer)
    reserved_tokens: Mapped[int] = mapped_column(Integer)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AuditEvent(Base):
    __tablename__ = "cw_audit_events"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    resource_id: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(60))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OAuthAttempt(Base):
    __tablename__ = "cw_oauth_attempts"
    state_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    capability: Mapped[str] = mapped_column(String(20))
    provider: Mapped[str] = mapped_column(String(20), default="google")
    verifier_ciphertext: Mapped[str] = mapped_column(Text)
    consumed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Connection(Base):
    __tablename__ = "cw_connections"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    provider: Mapped[str] = mapped_column(String(20), default="google")
    capability: Mapped[str] = mapped_column(String(20))
    subject: Mapped[str] = mapped_column(String(255))
    email: Mapped[str] = mapped_column(String(254))
    scopes: Mapped[list[str]] = mapped_column(JSON)
    token_ciphertext: Mapped[str] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ActionRecipient(Base):
    __tablename__ = "cw_action_recipients"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    name: Mapped[str] = mapped_column(String(80))
    name_key: Mapped[str] = mapped_column(String(160))
    email: Mapped[str] = mapped_column(String(254))
    email_key: Mapped[str] = mapped_column(String(254))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint("owner_id", "name_key", name="uq_cw_action_recipients_owner_name"),
        UniqueConstraint("owner_id", "email_key", name="uq_cw_action_recipients_owner_email"),
        Index("cw_action_recipients_owner_name", "owner_id", "name_key"),
    )


class ExternalAction(Base):
    __tablename__ = "cw_external_actions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"))
    connection_id: Mapped[str] = mapped_column(ForeignKey("cw_connections.id"))
    idempotency_key: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(30))
    preview: Mapped[dict[str, Any]] = mapped_column(JSON)
    preview_hash: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(30), default="awaiting_approval")
    receipt: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    error_code: Mapped[str | None] = mapped_column(String(60))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivered: Mapped[bool] = mapped_column(Boolean, default=False)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    agent_run_id: Mapped[str | None] = mapped_column(String(36), index=True)
    agent_ready: Mapped[bool] = mapped_column(Boolean, default=False)
    __table_args__ = (
        UniqueConstraint("owner_id", "idempotency_key"),
        Index("cw_actions_owner_created", "owner_id", "created_at"),
        Index("cw_actions_dispatch", "state", "delivered", "lease_until"),
    )


class ExecutionGrant(Base):
    __tablename__ = "cw_execution_grants"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    action_id: Mapped[str] = mapped_column(ForeignKey("cw_external_actions.id"), index=True)
    connection_id: Mapped[str] = mapped_column(ForeignKey("cw_connections.id"), index=True)
    purpose: Mapped[str] = mapped_column(String(20))
    provider: Mapped[str] = mapped_column(String(20))
    capability: Mapped[str] = mapped_column(String(20))
    action_kind: Mapped[str] = mapped_column(String(30))
    action_version: Mapped[str] = mapped_column(String(20))
    audience: Mapped[str] = mapped_column(String(80))
    required_scopes: Mapped[list[str]] = mapped_column(JSON, default=list)
    destinations_sha256: Mapped[str] = mapped_column(String(64))
    preview_hash: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(20), default="active")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint(
            "action_id", "purpose", "preview_hash",
            name="uq_cw_execution_grants_action_purpose_preview",
        ),
        Index("cw_execution_grants_owner_state", "owner_id", "state"),
        Index("cw_execution_grants_action_created", "action_id", "created_at"),
        Index("cw_execution_grants_connection_state", "connection_id", "state"),
    )


class ConnectorReadGrant(Base):
    __tablename__ = "cw_connector_read_grants"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    connection_id: Mapped[str] = mapped_column(ForeignKey("cw_connections.id"), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))
    provider: Mapped[str] = mapped_column(String(20))
    capability: Mapped[str] = mapped_column(String(30))
    operation: Mapped[str] = mapped_column(String(60))
    contract_version: Mapped[str] = mapped_column(String(20))
    audience: Mapped[str] = mapped_column(String(80))
    required_scopes: Mapped[list[str]] = mapped_column(JSON, default=list)
    purpose: Mapped[str] = mapped_column(String(40), default="agent_context")
    destination: Mapped[str] = mapped_column(String(60), default="planner_context")
    state: Mapped[str] = mapped_column(String(20), default="active")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint(
            "owner_id", "idempotency_key",
            name="uq_cw_connector_read_grants_owner_idempotency",
        ),
        Index("cw_connector_read_grants_owner_state", "owner_id", "state"),
        Index("cw_connector_read_grants_connection_state", "connection_id", "state"),
    )


class ConnectorCursor(Base):
    __tablename__ = "cw_connector_cursors"
    grant_id: Mapped[str] = mapped_column(
        ForeignKey("cw_connector_read_grants.id"), primary_key=True
    )
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    connection_id: Mapped[str] = mapped_column(ForeignKey("cw_connections.id"), index=True)
    provider: Mapped[str] = mapped_column(String(20))
    capability: Mapped[str] = mapped_column(String(30))
    cursor: Mapped[str | None] = mapped_column(Text)
    generation: Mapped[int] = mapped_column(Integer, default=1)
    state: Mapped[str] = mapped_column(String(20), default="active")
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        Index("cw_connector_cursors_owner_updated", "owner_id", "updated_at"),
        Index("cw_connector_cursors_connection", "connection_id"),
    )


class ConnectorSubscription(Base):
    __tablename__ = "cw_connector_subscriptions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    grant_id: Mapped[str] = mapped_column(
        ForeignKey("cw_connector_read_grants.id"), index=True
    )
    connection_id: Mapped[str] = mapped_column(ForeignKey("cw_connections.id"), index=True)
    provider: Mapped[str] = mapped_column(String(20))
    capability: Mapped[str] = mapped_column(String(30))
    kind: Mapped[str] = mapped_column(String(30))
    generation: Mapped[int] = mapped_column(Integer, default=1)
    state: Mapped[str] = mapped_column(String(20), default="pending")
    provider_subscription_id: Mapped[str | None] = mapped_column(String(512))
    provider_resource_id: Mapped[str | None] = mapped_column(String(512))
    token_hash: Mapped[str | None] = mapped_column(String(64))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    renew_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error_code: Mapped[str | None] = mapped_column(String(60))
    last_event_sequence: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint(
            "grant_id", "generation",
            name="uq_cw_connector_subscriptions_grant_generation",
        ),
        Index("cw_connector_subscriptions_owner_state", "owner_id", "state"),
        Index("cw_connector_subscriptions_grant_state", "grant_id", "state"),
        Index("cw_connector_subscriptions_due", "state", "renew_after"),
        Index(
            "cw_connector_subscriptions_provider_id",
            "provider", "provider_subscription_id",
        ),
    )


class ConnectorEvent(Base):
    __tablename__ = "cw_connector_events"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    grant_id: Mapped[str] = mapped_column(
        ForeignKey("cw_connector_read_grants.id"), index=True
    )
    subscription_id: Mapped[str] = mapped_column(
        ForeignKey("cw_connector_subscriptions.id"), index=True
    )
    provider: Mapped[str] = mapped_column(String(20))
    capability: Mapped[str] = mapped_column(String(30))
    provider_event_id: Mapped[str] = mapped_column(String(256))
    provider_sequence: Mapped[str | None] = mapped_column(String(64))
    provider_cursor_hint: Mapped[str | None] = mapped_column(String(1024))
    payload_sha256: Mapped[str] = mapped_column(String(64))
    synced_snapshot_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    state: Mapped[str] = mapped_column(String(20), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    claim_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(String(60))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint(
            "subscription_id", "provider_event_id",
            name="uq_cw_connector_events_subscription_event",
        ),
        Index("cw_connector_events_owner_state", "owner_id", "state"),
        Index("cw_connector_events_grant_state", "grant_id", "state"),
        Index("cw_connector_events_available", "state", "available_at"),
    )


class ConnectorSnapshot(Base):
    __tablename__ = "cw_connector_snapshots"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    grant_id: Mapped[str] = mapped_column(
        ForeignKey("cw_connector_read_grants.id"), index=True
    )
    connection_id: Mapped[str] = mapped_column(ForeignKey("cw_connections.id"), index=True)
    provider: Mapped[str] = mapped_column(String(20))
    capability: Mapped[str] = mapped_column(String(30))
    provider_resource_id: Mapped[str] = mapped_column(String(512))
    provider_version: Mapped[str] = mapped_column(String(128))
    content_sha256: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(20), default="active")
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint(
            "grant_id", "provider_resource_id",
            name="uq_cw_connector_snapshots_grant_resource",
        ),
        Index("cw_connector_snapshots_owner_updated", "owner_id", "updated_at"),
        Index("cw_connector_snapshots_grant_state", "grant_id", "state"),
    )


class ActionProposal(Base):
    __tablename__ = "cw_action_proposals"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    agent_run_id: Mapped[str] = mapped_column(ForeignKey("cw_agent_runs.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    rationale: Mapped[str] = mapped_column(String(300))
    proposal_hash: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(30), default="suggested")
    promotion_connection_id: Mapped[str | None] = mapped_column(ForeignKey("cw_connections.id"))
    promoted_action_id: Mapped[str | None] = mapped_column(ForeignKey("cw_external_actions.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    promoted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        Index("cw_action_proposals_run_created", "agent_run_id", "created_at"),
        Index("cw_action_proposals_owner_state", "owner_id", "state"),
    )


class MemoryFact(Base):
    __tablename__ = "cw_memory_facts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("cw_workspaces.id"), index=True)
    namespace: Mapped[str] = mapped_column(String(60))
    key: Mapped[str] = mapped_column(String(100))
    value: Mapped[str] = mapped_column(Text)
    language: Mapped[str] = mapped_column(String(35), default="auto")
    provenance_type: Mapped[str] = mapped_column(String(30), default="user")
    provenance_ref: Mapped[str | None] = mapped_column(String(128))
    version: Mapped[int] = mapped_column(Integer, default=1)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint("owner_id", "workspace_id", "namespace", "key"),
        Index("cw_memory_owner_updated", "owner_id", "updated_at"),
        Index("cw_memory_workspace_namespace", "workspace_id", "namespace"),
    )


class MemoryProposal(Base):
    __tablename__ = "cw_memory_proposals"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("cw_workspaces.id"), index=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("cw_agent_runs.id"), index=True)
    namespace: Mapped[str] = mapped_column(String(60))
    key: Mapped[str] = mapped_column(String(100))
    value: Mapped[str] = mapped_column(Text)
    language: Mapped[str] = mapped_column(String(35), default="auto")
    source_refs: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    state: Mapped[str] = mapped_column(String(30), default="proposed")
    accepted_fact_id: Mapped[str | None] = mapped_column(ForeignKey("cw_memory_facts.id"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        Index("cw_memory_proposals_owner_state", "owner_id", "state"),
        Index("cw_memory_proposals_run_created", "run_id", "created_at"),
    )


class PersonalGoal(Base):
    __tablename__ = "cw_personal_goals"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("cw_workspaces.id"), index=True)
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))
    objective: Mapped[str] = mapped_column(Text)
    success_criteria: Mapped[list[str]] = mapped_column(JSON, default=list)
    constraints: Mapped[list[str]] = mapped_column(JSON, default=list)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    revision: Mapped[int] = mapped_column(Integer, default=1)
    state: Mapped[str] = mapped_column(String(30), default="active")
    milestones: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    budget: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    authorized_resources: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    next_review_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint("owner_id", "idempotency_key", name="uq_cw_personal_goals_owner_idempotency"),
        ForeignKeyConstraint(
            ["project_id", "owner_id"],
            ["cw_projects.id", "cw_projects.owner_id"],
            name="fk_cw_personal_goals_project_owner",
        ),
        Index("cw_personal_goals_owner_created", "owner_id", "created_at"),
        Index("cw_personal_goals_workspace_state", "workspace_id", "state"),
        Index("cw_personal_goals_owner_project_state", "owner_id", "project_id", "state"),
    )


class PersonalGoalRevision(Base):
    __tablename__ = "cw_personal_goal_revisions"
    goal_id: Mapped[str] = mapped_column(ForeignKey("cw_personal_goals.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        Index("cw_personal_goal_revisions_owner_goal", "owner_id", "goal_id"),
    )


class Transaction(Base):
    """Owner-scoped business intent/state, separate from provider mutation."""

    __tablename__ = "cw_transactions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("cw_workspaces.id"), index=True)
    connection_id: Mapped[str | None] = mapped_column(ForeignKey("cw_connections.id"), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))
    transaction_kind: Mapped[str] = mapped_column(String(40))
    provider: Mapped[str] = mapped_column(String(40))
    provider_account_ref: Mapped[str | None] = mapped_column(String(255))
    state: Mapped[str] = mapped_column(String(30), default="draft")
    revision: Mapped[int] = mapped_column(Integer, default=1)
    current_terms_revision: Mapped[int | None] = mapped_column(Integer)
    currency: Mapped[str | None] = mapped_column(String(3))
    counterparty: Mapped[str | None] = mapped_column(String(300))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint("owner_id", "idempotency_key", name="uq_cw_transactions_owner_idempotency"),
        UniqueConstraint("id", "owner_id", name="uq_cw_transactions_id_owner"),
        CheckConstraint(
            "state IN ('draft','terms_ready','awaiting_review','awaiting_approval','approved','executing','confirmed','cancelled','expired','failed','outcome_unknown')",
            name="ck_cw_transactions_state",
        ),
        CheckConstraint(
            "revision >= 1",
            name="ck_cw_transactions_revision",
        ),
        CheckConstraint(
            "current_terms_revision IS NULL OR current_terms_revision >= 1",
            name="ck_cw_transactions_current_terms_revision",
        ),
        CheckConstraint(
            "currency IS NULL OR (length(currency) = 3 AND currency = upper(currency))",
            name="ck_cw_transactions_currency",
        ),
        Index("cw_transactions_owner_updated", "owner_id", "updated_at"),
        Index("cw_transactions_workspace_state", "workspace_id", "state"),
        Index("cw_transactions_provider_state", "provider", "state"),
    )


class TransactionRevision(Base):
    __tablename__ = "cw_transaction_revisions"
    transaction_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        ForeignKeyConstraint(
            ["transaction_id", "owner_id"],
            ["cw_transactions.id", "cw_transactions.owner_id"],
            name="fk_cw_transaction_revisions_transaction_owner",
        ),
        CheckConstraint("revision >= 1", name="ck_cw_transaction_revisions_revision"),
        Index("cw_transaction_revisions_owner_transaction", "owner_id", "transaction_id"),
    )


class TransactionEvent(Base):
    __tablename__ = "cw_transaction_events"
    transaction_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    revision: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(30))
    event_type: Mapped[str] = mapped_column(String(60))
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        ForeignKeyConstraint(
            ["transaction_id", "owner_id"],
            ["cw_transactions.id", "cw_transactions.owner_id"],
            name="fk_cw_transaction_events_transaction_owner",
        ),
        CheckConstraint("sequence >= 1", name="ck_cw_transaction_events_sequence"),
        CheckConstraint("revision >= 1", name="ck_cw_transaction_events_revision"),
        CheckConstraint(
            "state IN ('draft','terms_ready','awaiting_review','awaiting_approval','approved','executing','confirmed','cancelled','expired','failed','outcome_unknown')",
            name="ck_cw_transaction_events_state",
        ),
        Index("cw_transaction_events_owner_transaction_sequence", "owner_id", "transaction_id", "sequence"),
    )


class TransactionTermsSnapshot(Base):
    """Immutable exact terms/quote evidence bound to one transaction revision."""

    __tablename__ = "cw_transaction_terms"
    transaction_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    terms: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    price: Mapped[dict[str, Any]] = mapped_column(JSON)
    currency: Mapped[str] = mapped_column(String(3))
    total_minor: Mapped[int] = mapped_column(BigInteger)
    terms_sha256: Mapped[str] = mapped_column(String(64))
    provider_quote_id: Mapped[str | None] = mapped_column(String(255))
    quoted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    quote_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        ForeignKeyConstraint(
            ["transaction_id", "owner_id"],
            ["cw_transactions.id", "cw_transactions.owner_id"],
            name="fk_cw_transaction_terms_transaction_owner",
        ),
        CheckConstraint("revision >= 1", name="ck_cw_transaction_terms_revision"),
        CheckConstraint(
            "length(currency) = 3 AND currency = upper(currency)",
            name="ck_cw_transaction_terms_currency",
        ),
        CheckConstraint("total_minor >= 0", name="ck_cw_transaction_terms_total_minor"),
        CheckConstraint(
            "length(terms_sha256) = 64",
            name="ck_cw_transaction_terms_sha256",
        ),
        CheckConstraint(
            "quote_expires_at > quoted_at",
            name="ck_cw_transaction_terms_quote_window",
        ),
        Index("cw_transaction_terms_owner_transaction_revision", "owner_id", "transaction_id", "revision"),
        Index("cw_transaction_terms_quote_expiry", "quote_expires_at"),
    )


class RestaurantReservationIntent(Base):
    """Immutable typed OpenTable intent and no-payment availability evidence."""

    __tablename__ = "cw_restaurant_reservation_intents"
    transaction_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    request: Mapped[dict[str, Any]] = mapped_column(JSON)
    request_sha256: Mapped[str] = mapped_column(String(64))
    availability: Mapped[dict[str, Any]] = mapped_column(JSON)
    availability_sha256: Mapped[str] = mapped_column(String(64))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        ForeignKeyConstraint(
            ["transaction_id", "owner_id"],
            ["cw_transactions.id", "cw_transactions.owner_id"],
            name="fk_cw_restaurant_reservation_intents_transaction_owner",
        ),
        CheckConstraint(
            "length(request_sha256) = 64",
            name="ck_cw_restaurant_reservation_intents_request_sha256",
        ),
        CheckConstraint(
            "length(availability_sha256) = 64",
            name="ck_cw_restaurant_reservation_intents_availability_sha256",
        ),
        Index(
            "cw_restaurant_reservation_intents_owner_transaction",
            "owner_id",
            "transaction_id",
        ),
    )


class ShoppingCartIntent(Base):
    """Immutable TX-10 review-only shopping cart evidence."""

    __tablename__ = "cw_shopping_cart_intents"
    transaction_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    cart: Mapped[dict[str, Any]] = mapped_column(JSON)
    cart_sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        ForeignKeyConstraint(
            ["transaction_id", "owner_id"],
            ["cw_transactions.id", "cw_transactions.owner_id"],
            name="fk_cw_shopping_cart_intents_transaction_owner",
        ),
        CheckConstraint(
            "length(cart_sha256) = 64",
            name="ck_cw_shopping_cart_intents_cart_sha256",
        ),
        Index(
            "cw_shopping_cart_intents_owner_transaction",
            "owner_id",
            "transaction_id",
        ),
    )


class ShoppingCartVerificationEvidence(Base):
    """Append-only TX-11 merchant cart observation bound to one TX-10 cart hash."""

    __tablename__ = "cw_shopping_cart_verifications"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    transaction_id: Mapped[str] = mapped_column(String(36), index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    sequence: Mapped[int] = mapped_column(Integer)
    source_cart_sha256: Mapped[str] = mapped_column(String(64))
    provider: Mapped[str] = mapped_column(String(80))
    merchant_cart_id: Mapped[str] = mapped_column(String(255))
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSON)
    snapshot_sha256: Mapped[str] = mapped_column(String(64))
    matched: Mapped[bool] = mapped_column(Boolean)
    mismatches: Mapped[list[str]] = mapped_column(JSON, default=list)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    quote_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        ForeignKeyConstraint(
            ["transaction_id", "owner_id"],
            ["cw_transactions.id", "cw_transactions.owner_id"],
            name="fk_cw_shopping_cart_verifications_transaction_owner",
        ),
        UniqueConstraint(
            "transaction_id",
            "sequence",
            name="uq_cw_shopping_cart_verifications_sequence",
        ),
        CheckConstraint(
            "sequence >= 1",
            name="ck_cw_shopping_cart_verifications_sequence",
        ),
        CheckConstraint(
            "length(source_cart_sha256) = 64",
            name="ck_cw_shopping_cart_verifications_source_cart_sha256",
        ),
        CheckConstraint(
            "length(snapshot_sha256) = 64",
            name="ck_cw_shopping_cart_verifications_snapshot_sha256",
        ),
        Index(
            "cw_shopping_cart_verifications_owner_transaction",
            "owner_id",
            "transaction_id",
            "sequence",
        ),
    )


class ShoppingCheckoutBinding(Base):
    """Immutable TX-12 reviewed checkout source binding; never execution authority."""

    __tablename__ = "cw_shopping_checkout_bindings"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    transaction_id: Mapped[str] = mapped_column(String(36), unique=True, index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    verification_id: Mapped[str] = mapped_column(
        ForeignKey("cw_shopping_cart_verifications.id")
    )
    transaction_revision: Mapped[int] = mapped_column(Integer)
    terms_revision: Mapped[int] = mapped_column(Integer)
    terms_sha256: Mapped[str] = mapped_column(String(64))
    cart_sha256: Mapped[str] = mapped_column(String(64))
    verification_snapshot_sha256: Mapped[str] = mapped_column(String(64))
    provider: Mapped[str] = mapped_column(String(80))
    merchant_cart_id: Mapped[str] = mapped_column(String(255))
    currency: Mapped[str] = mapped_column(String(3))
    total_minor: Mapped[int] = mapped_column(BigInteger)
    approval_scope_sha256: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        ForeignKeyConstraint(
            ["transaction_id", "owner_id"],
            ["cw_transactions.id", "cw_transactions.owner_id"],
            name="fk_cw_shopping_checkout_bindings_transaction_owner",
        ),
        CheckConstraint(
            "transaction_revision >= 1 AND terms_revision >= 1",
            name="ck_cw_shopping_checkout_bindings_revisions",
        ),
        CheckConstraint(
            "length(terms_sha256) = 64",
            name="ck_cw_shopping_checkout_bindings_terms_sha256",
        ),
        CheckConstraint(
            "length(cart_sha256) = 64",
            name="ck_cw_shopping_checkout_bindings_cart_sha256",
        ),
        CheckConstraint(
            "length(verification_snapshot_sha256) = 64",
            name="ck_cw_shopping_checkout_bindings_verification_snapshot_sha256",
        ),
        CheckConstraint(
            "length(approval_scope_sha256) = 64",
            name="ck_cw_shopping_checkout_bindings_scope_sha256",
        ),
        CheckConstraint("total_minor >= 0", name="ck_cw_shopping_checkout_bindings_total_minor"),
        Index(
            "cw_shopping_checkout_bindings_owner_transaction",
            "owner_id",
            "transaction_id",
        ),
    )


class TravelQuoteIntent(Base):
    """Immutable TX-08 review-only travel quote evidence."""

    __tablename__ = "cw_travel_quote_intents"
    transaction_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    quote: Mapped[dict[str, Any]] = mapped_column(JSON)
    quote_sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        ForeignKeyConstraint(
            ["transaction_id", "owner_id"],
            ["cw_transactions.id", "cw_transactions.owner_id"],
            name="fk_cw_travel_quote_intents_transaction_owner",
        ),
        CheckConstraint(
            "length(quote_sha256) = 64",
            name="ck_cw_travel_quote_intents_quote_sha256",
        ),
        Index(
            "cw_travel_quote_intents_owner_transaction",
            "owner_id",
            "transaction_id",
        ),
    )


class TravelQuoteVerificationEvidence(Base):
    """Append-only TX-09 provider observation bound to one TX-08 quote hash."""

    __tablename__ = "cw_travel_quote_verifications"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    transaction_id: Mapped[str] = mapped_column(String(36), index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    sequence: Mapped[int] = mapped_column(Integer)
    source_quote_sha256: Mapped[str] = mapped_column(String(64))
    provider: Mapped[str] = mapped_column(String(80))
    provider_quote_id: Mapped[str] = mapped_column(String(255))
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSON)
    snapshot_sha256: Mapped[str] = mapped_column(String(64))
    matched: Mapped[bool] = mapped_column(Boolean)
    mismatches: Mapped[list[str]] = mapped_column(JSON, default=list)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    quote_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        ForeignKeyConstraint(
            ["transaction_id", "owner_id"],
            ["cw_transactions.id", "cw_transactions.owner_id"],
            name="fk_cw_travel_quote_verifications_transaction_owner",
        ),
        UniqueConstraint(
            "transaction_id",
            "sequence",
            name="uq_cw_travel_quote_verifications_sequence",
        ),
        CheckConstraint(
            "sequence >= 1",
            name="ck_cw_travel_quote_verifications_sequence",
        ),
        CheckConstraint(
            "length(source_quote_sha256) = 64",
            name="ck_cw_travel_quote_verifications_source_quote_sha256",
        ),
        CheckConstraint(
            "length(snapshot_sha256) = 64",
            name="ck_cw_travel_quote_verifications_snapshot_sha256",
        ),
        Index(
            "cw_travel_quote_verifications_owner_transaction",
            "owner_id",
            "transaction_id",
            "sequence",
        ),
    )


class TravelBookingBinding(Base):
    """Immutable TX-17 reviewed travel-booking source binding; never execution authority."""

    __tablename__ = "cw_travel_booking_bindings"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    transaction_id: Mapped[str] = mapped_column(String(36), unique=True, index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    verification_id: Mapped[str] = mapped_column(
        ForeignKey("cw_travel_quote_verifications.id")
    )
    transaction_revision: Mapped[int] = mapped_column(Integer)
    terms_revision: Mapped[int] = mapped_column(Integer)
    terms_sha256: Mapped[str] = mapped_column(String(64))
    quote_sha256: Mapped[str] = mapped_column(String(64))
    verification_snapshot_sha256: Mapped[str] = mapped_column(String(64))
    travel_kind: Mapped[str] = mapped_column(String(20))
    provider: Mapped[str] = mapped_column(String(80))
    provider_quote_id: Mapped[str] = mapped_column(String(255))
    currency: Mapped[str] = mapped_column(String(3))
    total_minor: Mapped[int] = mapped_column(BigInteger)
    approval_scope_sha256: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        ForeignKeyConstraint(
            ["transaction_id", "owner_id"],
            ["cw_transactions.id", "cw_transactions.owner_id"],
            name="fk_cw_travel_booking_bindings_transaction_owner",
        ),
        CheckConstraint(
            "transaction_revision >= 1 AND terms_revision >= 1",
            name="ck_cw_travel_booking_bindings_revisions",
        ),
        CheckConstraint(
            "length(terms_sha256) = 64",
            name="ck_cw_travel_booking_bindings_terms_sha256",
        ),
        CheckConstraint(
            "length(quote_sha256) = 64",
            name="ck_cw_travel_booking_bindings_quote_sha256",
        ),
        CheckConstraint(
            "length(verification_snapshot_sha256) = 64",
            name="ck_cw_travel_booking_bindings_verification_snapshot_sha256",
        ),
        CheckConstraint(
            "length(approval_scope_sha256) = 64",
            name="ck_cw_travel_booking_bindings_scope_sha256",
        ),
        CheckConstraint(
            "travel_kind IN ('flight','lodging')",
            name="ck_cw_travel_booking_bindings_kind",
        ),
        CheckConstraint(
            "total_minor >= 0",
            name="ck_cw_travel_booking_bindings_total_minor",
        ),
        Index(
            "cw_travel_booking_bindings_owner_transaction",
            "owner_id",
            "transaction_id",
        ),
    )


class TransactionExecutionLink(Base):
    """Immutable one-attempt binding from reviewed business state to ExternalAction."""

    __tablename__ = "cw_transaction_execution_links"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    transaction_id: Mapped[str] = mapped_column(String(36), index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    transaction_revision: Mapped[int] = mapped_column(Integer)
    terms_revision: Mapped[int] = mapped_column(Integer)
    terms_sha256: Mapped[str] = mapped_column(String(64))
    external_action_id: Mapped[str] = mapped_column(
        ForeignKey("cw_external_actions.id"), unique=True, index=True
    )
    preview_hash: Mapped[str] = mapped_column(String(64))
    provider: Mapped[str] = mapped_column(String(40))
    action_kind: Mapped[str] = mapped_column(String(60))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        ForeignKeyConstraint(
            ["transaction_id", "owner_id"],
            ["cw_transactions.id", "cw_transactions.owner_id"],
            name="fk_cw_transaction_execution_links_transaction_owner",
        ),
        UniqueConstraint(
            "transaction_id",
            name="uq_cw_transaction_execution_links_transaction",
        ),
        CheckConstraint(
            "transaction_revision >= 1",
            name="ck_cw_transaction_execution_links_revision",
        ),
        CheckConstraint(
            "terms_revision >= 1",
            name="ck_cw_transaction_execution_links_terms_revision",
        ),
        CheckConstraint(
            "length(terms_sha256) = 64",
            name="ck_cw_transaction_execution_links_terms_sha256",
        ),
        CheckConstraint(
            "length(preview_hash) = 64",
            name="ck_cw_transaction_execution_links_preview_hash",
        ),
        Index(
            "cw_transaction_execution_links_owner_transaction",
            "owner_id",
            "transaction_id",
        ),
    )


class TransactionReconciliationEvidence(Base):
    """Append-only observation of the bound ExternalAction and its provider receipt."""

    __tablename__ = "cw_transaction_reconciliation_evidence"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    transaction_id: Mapped[str] = mapped_column(String(36), index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    external_action_id: Mapped[str] = mapped_column(
        ForeignKey("cw_external_actions.id"), index=True
    )
    sequence: Mapped[int] = mapped_column(Integer)
    transaction_revision: Mapped[int] = mapped_column(Integer)
    action_state: Mapped[str] = mapped_column(String(30))
    provider: Mapped[str] = mapped_column(String(40))
    action_kind: Mapped[str] = mapped_column(String(60))
    preview_hash: Mapped[str] = mapped_column(String(64))
    receipt: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    receipt_sha256: Mapped[str | None] = mapped_column(String(64))
    error_code: Mapped[str | None] = mapped_column(String(60))
    evidence_sha256: Mapped[str] = mapped_column(String(64))
    action_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        ForeignKeyConstraint(
            ["transaction_id", "owner_id"],
            ["cw_transactions.id", "cw_transactions.owner_id"],
            name="fk_cw_transaction_reconciliation_transaction_owner",
        ),
        UniqueConstraint(
            "transaction_id",
            "sequence",
            name="uq_cw_transaction_reconciliation_sequence",
        ),
        UniqueConstraint(
            "external_action_id",
            "evidence_sha256",
            name="uq_cw_transaction_reconciliation_action_evidence",
        ),
        CheckConstraint("sequence >= 1", name="ck_cw_transaction_reconciliation_sequence"),
        CheckConstraint(
            "transaction_revision >= 1",
            name="ck_cw_transaction_reconciliation_revision",
        ),
        CheckConstraint(
            "action_state IN ('awaiting_approval','queued','executing','succeeded','failed','cancelled','expired','outcome_unknown')",
            name="ck_cw_transaction_reconciliation_action_state",
        ),
        CheckConstraint(
            "length(preview_hash) = 64",
            name="ck_cw_transaction_reconciliation_preview_hash",
        ),
        CheckConstraint(
            "receipt_sha256 IS NULL OR length(receipt_sha256) = 64",
            name="ck_cw_transaction_reconciliation_receipt_sha256",
        ),
        CheckConstraint(
            "length(evidence_sha256) = 64",
            name="ck_cw_transaction_reconciliation_evidence_sha256",
        ),
        Index(
            "cw_transaction_reconciliation_owner_transaction_sequence",
            "owner_id",
            "transaction_id",
            "sequence",
        ),
        Index(
            "cw_transaction_reconciliation_action_observed",
            "external_action_id",
            "observed_at",
        ),
    )


class NegotiationCase(Base):
    __tablename__ = "cw_negotiation_cases"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("cw_workspaces.id"), index=True)
    connection_id: Mapped[str] = mapped_column(ForeignKey("cw_connections.id"), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))
    provider: Mapped[str] = mapped_column(String(20))
    counterparty_name: Mapped[str] = mapped_column(String(300))
    counterparty_address: Mapped[str] = mapped_column(String(254))
    subject: Mapped[str] = mapped_column(String(300))
    objective: Mapped[str] = mapped_column(Text)
    limits: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    state: Mapped[str] = mapped_column(String(30), default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint("owner_id", "idempotency_key", name="uq_cw_negotiation_cases_owner_idempotency"),
        Index("cw_negotiation_cases_owner_updated", "owner_id", "updated_at"),
        Index("cw_negotiation_cases_connection_state", "connection_id", "state"),
    )


class NegotiationCaseRevision(Base):
    __tablename__ = "cw_negotiation_case_revisions"
    case_id: Mapped[str] = mapped_column(ForeignKey("cw_negotiation_cases.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        Index("cw_negotiation_case_revisions_owner_case", "owner_id", "case_id"),
    )


class NegotiationOffer(Base):
    __tablename__ = "cw_negotiation_offers"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cw_negotiation_cases.id"), index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))
    sequence: Mapped[int] = mapped_column(Integer)
    direction: Mapped[str] = mapped_column(String(20))
    kind: Mapped[str] = mapped_column(String(30))
    summary: Mapped[str] = mapped_column(Text)
    terms: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    external_action_id: Mapped[str | None] = mapped_column(
        ForeignKey("cw_external_actions.id"), unique=True, index=True
    )
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint("owner_id", "idempotency_key", name="uq_cw_negotiation_offers_owner_idempotency"),
        UniqueConstraint("case_id", "sequence", name="uq_cw_negotiation_offers_case_sequence"),
        Index("cw_negotiation_offers_owner_case_sequence", "owner_id", "case_id", "sequence"),
    )


class NegotiationProposal(Base):
    __tablename__ = "cw_negotiation_proposals"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cw_negotiation_cases.id"), index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))
    case_revision: Mapped[int] = mapped_column(Integer)
    history_sequence: Mapped[int] = mapped_column(Integer, default=0)
    kind: Mapped[str] = mapped_column(String(30))
    output_language: Mapped[str] = mapped_column(String(35))
    summary: Mapped[str] = mapped_column(Text)
    terms: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    message: Mapped[str] = mapped_column(Text)
    rationale: Mapped[str] = mapped_column(Text)
    risk_notes: Mapped[list[str]] = mapped_column(JSON, default=list)
    proposal_hash: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(30), default="suggested")
    promoted_action_id: Mapped[str | None] = mapped_column(
        ForeignKey("cw_external_actions.id"), unique=True, index=True
    )
    promoted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    model: Mapped[str] = mapped_column(String(100))
    prompt_sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint(
            "owner_id",
            "idempotency_key",
            name="uq_cw_negotiation_proposals_owner_idempotency",
        ),
        Index(
            "cw_negotiation_proposals_owner_case_created",
            "owner_id",
            "case_id",
            "created_at",
        ),
        Index(
            "cw_negotiation_proposals_case_state",
            "case_id",
            "state",
        ),
    )


class Automation(Base):
    __tablename__ = "cw_automations"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("cw_workspaces.id"), index=True)
    goal_id: Mapped[str] = mapped_column(ForeignKey("cw_personal_goals.id"), index=True)
    goal_revision: Mapped[int] = mapped_column(Integer)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    state: Mapped[str] = mapped_column(String(30), default="active")
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    schedule: Mapped[dict[str, Any]] = mapped_column(JSON)
    run_profile: Mapped[str] = mapped_column(String(30), default="goal")
    connector_read_grant_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    tool_allowlist: Mapped[list[str]] = mapped_column(JSON, default=list)
    output_language: Mapped[str] = mapped_column(String(35), default="en")
    overlap_policy: Mapped[str] = mapped_column(String(30), default="skip")
    catchup_window_seconds: Mapped[int] = mapped_column(Integer, default=3600)
    quiet_hours: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    schedule_applied_revision: Mapped[int | None] = mapped_column(Integer)
    schedule_applied_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    schedule_error_code: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint("owner_id", "idempotency_key", name="uq_cw_automations_owner_idempotency"),
        Index("cw_automations_owner_created", "owner_id", "created_at"),
        Index("cw_automations_workspace_state", "workspace_id", "state"),
    )


class AutomationRevision(Base):
    __tablename__ = "cw_automation_revisions"
    automation_id: Mapped[str] = mapped_column(ForeignKey("cw_automations.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (Index("cw_automation_revisions_owner_automation", "owner_id", "automation_id"),)


class AutomationScheduleOutbox(Base):
    __tablename__ = "cw_automation_schedule_outbox"
    automation_id: Mapped[str] = mapped_column(ForeignKey("cw_automations.id"), primary_key=True)
    desired_revision: Mapped[int] = mapped_column(Integer)
    delivered: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)


class AutomationOccurrence(Base):
    __tablename__ = "cw_automation_occurrences"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    automation_id: Mapped[str] = mapped_column(ForeignKey("cw_automations.id"), index=True)
    automation_revision: Mapped[int] = mapped_column(Integer)
    occurrence_key: Mapped[str] = mapped_column(String(255))
    trigger_event_id: Mapped[str | None] = mapped_column(ForeignKey("cw_connector_events.id"), index=True)
    trigger_snapshot_id: Mapped[str | None] = mapped_column(ForeignKey("cw_connector_snapshots.id"), index=True)
    trigger_start_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    run_id: Mapped[str | None] = mapped_column(ForeignKey("cw_agent_runs.id"), index=True)
    state: Mapped[str] = mapped_column(String(40))
    reason: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint("automation_id", "occurrence_key", name="uq_cw_automation_occurrence_key"),
        Index("cw_automation_occurrences_owner_due", "owner_id", "due_at"),
    )


class Notification(Base):
    __tablename__ = "cw_notifications"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("cw_workspaces.id"))
    automation_id: Mapped[str | None] = mapped_column(ForeignKey("cw_automations.id"), index=True)
    occurrence_id: Mapped[str | None] = mapped_column(ForeignKey("cw_automation_occurrences.id"), unique=True)
    source_kind: Mapped[str | None] = mapped_column(String(30))
    source_id: Mapped[str | None] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(30))
    title: Mapped[str] = mapped_column(String(160))
    message: Mapped[str] = mapped_column(String(300))
    state: Mapped[str] = mapped_column(String(30), default="pending")
    visible_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        Index("cw_notifications_owner_state_visible", "owner_id", "state", "visible_at"),
        UniqueConstraint("owner_id", "source_kind", "source_id", name="uq_cw_notifications_owner_source"),
    )


class NotificationOutbox(Base):
    __tablename__ = "cw_notification_outbox"
    notification_id: Mapped[str] = mapped_column(ForeignKey("cw_notifications.id"), primary_key=True)
    delivered: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)


class BrowserPushSubscription(Base):
    __tablename__ = "cw_browser_push_subscriptions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    endpoint_hash: Mapped[str] = mapped_column(String(64))
    subscription_ciphertext: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint("owner_id", "endpoint_hash", name="uq_cw_browser_push_owner_endpoint"),
        Index("ix_cw_browser_push_owner_active", "owner_id", "active"),
        Index(
            "uq_cw_browser_push_active_endpoint",
            "endpoint_hash",
            unique=True,
            postgresql_where=text("active"),
            sqlite_where=text("active"),
        ),
    )


class BrowserPushDelivery(Base):
    __tablename__ = "cw_browser_push_deliveries"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    notification_id: Mapped[str] = mapped_column(ForeignKey("cw_notifications.id"), index=True)
    subscription_id: Mapped[str] = mapped_column(ForeignKey("cw_browser_push_subscriptions.id"), index=True)
    state: Mapped[str] = mapped_column(String(30), default="pending", index=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    provider_status: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(60))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint("notification_id", "subscription_id", name="uq_cw_browser_push_notice_subscription"),
        Index("ix_cw_browser_push_delivery_owner_state", "owner_id", "state"),
        Index(
            "ix_cw_browser_push_delivery_pending_created",
            "created_at",
            postgresql_where=text("state = 'pending'"),
            sqlite_where=text("state = 'pending'"),
        ),
    )


class BrowserSession(Base):
    __tablename__ = "cw_browser_sessions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("cw_workspaces.id"), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))
    purpose: Mapped[str] = mapped_column(String(30))
    start_url: Mapped[str] = mapped_column(Text)
    start_origin: Mapped[str] = mapped_column(String(512))
    allowed_origins: Mapped[list[str]] = mapped_column(JSON, default=list)
    state: Mapped[str] = mapped_column(String(30), default="prepared")
    takeover_required: Mapped[bool] = mapped_column(Boolean, default=False)
    takeover_reason: Mapped[str | None] = mapped_column(String(30))
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    worker_session_ref: Mapped[str | None] = mapped_column(String(128))
    storage_state_sealed: Mapped[str | None] = mapped_column(Text)
    storage_state_version: Mapped[int] = mapped_column(Integer, default=0)
    storage_state_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    takeover_frame_sealed: Mapped[str | None] = mapped_column(Text)
    takeover_frame_version: Mapped[int] = mapped_column(Integer, default=0)
    takeover_frame_content_type: Mapped[str | None] = mapped_column(String(32))
    takeover_frame_byte_size: Mapped[int | None] = mapped_column(Integer)
    takeover_frame_sha256: Mapped[str | None] = mapped_column(String(64))
    takeover_frame_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    takeover_worker_ref: Mapped[str | None] = mapped_column(String(64))
    takeover_worker_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_url: Mapped[str | None] = mapped_column(Text)
    last_title: Mapped[str | None] = mapped_column(String(300))
    error_code: Mapped[str | None] = mapped_column(String(60))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("owner_id", "idempotency_key", name="uq_cw_browser_sessions_owner_idempotency"),
        Index("cw_browser_sessions_owner_created", "owner_id", "created_at"),
        Index("cw_browser_sessions_state_expiry", "state", "expires_at"),
    )


class BrowserCommand(Base):
    __tablename__ = "cw_browser_commands"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("cw_browser_sessions.id"), index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    sequence: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(30))
    target_url: Mapped[str | None] = mapped_column(Text)
    target_origin: Mapped[str | None] = mapped_column(String(512))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    secret_sealed: Mapped[str | None] = mapped_column(Text)
    result: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    state: Mapped[str] = mapped_column(String(30), default="prepared")
    error_code: Mapped[str | None] = mapped_column(String(60))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    claimed_by: Mapped[str | None] = mapped_column(String(64))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("session_id", "sequence", name="uq_cw_browser_commands_session_sequence"),
        Index("cw_browser_commands_owner_session", "owner_id", "session_id"),
        Index("cw_browser_commands_state_lease", "state", "lease_until"),
    )


class SandboxSession(Base):
    __tablename__ = "cw_sandbox_sessions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("cw_workspaces.id"), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))
    purpose: Mapped[str] = mapped_column(String(30))
    runtime: Mapped[str] = mapped_column(String(20))
    state: Mapped[str] = mapped_column(String(30), default="prepared")
    execution_policy: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    cleanup_state: Mapped[str] = mapped_column(String(30), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("owner_id", "idempotency_key", name="uq_cw_sandbox_sessions_owner_idempotency"),
        Index("cw_sandbox_sessions_owner_created", "owner_id", "created_at"),
        Index("cw_sandbox_sessions_state_expiry", "state", "expires_at"),
    )


class SandboxExecution(Base):
    __tablename__ = "cw_sandbox_executions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("cw_sandbox_sessions.id"), index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    sequence: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(20))
    # SQL-owned origin link: never trust a proposal id copied from untrusted JSON.
    agent_code_proposal_id: Mapped[str | None] = mapped_column(
        ForeignKey("cw_agent_code_proposals.id"), nullable=True, unique=True,
    )
    # Durable, non-secret correlation metadata for Fly repository test/repair runs.
    fly_project_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    fly_workspace_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fly_manifest_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fly_patch_proposal_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    fly_request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_sha256: Mapped[str] = mapped_column(String(64))
    source_bytes: Mapped[int] = mapped_column(Integer)
    request_spec: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    state: Mapped[str] = mapped_column(String(30), default="prepared")
    error_code: Mapped[str | None] = mapped_column(String(60))
    result: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    claimed_by: Mapped[str | None] = mapped_column(String(64))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("session_id", "sequence", name="uq_cw_sandbox_executions_session_sequence"),
        Index("cw_sandbox_executions_owner_session", "owner_id", "session_id"),
        Index("cw_sandbox_executions_state_lease", "state", "lease_until"),
    )


class AgentCodeProposal(Base):
    """Inert, immutable source snapshot awaiting an explicit review decision.

    No sandbox execution, approval or release authority is represented here.
    """
    __tablename__ = "cw_agent_code_proposals"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("cw_agent_runs.id"), index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    review_sha256: Mapped[str] = mapped_column(String(64))
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(24), default="unreviewed")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("run_id", "idempotency_key", name="uq_cw_agent_code_proposal_run_key"),
        Index("cw_agent_code_proposals_owner_run", "owner_id", "run_id"),
    )


class AgentCodeReview(Base):
    """Human decision bound to one inert proposal; never a worker execution grant."""
    __tablename__ = "cw_agent_code_reviews"
    proposal_id: Mapped[str] = mapped_column(
        ForeignKey("cw_agent_code_proposals.id"), primary_key=True,
    )
    run_id: Mapped[str] = mapped_column(ForeignKey("cw_agent_runs.id"), index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    review_sha256: Mapped[str] = mapped_column(String(64))
    decision: Mapped[str] = mapped_column(String(16))
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentRun(Base):
    __tablename__ = "cw_agent_runs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"))
    workspace_id: Mapped[str] = mapped_column(ForeignKey("cw_workspaces.id"))
    goal_id: Mapped[str | None] = mapped_column(String(36), index=True)
    goal_revision: Mapped[int | None] = mapped_column(Integer)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))
    goal: Mapped[str] = mapped_column(Text)
    output_language: Mapped[str] = mapped_column(String(35))
    input_versions: Mapped[list[str]] = mapped_column(JSON, default=list)
    input_artifacts: Mapped[list[str]] = mapped_column(JSON, default=list)
    project_context: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    reviewed_brief: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    steering_revision: Mapped[int] = mapped_column(Integer, default=0)
    steering_instructions: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    action_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    memory_namespaces: Mapped[list[str]] = mapped_column(JSON, default=list)
    connector_read_grant_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    connector_snapshot_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    tool_allowlist: Mapped[list[str]] = mapped_column(JSON, default=list)
    state: Mapped[str] = mapped_column(String(30), default="queued")
    phase: Mapped[str] = mapped_column(String(30), default="planning")
    message: Mapped[str] = mapped_column(String(300), default="Queued for planning.")
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    event_sequence: Mapped[int] = mapped_column(Integer, default=0)
    error_code: Mapped[str | None] = mapped_column(String(60))
    planner_calls: Mapped[int] = mapped_column(Integer, default=0)
    planner_tokens: Mapped[int] = mapped_column(Integer, default=0)
    planner_mode: Mapped[str] = mapped_column(String(30), default="deterministic")
    runtime_version: Mapped[int] = mapped_column(Integer, default=0, index=True)
    planner_actual_tokens: Mapped[int] = mapped_column(Integer, default=0)
    # Provider-reported direction counts stay NULL until every planner attempt
    # in the run has a measured prompt/completion pair.
    planner_input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    planner_output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    planner_cost_microusd: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("owner_id", "idempotency_key"),
        Index("cw_agent_runs_owner_created", "owner_id", "created_at"),
        Index("cw_agent_runs_state_deadline", "state", "deadline_at"),
    )


class AgentDecision(Base):
    __tablename__ = "cw_agent_decisions"
    run_id: Mapped[str] = mapped_column(ForeignKey("cw_agent_runs.id"), primary_key=True)
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    planner_call: Mapped[int] = mapped_column(Integer)
    decision_type: Mapped[str] = mapped_column(String(30))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    model: Mapped[str] = mapped_column(String(120))
    prompt_sha256: Mapped[str] = mapped_column(String(64))
    tool_schema_sha256: Mapped[str] = mapped_column(String(64))
    observation_count: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int | None] = mapped_column(Integer)
    cost_microusd: Mapped[int | None] = mapped_column(Integer)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint("run_id", "planner_call", name="uq_cw_agent_decisions_planner_call"),
        Index("cw_agent_decisions_owner_run", "owner_id", "run_id"),
    )


class AgentOutbox(Base):
    __tablename__ = "cw_agent_outbox"
    run_id: Mapped[str] = mapped_column(ForeignKey("cw_agent_runs.id"), primary_key=True)
    delivered: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)


class AgentStep(Base):
    __tablename__ = "cw_agent_steps"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("cw_agent_runs.id"), index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    ordinal: Mapped[int] = mapped_column(Integer)
    tool_name: Mapped[str | None] = mapped_column(String(80))
    state: Mapped[str] = mapped_column(String(30), default="planned")
    input: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    output: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    depends_on_ordinals: Mapped[list[int]] = mapped_column(JSON, default=list)
    error_code: Mapped[str | None] = mapped_column(String(60))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (UniqueConstraint("run_id", "ordinal"),)


class AgentCheckpoint(Base):
    __tablename__ = "cw_agent_checkpoints"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("cw_agent_runs.id"), index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    step_id: Mapped[str | None] = mapped_column(String(36))
    invocation_id: Mapped[str | None] = mapped_column(String(36))
    checkpoint_key: Mapped[str] = mapped_column(String(160))
    kind: Mapped[str] = mapped_column(String(50))
    resource_type: Mapped[str | None] = mapped_column(String(40))
    resource_id: Mapped[str | None] = mapped_column(String(128))
    evidence: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint("run_id", "checkpoint_key", name="uq_cw_agent_checkpoints_run_key"),
        Index("cw_agent_checkpoints_owner_run", "owner_id", "run_id"),
    )


class AgentEvent(Base):
    __tablename__ = "cw_agent_events"
    run_id: Mapped[str] = mapped_column(ForeignKey("cw_agent_runs.id"), primary_key=True)
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    state: Mapped[str] = mapped_column(String(30))
    phase: Mapped[str] = mapped_column(String(30))
    message: Mapped[str] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ToolInvocation(Base):
    __tablename__ = "cw_tool_invocations"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("cw_agent_runs.id"), index=True)
    step_id: Mapped[str] = mapped_column(ForeignKey("cw_agent_steps.id"), unique=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    tool_name: Mapped[str] = mapped_column(String(80))
    tool_version: Mapped[str] = mapped_column(String(20))
    arguments: Mapped[dict[str, Any]] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(30), default="prepared")
    consequential: Mapped[bool] = mapped_column(Boolean, default=False)
    approval_required: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ToolReceipt(Base):
    __tablename__ = "cw_tool_receipts"
    invocation_id: Mapped[str] = mapped_column(ForeignKey("cw_tool_invocations.id"), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("cw_agent_runs.id"), index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    tool_name: Mapped[str] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(30))
    resource_type: Mapped[str | None] = mapped_column(String(40))
    resource_id: Mapped[str | None] = mapped_column(String(64))
    summary: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class FlyWorkspaceManifest(Base):
    """Metadata-only project manifest; file bytes remain in DocumentVersion storage."""
    __tablename__ = "cw_fly_workspace_manifests"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    project_id: Mapped[str] = mapped_column(String(36))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    repository: Mapped[str] = mapped_column(String(255))
    branch: Mapped[str] = mapped_column(String(255))
    commit_sha: Mapped[str] = mapped_column(String(40))
    files: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        ForeignKeyConstraint(["project_id", "owner_id"], ["cw_projects.id", "cw_projects.owner_id"]),
        UniqueConstraint("owner_id", "project_id", name="uq_cw_fly_workspace_owner_project"),
        Index("cw_fly_workspace_owner_project_revision", "owner_id", "project_id", "revision"),
    )


class FlyPatchProposal(Base):
    """Immutable, inert multi-file patch snapshot awaiting exact human review."""
    __tablename__ = "cw_fly_patch_proposals"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    project_id: Mapped[str] = mapped_column(String(36))
    idempotency_key: Mapped[str] = mapped_column(String(128))
    request_fingerprint: Mapped[str] = mapped_column(String(64))
    base_revision: Mapped[int] = mapped_column(Integer)
    base_manifest_sha256: Mapped[str] = mapped_column(String(64))
    base_commit_sha: Mapped[str] = mapped_column(String(40))
    instruction: Mapped[str] = mapped_column(Text)
    summary: Mapped[str] = mapped_column(String(500), default="")
    file_summaries: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    patch_object_key: Mapped[str] = mapped_column(String(512), default="")
    patch_sha256: Mapped[str] = mapped_column(String(64), default="")
    patch_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    review_sha256: Mapped[str] = mapped_column(String(64), default="")
    state: Mapped[str] = mapped_column(String(24), default="generating")
    repair_of_execution_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    repair_root_proposal_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    repair_attempt: Mapped[int] = mapped_column(Integer, default=0)
    reserved_tokens: Mapped[int] = mapped_column(Integer, default=0)
    applied_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    applied_manifest_sha256: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    __table_args__ = (
        ForeignKeyConstraint(["project_id", "owner_id"], ["cw_projects.id", "cw_projects.owner_id"]),
        UniqueConstraint("owner_id", "project_id", "idempotency_key", name="uq_cw_fly_patch_owner_project_key"),
        Index("cw_fly_patch_owner_project_state", "owner_id", "project_id", "state", "created_at"),
        Index("cw_fly_patch_repair_root", "owner_id", "project_id", "repair_root_proposal_id"),
    )


class FlyPatchReview(Base):
    """Human decision bound to one immutable Fly patch digest."""
    __tablename__ = "cw_fly_patch_reviews"
    proposal_id: Mapped[str] = mapped_column(ForeignKey("cw_fly_patch_proposals.id"), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id"), index=True)
    project_id: Mapped[str] = mapped_column(String(36))
    review_sha256: Mapped[str] = mapped_column(String(64))
    decision: Mapped[str] = mapped_column(String(16))
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    __table_args__ = (
        ForeignKeyConstraint(["project_id", "owner_id"], ["cw_projects.id", "cw_projects.owner_id"]),
        Index("cw_fly_patch_reviews_owner_project", "owner_id", "project_id", "decision"),
    )


class EvolutionExperiment(Base):
    """One owner-scoped, reviewed development failure and its bounded alternatives."""
    __tablename__ = "cw_evolution_experiments"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("cw_accounts.id", ondelete="CASCADE"))
    event_digest: Mapped[str] = mapped_column(String(64))
    contract: Mapped[dict[str, Any]] = mapped_column(JSON)
    candidates: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    state: Mapped[str] = mapped_column(String(30), default="baseline_captured")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint("owner_id", "event_digest", name="uq_cw_evolution_owner_event"),
        CheckConstraint("state IN ('baseline_captured','candidate_generated','cancelled')",
                        name="ck_cw_evolution_state"),
    )
