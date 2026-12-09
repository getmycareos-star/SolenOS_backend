"""Add a separately governed software-change execution and release gate.

A verified product experiment is not permission to alter production software.
This table binds an implementation plan to a verified improvement and records
independent release authorization without deploying anything.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261209_01_learning_execution"
down_revision = "20261208_04_learning_reviewers"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "learning_change_executions",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("improvement_id", sa.String(length=36), nullable=False),
        sa.Column("change_class", sa.String(length=32), nullable=False),
        sa.Column("root_cause_summary", sa.Text(), nullable=False),
        sa.Column("affected_components", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("implementation_spec", sa.Text(), nullable=False),
        sa.Column("affected_quality_contracts", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("required_test_nodes", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("rollback_plan", sa.Text(), nullable=False),
        sa.Column("implementation_commit_sha", sa.String(length=40), nullable=True),
        sa.Column("implementation_recorded_by", sa.String(length=120), nullable=True),
        sa.Column("implementation_recorded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("release_status", sa.String(length=24), nullable=False, server_default="not_authorized"),
        sa.Column("release_approved_by", sa.String(length=120), nullable=True),
        sa.Column("release_approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rollback_status", sa.String(length=24), nullable=False, server_default="not_started"),
        sa.Column("rollback_note", sa.Text(), nullable=True),
        sa.Column("rollback_recorded_by", sa.String(length=120), nullable=True),
        sa.Column("rollback_recorded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["improvement_id"], ["learning_improvements.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("improvement_id", name="uq_learning_change_execution_improvement"),
        sa.CheckConstraint(
            "change_class IN ('retrieval','workflow','software','governance','observability')",
            name="ck_learning_change_execution_class",
        ),
        sa.CheckConstraint(
            "release_status IN ('not_authorized','authorized','rollback_required','rolled_back')",
            name="ck_learning_change_execution_release_status",
        ),
        sa.CheckConstraint(
            "rollback_status IN ('not_started','required','in_progress','verified')",
            name="ck_learning_change_execution_rollback_status",
        ),
    )
    op.create_index(
        "ix_learning_change_execution_release_status",
        "learning_change_executions",
        ["release_status", "created_at"],
    )


def downgrade():
    op.drop_index("ix_learning_change_execution_release_status", table_name="learning_change_executions")
    op.drop_table("learning_change_executions")
