"""Persist longitudinal observation span and explicitly reported timing.

Revision ID: 20261206_11_change_temporal
Revises: 20261206_10_merge_cide_heads
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261206_11_change_temporal"
down_revision = "20261206_10_merge_cide_heads"
branch_labels = None
depends_on = None

TABLE = "changes"
COLUMNS = (
    ("related_observation_count", sa.Integer(), None),
    ("first_observed_at", sa.DateTime(timezone=True), None),
    ("last_observed_at", sa.DateTime(timezone=True), None),
    ("reported_timing", sa.String(length=24), None),
)
CONSTRAINT = "ck_changes_reported_timing"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Longitudinal change temporal persistence requires PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table(TABLE):
        raise RuntimeError("changes table is missing; refusing partial temporal upgrade.")
    existing = {column["name"] for column in inspector.get_columns(TABLE)}
    for name, column_type, _default in COLUMNS:
        if name not in existing:
            op.add_column(TABLE, sa.Column(name, column_type, nullable=True))
    constraints = {item["name"] for item in inspect(bind).get_check_constraints(TABLE)}
    if CONSTRAINT not in constraints:
        op.create_check_constraint(
            CONSTRAINT,
            TABLE,
            "reported_timing IS NULL OR reported_timing IN "
            "('sudden', 'gradual', 'intermittent', 'recurring', 'persistent', 'unknown')",
        )


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Longitudinal change temporal persistence requires PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table(TABLE):
        return
    constraints = {item["name"] for item in inspect(bind).get_check_constraints(TABLE)}
    if CONSTRAINT in constraints:
        op.drop_constraint(CONSTRAINT, TABLE, type_="check")
    existing = {column["name"] for column in inspect(bind).get_columns(TABLE)}
    for name, _column_type, _default in reversed(COLUMNS):
        if name in existing:
            op.drop_column(TABLE, name)
