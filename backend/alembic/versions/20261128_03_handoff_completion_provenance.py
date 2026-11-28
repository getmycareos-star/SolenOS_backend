"""Persist caregiver handoff acceptance and completion provenance.

Revision ID: 20261128_03_handoff_completion_provenance
Revises: 20261128_02_individual_dementia_baseline_marker
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261128_03_handoff_completion_provenance"
down_revision = "20261128_02_individual_dementia_baseline_marker"
branch_labels = None
depends_on = None

COLUMNS = (
    ("accepted_by_caregiver_id", sa.String(), sa.ForeignKey("caregiver_profiles.id", ondelete="SET NULL")),
    ("accepted_at", sa.DateTime(timezone=True), None),
    ("completed_by_caregiver_id", sa.String(), sa.ForeignKey("caregiver_profiles.id", ondelete="SET NULL")),
    ("completed_at", sa.DateTime(timezone=True), None),
    ("updated_by_caregiver_id", sa.String(), sa.ForeignKey("caregiver_profiles.id", ondelete="SET NULL")),
)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Caregiver handoff provenance requires PostgreSQL.")
    if not inspect(bind).has_table("caregiver_handoffs"):
        raise RuntimeError("caregiver_handoffs must exist before handoff provenance can be added.")
    existing = {column["name"] for column in inspect(bind).get_columns("caregiver_handoffs")}
    for name, column_type, foreign_key in COLUMNS:
        if name not in existing:
            column = sa.Column(name, column_type, nullable=True)
            if foreign_key is not None:
                column.append_foreign_key(foreign_key)
            op.add_column("caregiver_handoffs", column)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql" or not inspect(bind).has_table("caregiver_handoffs"):
        return
    existing = {column["name"] for column in inspect(bind).get_columns("caregiver_handoffs")}
    for name, _, _ in reversed(COLUMNS):
        if name in existing:
            op.drop_column("caregiver_handoffs", name)
