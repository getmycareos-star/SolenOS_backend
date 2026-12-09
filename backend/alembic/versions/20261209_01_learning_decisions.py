"""Persist explainable product-improvement decision assessments.

The table contains only k-anonymous aggregate references and structured
product-quality metadata. It has no foreign key to any care-record table.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261209_01_learning_decisions"
down_revision = "20261208_04_learning_reviewers"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Improvement decisions require PostgreSQL.")
    op.create_table(
        "learning_decisions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("aggregate_id", sa.String(36), sa.ForeignKey("learning_aggregates.id", ondelete="CASCADE"), nullable=False),
        sa.Column("fingerprint", sa.String(160), nullable=False),
        sa.Column("algorithm_version", sa.String(48), nullable=False),
        sa.Column("priority_score", sa.Integer(), nullable=False),
        sa.Column("priority_band", sa.String(16), nullable=False),
        sa.Column("weakness_type", sa.String(48), nullable=False),
        sa.Column("evidence_quality", sa.String(24), nullable=False),
        sa.Column("impact_assessment", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("strategy_options", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("population_digest", sa.String(64), nullable=True),
        sa.Column("dimensions", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("evidence_snapshot", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("evidence_gaps", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("recommendation", sa.Text(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="candidate"),
        sa.Column("decision_note", sa.Text(), nullable=True),
        sa.Column("reviewer_id", sa.String(120), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("improvement_id", sa.String(36), sa.ForeignKey("learning_improvements.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("fingerprint", name="uq_learning_decisions_fingerprint"),
        sa.CheckConstraint("priority_score BETWEEN 0 AND 100", name="ck_learning_decision_score"),
        sa.CheckConstraint("priority_band IN ('low','medium','high','critical')", name="ck_learning_decision_priority_band"),
        sa.CheckConstraint("status IN ('candidate','accepted','deferred','rejected','proposal_created','stale')", name="ck_learning_decision_status"),
    )
    op.create_index("ix_learning_decisions_priority", "learning_decisions", ["status", "priority_score"])
    op.create_index("ix_learning_decisions_aggregate", "learning_decisions", ["aggregate_id"])
    op.create_index("ix_learning_decisions_improvement", "learning_decisions", ["improvement_id"])
    op.create_index("ix_learning_decisions_weakness", "learning_decisions", ["weakness_type"])


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Improvement decisions require PostgreSQL.")
    op.drop_index("ix_learning_decisions_weakness", table_name="learning_decisions")
    op.drop_index("ix_learning_decisions_improvement", table_name="learning_decisions")
    op.drop_index("ix_learning_decisions_aggregate", table_name="learning_decisions")
    op.drop_index("ix_learning_decisions_priority", table_name="learning_decisions")
    op.drop_table("learning_decisions")
