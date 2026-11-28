"""Persist completion outcomes for family responsibility transfers.

Revision ID: 20261128_05_responsibility_transfer_completion
Revises: 20261128_04_merge_handoff_and_dementia_review
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "20261128_05_responsibility_transfer_completion"
down_revision = "20261128_04_merge_handoff_and_dementia_review"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Responsibility transfer completion requires PostgreSQL.")
    if not inspect(bind).has_table("caregiver_responsibility_transfers"):
        raise RuntimeError("caregiver_responsibility_transfers must exist before completion fields can be added.")
    existing = {column["name"] for column in inspect(bind).get_columns("caregiver_responsibility_transfers")}
    columns = (
        ("completed_at", sa.DateTime(timezone=True), None),
        ("completed_by_caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="SET NULL")),
        ("completion_evidence", sa.String(2000), None),
    )
    for name, column_type, foreign_key in columns:
        if name not in existing:
            column = sa.Column(name, column_type, nullable=True)
            if foreign_key is not None:
                column.append_foreign_key(foreign_key)
            op.add_column("caregiver_responsibility_transfers", column)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql" or not inspect(bind).has_table("caregiver_responsibility_transfers"):
        return
    existing = {column["name"] for column in inspect(bind).get_columns("caregiver_responsibility_transfers")}
    for name in ("completion_evidence", "completed_by_caregiver_id", "completed_at"):
        if name in existing:
            op.drop_column("caregiver_responsibility_transfers", name)
