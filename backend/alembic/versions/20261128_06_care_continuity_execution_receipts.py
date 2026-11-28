"""Persist idempotent care-continuity execution receipts.

Revision ID: 20261128_06_care_continuity_execution_receipts
Revises: 20261128_05_responsibility_transfer_completion
"""
import sqlalchemy as sa
from alembic import op

revision = "20261128_06_care_continuity_execution_receipts"
down_revision = "20261128_05_responsibility_transfer_completion"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "care_continuity_execution_receipts",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("person_id", sa.String(length=36), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
        sa.Column("workflow", sa.String(length=120), nullable=False),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False),
        sa.Column("request_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("source_refs", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("stage_statuses", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("status", sa.String(length=40), nullable=False),
        sa.Column("reconciliation_requested", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("reconciliation_staged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("transaction_owner", sa.String(length=16), nullable=False, server_default="caller"),
        sa.Column("receipt_version", sa.String(length=40), nullable=False, server_default="care-continuity-execution.v1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("person_id", "workflow", "idempotency_key", name="uq_care_continuity_execution_idempotency"),
    )
    op.create_index(
        "ix_care_continuity_execution_person_created",
        "care_continuity_execution_receipts",
        ["person_id", "created_at"],
    )
    op.create_index(
        "ix_care_continuity_execution_status_created",
        "care_continuity_execution_receipts",
        ["status", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_care_continuity_execution_status_created", table_name="care_continuity_execution_receipts")
    op.drop_index("ix_care_continuity_execution_person_created", table_name="care_continuity_execution_receipts")
    op.drop_table("care_continuity_execution_receipts")
