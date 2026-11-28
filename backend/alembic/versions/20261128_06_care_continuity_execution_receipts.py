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
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Care-continuity execution receipts require PostgreSQL.")

    # Earlier durable-schema migrations call Base.metadata.create_all() with the
    # current model registry. That can create this table before this revision is
    # reached. Validate and complete that schema instead of creating it twice.
    inspector = sa.inspect(bind)
    if not inspector.has_table("care_continuity_execution_receipts"):
        op.create_table(
            "care_continuity_execution_receipts",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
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

    inspector = sa.inspect(bind)
    person_id_column = next(
        column for column in inspector.get_columns("care_continuity_execution_receipts")
        if column["name"] == "person_id"
    )
    person_id_type = person_id_column["type"]
    if isinstance(person_id_type, sa.String) and person_id_type.length is not None:
        op.alter_column(
            "care_continuity_execution_receipts",
            "person_id",
            existing_type=person_id_type,
            type_=sa.String(),
            existing_nullable=False,
        )

    inspector = sa.inspect(bind)
    columns = {column["name"] for column in inspector.get_columns("care_continuity_execution_receipts")}
    required_columns = {
        "id", "person_id", "workflow", "idempotency_key", "request_fingerprint",
        "source_refs", "stage_statuses", "status", "reconciliation_requested",
        "reconciliation_staged_at", "transaction_owner", "receipt_version", "created_at",
    }
    missing_columns = required_columns - columns
    if missing_columns:
        raise RuntimeError(
            "care_continuity_execution_receipts is missing required columns: "
            + ", ".join(sorted(missing_columns))
        )

    indexes = {item["name"] for item in inspector.get_indexes("care_continuity_execution_receipts")}
    if "ix_care_continuity_execution_person_created" not in indexes:
        op.create_index(
            "ix_care_continuity_execution_person_created",
            "care_continuity_execution_receipts",
            ["person_id", "created_at"],
        )
    if "ix_care_continuity_execution_status_created" not in indexes:
        op.create_index(
            "ix_care_continuity_execution_status_created",
            "care_continuity_execution_receipts",
            ["status", "created_at"],
        )

    unique_constraints = {
        item["name"] for item in inspector.get_unique_constraints("care_continuity_execution_receipts")
    }
    if "uq_care_continuity_execution_idempotency" not in unique_constraints:
        op.create_unique_constraint(
            "uq_care_continuity_execution_idempotency",
            "care_continuity_execution_receipts",
            ["person_id", "workflow", "idempotency_key"],
        )


def downgrade() -> None:
    # The table may have been created by the earlier durable-schema create_all
    # revision. Retain it on downgrade rather than risk deleting live receipts.
    return
