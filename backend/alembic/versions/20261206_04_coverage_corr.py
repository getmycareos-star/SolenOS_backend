"""Add immutable correction lineage to observation coverage.

Revision ID: 20261206_04_coverage_corr
Revises: 20261206_03_merge_heads
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261206_04_coverage_corr"
down_revision = "20261206_03_merge_heads"
branch_labels = None
depends_on = None

TABLE = "observation_coverage"
COLUMN = "supersedes_coverage_id"
FOREIGN_KEY = "fk_observation_coverage_supersedes"
UNIQUE = "uq_observation_coverage_supersedes"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Observation coverage correction lineage requires PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table(TABLE):
        raise RuntimeError("observation_coverage table is missing; refusing partial upgrade.")
    columns = {column["name"] for column in inspector.get_columns(TABLE)}
    if COLUMN not in columns:
        op.add_column(TABLE, sa.Column(COLUMN, sa.String(), nullable=True))
    foreign_keys = {item["name"] for item in inspect(bind).get_foreign_keys(TABLE)}
    if FOREIGN_KEY not in foreign_keys:
        op.create_foreign_key(
            FOREIGN_KEY, TABLE, TABLE, [COLUMN], ["id"], ondelete="RESTRICT"
        )
    constraints = {item["name"] for item in inspect(bind).get_unique_constraints(TABLE)}
    if UNIQUE not in constraints:
        op.create_unique_constraint(UNIQUE, TABLE, [COLUMN])


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Observation coverage correction lineage requires PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table(TABLE):
        return
    constraints = {item["name"] for item in inspect(bind).get_unique_constraints(TABLE)}
    if UNIQUE in constraints:
        op.drop_constraint(UNIQUE, TABLE, type_="unique")
    foreign_keys = {item["name"] for item in inspect(bind).get_foreign_keys(TABLE)}
    if FOREIGN_KEY in foreign_keys:
        op.drop_constraint(FOREIGN_KEY, TABLE, type_="foreignkey")
    columns = {column["name"] for column in inspect(bind).get_columns(TABLE)}
    if COLUMN in columns:
        op.drop_column(TABLE, COLUMN)
