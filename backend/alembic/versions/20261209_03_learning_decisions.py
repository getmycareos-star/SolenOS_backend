"""Add evidence-ranked improvement decisions linked to product-learning aggregates."""
from alembic import op
import sqlalchemy as sa

revision = "20261209_03_learning_decisions"
down_revision = "20261209_02_learning_rollback"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "learning_decisions",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("aggregate_id", sa.String(length=36), nullable=False),
        sa.Column("workflow", sa.String(length=48), nullable=False),
        sa.Column("event_name", sa.String(length=64), nullable=False),
        sa.Column("weakness_type", sa.String(length=48), nullable=False),
        sa.Column("evidence_quality", sa.String(length=24), nullable=False),
        sa.Column("evidence_gaps", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("priority_score", sa.Float(), nullable=False),
        sa.Column("priority_band", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="needs_review"),
        sa.Column("decision_note", sa.Text(), nullable=True),
        sa.Column("reviewer_id", sa.String(length=120), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("improvement_id", sa.String(length=36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["aggregate_id"], ["learning_aggregates.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("aggregate_id", name="uq_learning_decision_aggregate"),
        sa.CheckConstraint(
            "status IN ('needs_review','accepted','deferred','rejected','proposal_created')",
            name="ck_learning_decision_status",
        ),
        sa.CheckConstraint(
            "priority_band IN ('low','medium','high','critical')",
            name="ck_learning_decision_priority_band",
        ),
    )
    op.create_index("ix_learning_decisions_priority", "learning_decisions", ["status", "priority_score"])
    op.create_foreign_key(
        "fk_learning_improvement_source_decision",
        "learning_improvements", "learning_decisions",
        ["source_decision_id"], ["id"], ondelete="SET NULL",
    ) if False else None
    op.add_column("learning_improvements", sa.Column("source_decision_id", sa.String(length=36), nullable=True))
    op.create_foreign_key(
        "fk_learning_improvement_source_decision",
        "learning_improvements", "learning_decisions",
        ["source_decision_id"], ["id"], ondelete="SET NULL",
    )
    op.create_unique_constraint(
        "uq_learning_improvement_source_decision",
        "learning_improvements",
        ["source_decision_id"],
    )


def downgrade():
    op.drop_constraint("uq_learning_improvement_source_decision", "learning_improvements", type_="unique")
    op.drop_constraint("fk_learning_improvement_source_decision", "learning_improvements", type_="foreignkey")
    op.drop_column("learning_improvements", "source_decision_id")
    op.drop_index("ix_learning_decisions_priority", table_name="learning_decisions")
    op.drop_table("learning_decisions")
