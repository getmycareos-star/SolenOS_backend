"""Persist completion time for atomic care-continuity executions.

Revision ID: 20261204_01_exec_completion
Revises: 20261203_05_lineage_merge
"""
from alembic import op
import sqlalchemy as sa

revision = "20261204_01_exec_completion"
down_revision = "20261203_05_lineage_merge"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Care-continuity completion timestamps require PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("care_continuity_execution_receipts"):
        raise RuntimeError("Required care-continuity execution receipt table is missing.")
    columns = {
        column["name"]
        for column in inspector.get_columns("care_continuity_execution_receipts")
    }
    if "completed_in_caller_transaction_at" not in columns:
        op.add_column(
            "care_continuity_execution_receipts",
            sa.Column("completed_in_caller_transaction_at", sa.DateTime(timezone=True), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Care-continuity completion timestamps require PostgreSQL.")
    inspector = sa.inspect(bind)
    if inspector.has_table("care_continuity_execution_receipts"):
        columns = {
            column["name"]
            for column in inspector.get_columns("care_continuity_execution_receipts")
        }
        if "completed_in_caller_transaction_at" in columns:
            op.drop_column(
                "care_continuity_execution_receipts",
                "completed_in_caller_transaction_at",
            )
