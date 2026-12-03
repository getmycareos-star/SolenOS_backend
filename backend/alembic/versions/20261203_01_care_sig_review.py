"""Persist caregiver corrections to generated significance assessments.

Revision ID: 20261203_01_care_sig_review
Revises: 20261129_04_caregiver_handoff_rejection
"""
from alembic import op
import sqlalchemy as sa

revision = "20261203_01_care_sig_review"
down_revision = "20261129_04_caregiver_handoff_rejection"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Care significance review history requires PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("change_confirmation_events"):
        raise RuntimeError("Required change_confirmation_events table is missing.")
    columns = {column["name"] for column in inspector.get_columns("change_confirmation_events")}
    if "corrected_interpretation" not in columns:
        op.add_column(
            "change_confirmation_events",
            sa.Column("corrected_interpretation", sa.Text(), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Care significance review history requires PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("change_confirmation_events"):
        return
    has_corrections = bind.execute(
        sa.text(
            "SELECT 1 FROM change_confirmation_events "
            "WHERE corrected_interpretation IS NOT NULL LIMIT 1"
        )
    ).first()
    if has_corrections:
        raise RuntimeError(
            "Cannot remove caregiver correction history; export and reconcile it before downgrade."
        )
    columns = {column["name"] for column in inspector.get_columns("change_confirmation_events")}
    if "corrected_interpretation" in columns:
        op.drop_column("change_confirmation_events", "corrected_interpretation")
