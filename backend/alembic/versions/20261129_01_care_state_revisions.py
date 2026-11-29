"""Persist append-only care-state revision history.

Revision ID: 20261129_01_care_state_revisions
Revises: 20261128_06_care_continuity_execution_receipts

The ORM already records care-state revisions. This migration makes that
contract durable for PostgreSQL installations upgraded from the prior head.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261129_01_care_state_revisions"
down_revision = "20261128_06_care_continuity_execution_receipts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Care-state revision history requires PostgreSQL.")

    inspector = sa.inspect(bind)
    if not inspector.has_table("care_state_revisions"):
        op.create_table(
            "care_state_revisions",
            sa.Column("id", sa.String(), primary_key=True, nullable=False),
            sa.Column(
                "person_id",
                sa.String(),
                sa.ForeignKey("persons.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("target_type", sa.String(), nullable=False),
            sa.Column("target_id", sa.String(), nullable=False),
            sa.Column("revision_number", sa.Integer(), nullable=False),
            sa.Column("change_kind", sa.String(), nullable=False),
            sa.Column("before_state", sa.Text(), nullable=True),
            sa.Column("after_state", sa.Text(), nullable=True),
            sa.Column("evidence_ids", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("changed_by_caregiver_id", sa.String(), nullable=True),
            sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint(
                "target_type",
                "target_id",
                "revision_number",
                name="uq_care_state_revision_target_version",
            ),
        )

    inspector = sa.inspect(bind)
    columns = {column["name"] for column in inspector.get_columns("care_state_revisions")}
    required = {
        "id", "person_id", "target_type", "target_id", "revision_number",
        "change_kind", "before_state", "after_state", "evidence_ids",
        "changed_by_caregiver_id", "changed_at",
    }
    missing = required - columns
    if missing:
        raise RuntimeError(
            "care_state_revisions is missing required columns: "
            + ", ".join(sorted(missing))
        )

    indexes = {item["name"] for item in inspector.get_indexes("care_state_revisions")}
    if "ix_care_state_revisions_person_target" not in indexes:
        op.create_index(
            "ix_care_state_revisions_person_target",
            "care_state_revisions",
            ["person_id", "target_type", "target_id"],
        )
    if "ix_care_state_revisions_person_changed" not in indexes:
        op.create_index(
            "ix_care_state_revisions_person_changed",
            "care_state_revisions",
            ["person_id", "changed_at"],
        )
    if "ix_care_state_revisions_person_id" not in indexes:
        op.create_index(
            "ix_care_state_revisions_person_id",
            "care_state_revisions",
            ["person_id"],
        )

    unique_constraints = {
        item["name"] for item in inspector.get_unique_constraints("care_state_revisions")
    }
    if "uq_care_state_revision_target_version" not in unique_constraints:
        op.create_unique_constraint(
            "uq_care_state_revision_target_version",
            "care_state_revisions",
            ["target_type", "target_id", "revision_number"],
        )


def downgrade() -> None:
    # Revision history is append-only audit data. Retain it on downgrade.
    return
