"""Create a bounded, owner-scoped Evolution experiment ledger."""
from alembic import op
import sqlalchemy as sa

revision = "0074_evolution_experiments"
down_revision = "0073_worker_runtime_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "cw_evolution_experiments",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("owner_id", sa.String(64), sa.ForeignKey("cw_accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("event_digest", sa.String(64), nullable=False),
        sa.Column("contract", sa.JSON(), nullable=False),
        sa.Column("candidates", sa.JSON(), nullable=False),
        sa.Column("state", sa.String(30), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("owner_id", "event_digest", name="uq_cw_evolution_owner_event"),
        sa.CheckConstraint("state IN ('baseline_captured','candidate_generated','cancelled')",
                           name="ck_cw_evolution_state"),
    )


def downgrade() -> None:
    op.drop_table("cw_evolution_experiments")
