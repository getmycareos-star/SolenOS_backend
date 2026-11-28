"""Persist idempotent care-continuity execution receipts.

Revision ID: 20261128_06_care_continuity_execution_receipts
Revises: 20261128_05_responsibility_transfer_completion
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "20261128_06_care_continuity_execution_receipts"
down_revision = "20261128_05_responsibility_transfer_completion"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    table_name = "care_continuity_execution_receipts"
    inspector = inspect(bind)

    if not inspector.has_table(table_name):
        op.create_table(
            table_name,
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
    else:
        existing_columns = {column["name"] for column in inspector.get_columns(table_name)}
        if "request_fingerprint" not in existing_columns:
            op.add_column(table_name, sa.Column("request_fingerprint", sa.String(length=64), nullable=True))
            op.execute(sa.text(
                "UPDATE care_continuity_execution_receipts "
                "SET request_fingerprint = idempotency_key "
                "WHERE request_fingerprint IS NULL"
            ))
            op.alter_column(
                table_name,
                "request_fingerprint",
                existing_type=sa.String(length=64),
                nullable=False,
            )

    inspector = inspect(bind)
    unique_names = {item.get("name") for item in inspector.get_unique_constraints(table_name)}
    if "uq_care_continuity_execution_idempotency" not in unique_names:
        op.create_unique_constraint(
            "uq_care_continuity_execution_idempotency",
            table_name,
            ["person_id", "workflow", "idempotency_key"],
        )

    index_names = {item.get("name") for item in inspect(bind).get_indexes(table_name)}
    if "ix_care_continuity_execution_person_created" not in index_names:
        op.create_index(
            "ix_care_continuity_execution_person_created",
            table_name,
            ["person_id", "created_at"],
        )
    if "ix_care_continuity_execution_status_created" not in index_names:
        op.create_index(
            "ix_care_continuity_execution_status_created",
            table_name,
            ["status", "created_at"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    if inspect(bind).has_table("care_continuity_execution_receipts"):
        op.drop_table("care_continuity_execution_receipts")
