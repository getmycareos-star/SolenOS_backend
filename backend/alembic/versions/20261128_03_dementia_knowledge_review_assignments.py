"""Add explicit reviewer assignments for governed dementia knowledge.

Revision ID: 20261128_03_dementia_knowledge_review_assignments
Revises: 20261128_02_individual_dementia_baseline_marker
"""
import sqlalchemy as sa

from alembic import op

revision = "20261128_03_dementia_knowledge_review_assignments"
down_revision = "20261128_02_individual_dementia_baseline_marker"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Dementia knowledge reviewer assignments require PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("dementia_knowledge_review_assignments"):
        op.create_table(
            "dementia_knowledge_review_assignments",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("target_type", sa.String(32), nullable=False),
            sa.Column("target_id", sa.String(36), nullable=False),
            sa.Column("reviewer_id", sa.String(180), nullable=False),
            sa.Column("reviewer_qualification", sa.String(180), nullable=False),
            sa.Column("assigned_by", sa.String(180), nullable=False),
            sa.Column("assignment_rationale", sa.Text(), nullable=False),
            sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("due_on", sa.Date(), nullable=False),
            sa.Column("status", sa.String(24), nullable=False, server_default="assigned"),
            sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("closed_reason", sa.Text(), nullable=True),
            sa.CheckConstraint("target_type IN ('source_revision', 'knowledge_item')", name="ck_dementia_knowledge_review_assignment_target"),
            sa.CheckConstraint("status IN ('assigned', 'completed', 'revoked')", name="ck_dementia_knowledge_review_assignment_status"),
        )
    indexes = {item["name"] for item in sa.inspect(bind).get_indexes("dementia_knowledge_review_assignments")}
    if "ix_dementia_knowledge_review_assignments_target_history" not in indexes:
        op.create_index(
            "ix_dementia_knowledge_review_assignments_target_history",
            "dementia_knowledge_review_assignments",
            ["target_type", "target_id", "assigned_at"],
        )
    if "uq_dementia_knowledge_review_assignments_active_target" not in indexes:
        op.create_index(
            "uq_dementia_knowledge_review_assignments_active_target",
            "dementia_knowledge_review_assignments",
            ["target_type", "target_id"],
            unique=True,
            postgresql_where=sa.text("status = 'assigned'"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if sa.inspect(bind).has_table("dementia_knowledge_review_assignments"):
        op.drop_table("dementia_knowledge_review_assignments")
