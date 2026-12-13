"""Opt-in experiment schema for disposable development databases.

The previous proposed 0074 migration is kept outside the application migration
graph. Only an operator with a dedicated development connection may supply
Alembic Operations for upgrade or downgrade. Never run on application startup.
"""
from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy import CheckConstraint, DateTime, ForeignKey, JSON, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .models import Account, utcnow

if TYPE_CHECKING:
    from alembic.operations import Operations


class _DevelopmentBase(DeclarativeBase):
    """Never register experiments in application metadata."""


STATES = (
    "baseline_captured", "candidate_generated", "cancelled", "coding", "testing",
    "repairing", "evaluation_pending", "evaluation_passed", "evaluation_rejected",
    "review_pending", "review_rejected", "pr_ready", "pr_opened", "ci_failed",
    "correction_pending", "awaiting_human_approval", "approved", "rejected", "failed", "completed",
)
STATE_CHECK = "state IN (" + ",".join(repr(state) for state in STATES) + ")"


class EvolutionExperiment(_DevelopmentBase):
    """One owner-scoped, reviewed development failure and its bounded alternatives."""
    __tablename__ = "cw_evolution_experiments"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey(Account.id, ondelete="CASCADE"))
    event_digest: Mapped[str] = mapped_column(String(64))
    contract: Mapped[dict[str, Any]] = mapped_column(JSON)
    candidates: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    selected_id: Mapped[str | None] = mapped_column(String(36))
    integrity: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(30), default="baseline_captured")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint("owner_id", "event_digest", name="uq_cw_evolution_owner_event"),
        CheckConstraint(STATE_CHECK,
                        name="ck_cw_evolution_state"),
    )


def upgrade(op: Operations) -> None:
    op.create_table(
        "cw_evolution_experiments",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("owner_id", sa.String(64), sa.ForeignKey("cw_accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("event_digest", sa.String(64), nullable=False),
        sa.Column("contract", sa.JSON(), nullable=False),
        sa.Column("candidates", sa.JSON(), nullable=False),
        sa.Column("selected_id", sa.String(36), nullable=True),
        sa.Column("integrity", sa.String(64), nullable=False),
        sa.Column("state", sa.String(30), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("owner_id", "event_digest", name="uq_cw_evolution_owner_event"),
        sa.CheckConstraint(STATE_CHECK,
                           name="ck_cw_evolution_state"),
    )


def downgrade(op: Operations) -> None:
    op.drop_table("cw_evolution_experiments")
