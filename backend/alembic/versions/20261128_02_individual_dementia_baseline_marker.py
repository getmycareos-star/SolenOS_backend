"""Persist caregiver-designated individual care baseline markers.

Revision ID: 20261128_02_individual_dementia_baseline_marker
Revises: 20261128_01_dementia_knowledge_store
"""
import sqlalchemy as sa
from sqlalchemy import inspect

from alembic import op

revision = "20261128_02_individual_dementia_baseline_marker"
down_revision = "20261128_01_dementia_knowledge_store"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Individual care baseline persistence requires PostgreSQL.")
    if not inspect(bind).has_table("care_assertions"):
        raise RuntimeError("care_assertions must exist before individual baseline markers can be added.")
    columns = {column["name"] for column in inspect(bind).get_columns("care_assertions")}
    if "is_baseline" not in columns:
        op.add_column(
            "care_assertions",
            sa.Column("is_baseline", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
    indexes = {item["name"] for item in inspect(bind).get_indexes("care_assertions")}
    if "ix_care_assertions_person_baseline_field" not in indexes:
        op.create_index(
            "ix_care_assertions_person_baseline_field",
            "care_assertions",
            ["person_id", "is_baseline", "field", "recorded_at"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    indexes = {item["name"] for item in inspect(bind).get_indexes("care_assertions")}
    if "ix_care_assertions_person_baseline_field" in indexes:
        op.drop_index("ix_care_assertions_person_baseline_field", table_name="care_assertions")
    columns = {column["name"] for column in inspect(bind).get_columns("care_assertions")}
    if "is_baseline" in columns:
        op.drop_column("care_assertions", "is_baseline")
