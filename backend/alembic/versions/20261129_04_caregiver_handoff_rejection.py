"""Persist explicit caregiver responsibility handoff declines.

Revision ID: 20261129_04_caregiver_handoff_rejection
Revises: 20261129_03_historical_event_time_precision
"""
from alembic import op
import sqlalchemy as sa

revision = "20261129_04_caregiver_handoff_rejection"
down_revision = "20261129_03_historical_event_time_precision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Caregiver handoff rejection history requires PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("caregiver_handoffs"):
        raise RuntimeError("Required caregiver_handoffs table is missing.")
    columns = {column["name"] for column in inspector.get_columns("caregiver_handoffs")}
    if "rejection_reason" not in columns:
        op.add_column("caregiver_handoffs", sa.Column("rejection_reason", sa.Text(), nullable=True))
    if "rejected_by_caregiver_id" not in columns:
        op.add_column("caregiver_handoffs", sa.Column("rejected_by_caregiver_id", sa.String(), nullable=True))
        op.create_foreign_key(
            "fk_caregiver_handoffs_rejected_by_profile",
            "caregiver_handoffs",
            "caregiver_profiles",
            ["rejected_by_caregiver_id"],
            ["id"],
            ondelete="SET NULL",
        )
    if "rejected_at" not in columns:
        op.add_column("caregiver_handoffs", sa.Column("rejected_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    raise RuntimeError("Refusing to remove caregiver responsibility rejection history.")
