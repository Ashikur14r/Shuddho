"""Trusted owner/project/document scope validation for project-bound goals and runs."""
from __future__ import annotations

from sqlalchemy import select

from .errors import CoworkerError
from .models import (
    Account, AgentRun, AutomationRevision, ConnectorSubscription, Document, DocumentVersion,
    PersonalGoal, PersonalGoalRevision, Project, ProjectResource, utcnow,
)
from .repository import aware, not_found


def validate_project_document_scope(
    db,
    owner: str,
    project_id: str | None,
    resources: list[dict] | None,
    *,
    require_documents: bool = False,
) -> list[str]:
    """Validate that selected document IDs still belong to this owner's live project.

    A project link is organizational metadata, not read permission by itself:
    callers must also supply the document IDs in the goal's explicit authorized
    resources. This helper validates that binding and the latest uploaded version.
    """
    if not project_id:
        if require_documents:
            raise CoworkerError(
                "briefing_project_required",
                "A recurring project briefing requires an owner-approved project.",
                409,
            )
        return []

    project = db.scalar(select(Project).where(
        Project.id == str(project_id),
        Project.owner_id == owner,
        Project.deleted.is_(False),
    ).with_for_update())
    if project is None:
        raise not_found()

    entries = resources if isinstance(resources, list) else []
    document_ids = [
        str(item.get("reference"))
        for item in entries
        if isinstance(item, dict)
        and item.get("kind") == "document"
        and isinstance(item.get("reference"), str)
        and item.get("reference")
    ]
    if require_documents and (
        len(entries) != len(document_ids) or not 1 <= len(document_ids) <= 5
    ):
        raise CoworkerError(
            "briefing_source_scope",
            "A project briefing requires one to five explicitly approved project documents only.",
            409,
        )
    if len(document_ids) != len(set(document_ids)):
        raise CoworkerError(
            "project_document_scope",
            "The selected project document scope contains duplicate IDs.",
            409,
        )
    if not document_ids:
        return []

    documents = db.scalars(select(Document).where(
        Document.id.in_(document_ids),
        Document.owner_id == owner,
        Document.deleted.is_(False),
    ).with_for_update()).all()
    if len(documents) != len(document_ids):
        raise not_found()

    linked_ids = set(db.scalars(select(ProjectResource.resource_id).where(
        ProjectResource.project_id == str(project_id),
        ProjectResource.owner_id == owner,
        ProjectResource.resource_type == "document",
        ProjectResource.resource_id.in_(document_ids),
    ).with_for_update()).all())
    if linked_ids != set(document_ids):
        raise CoworkerError(
            "project_document_unlinked",
            "A selected source document is no longer linked to the approved project.",
            409,
        )

    now = utcnow()
    for document in documents:
        latest = db.scalar(select(DocumentVersion).where(
            DocumentVersion.document_id == document.id,
            DocumentVersion.owner_id == owner,
        ).order_by(DocumentVersion.version.desc()).limit(1).with_for_update())
        if (
            latest is None
            or latest.state != "uploaded"
            or (latest.expires_at is not None and aware(latest.expires_at) <= now)
        ):
            raise CoworkerError(
                "project_document_unavailable",
                "Each selected project document must have a current uploaded version.",
                409,
            )

    return document_ids

def briefing_subscription_is_current(db, owner: str, grant_id: str, connection_id: str, *, lock: bool = False) -> bool:
    """A pending, expired or revoked subscription is not current read authority."""
    query = select(ConnectorSubscription.id).where(
        ConnectorSubscription.owner_id == owner,
        ConnectorSubscription.grant_id == grant_id,
        ConnectorSubscription.connection_id == connection_id,
        ConnectorSubscription.state.in_({"active", "renewing"}),
        ConnectorSubscription.expires_at > utcnow(),
    ).order_by(ConnectorSubscription.generation.desc()).limit(1)
    return db.scalar(query.with_for_update(nowait=True) if lock else query) is not None


def require_admitted_briefing_sources(db, run: AgentRun, settings, *, lock_owner: bool = False) -> None:
    """Recheck a scheduled briefing's original and still-authorized source scope.

    Keep admitted version and language pins unchanged when a later goal revision
    only changes instructions. Removing access is different: a historical
    approval is not permission to read or publish a newly revoked source.
    Other automation profiles and direct work retain their existing contracts.
    """
    if (not run.goal_id or not run.idempotency_key.startswith("automation:")
            or list(run.tool_allowlist or []) != ["daily_plan.create"]):
        return

    def revoked():
        return CoworkerError(
            "briefing_source_revoked",
            "A reviewed briefing source is no longer authorized. Review the goal before continuing.",
            409,
        )

    try:
        _, automation_id, revision_text, _ = run.idempotency_key.split(":", 3)
        revision = int(revision_text)
    except (ValueError, TypeError):
        raise revoked() from None
    admission = db.scalar(select(AutomationRevision).where(
        AutomationRevision.automation_id == automation_id,
        AutomationRevision.revision == revision,
        AutomationRevision.owner_id == run.owner_id,
    ))
    if admission is None or not isinstance(admission.snapshot, dict):
        raise revoked()
    if admission.snapshot.get("run_profile") != "briefing":
        return
    if (admission.snapshot.get("goal_id") != run.goal_id
            or admission.snapshot.get("goal_revision") != run.goal_revision
            or admission.snapshot.get("output_language") != run.output_language):
        raise revoked()
    if lock_owner and db.scalar(select(Account.id).where(
        Account.id == run.owner_id,
    ).with_for_update()) is None:
        raise revoked()

    # A missing optional grant authorizes no connected reads. Match the exact
    # admitted scope and use the deterministic gateway, not a cached excerpt
    # or a later schedule revision, to authorize every new effect.
    grant_ids = list(run.connector_read_grant_ids or [])
    if grant_ids != admission.snapshot.get("connector_read_grant_ids", []):
        raise revoked()
    if grant_ids:
        from .permission_gateway import PermissionGateway

        # The gateway's in-session method needs settings and the caller's
        # transaction only; keep its connection -> grant -> subscription locks
        # until this read or new effect has settled.
        gateway = PermissionGateway(None, settings)
        for grant_id in sorted(grant_ids):
            try:
                # Caller may already hold the Account row. Connector workers
                # can hold a grant/subscription while auditing that account.
                # Never wait in this reverse lock order; a PostgreSQL lock
                # conflict rolls back the effect for the existing worker retry.
                grant = gateway.validate_read_grant_in_session(db, run.owner_id, grant_id, nowait=True)
            except CoworkerError:
                raise revoked() from None
            if not briefing_subscription_is_current(
                db, run.owner_id, grant_id, grant["connection_id"], lock=True,
            ):
                raise revoked()

    original = db.scalar(select(PersonalGoalRevision).where(
        PersonalGoalRevision.goal_id == run.goal_id,
        PersonalGoalRevision.revision == run.goal_revision,
        PersonalGoalRevision.owner_id == run.owner_id,
    ))
    current = db.scalar(select(PersonalGoal).where(
        PersonalGoal.id == run.goal_id,
        PersonalGoal.owner_id == run.owner_id,
        PersonalGoal.workspace_id == run.workspace_id,
    ).execution_options(populate_existing=True))
    if (original is None or not isinstance(original.snapshot, dict)
            or current is None or current.state not in {"active", "paused"}):
        raise revoked()
    project_id = original.snapshot.get("project_id")
    if not project_id or current.project_id != project_id:
        raise revoked()
    if db.scalar(select(Project.id).where(
        Project.id == project_id, Project.owner_id == run.owner_id,
        Project.deleted.is_(False),
    )) is None:
        raise revoked()

    def document_ids(resources):
        return {item["reference"] for item in resources
                if isinstance(item, dict) and item.get("kind") == "document"
                and isinstance(item.get("reference"), str)}

    approved = document_ids(original.snapshot.get("authorized_resources") or [])
    still_approved = document_ids(current.authorized_resources or [])
    versions = list(run.input_versions or [])
    if not versions or len(versions) != len(set(versions)):
        raise revoked()
    pinned = db.execute(select(DocumentVersion, Document).join(
        Document, Document.id == DocumentVersion.document_id,
    ).where(
        DocumentVersion.id.in_(versions), DocumentVersion.owner_id == run.owner_id,
        DocumentVersion.state == "uploaded", Document.owner_id == run.owner_id,
        Document.workspace_id == run.workspace_id, Document.deleted.is_(False),
    )).all()
    now = utcnow()
    if len(pinned) != len(versions) or any(
        version.expires_at is not None and aware(version.expires_at) <= now
        for version, _ in pinned
    ):
        raise revoked()
    pinned_documents = {document.id for _, document in pinned}
    if pinned_documents != approved or not pinned_documents.issubset(still_approved):
        raise revoked()
    linked = set(db.scalars(select(ProjectResource.resource_id).where(
        ProjectResource.project_id == project_id,
        ProjectResource.owner_id == run.owner_id,
        ProjectResource.resource_type == "document",
        ProjectResource.resource_id.in_(pinned_documents),
    )).all())
    if linked != pinned_documents:
        raise revoked()
