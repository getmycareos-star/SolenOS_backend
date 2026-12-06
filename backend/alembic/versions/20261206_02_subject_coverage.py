"""Add subject-scoped observation coverage.

Revision ID: 20261206_02_subject_coverage
Revises: 20261206_01_sig_review_events
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261206_02_subject_coverage"
down_revision = "20261206_01_sig_review_events"
branch_labels = None
depends_on = None

TABLE = "observation_coverage"
INDEX = "ix_observation_coverage_subject_scope"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Subject-scoped observation coverage requires PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table(TABLE):
        raise RuntimeError("observation_coverage table is missing; refusing partial upgrade.")
    columns = {column["name"] for column in inspector.get_columns(TABLE)}
    if "subject_id" not in columns:
        op.add_column(TABLE, sa.Column("subject_id", sa.String(length=128), nullable=True))
    indexes = {index["name"] for index in inspect(bind).get_indexes(TABLE)}
    if INDEX not in indexes:
        op.create_index(
            INDEX,
            TABLE,
            ["person_id", "subject_type", "subject_id", "window_start", "window_end"],
            unique=False,
        )


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Subject-scoped observation coverage requires PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table(TABLE):
        return
    columns = {column["name"] for column in inspector.get_columns(TABLE)}
    if "subject_id" not in columns:
        return
    scoped_count = bind.execute(sa.text(
        "SELECT count(*) FROM observation_coverage WHERE subject_id IS NOT NULL"
    )).scalar_one()
    if scoped_count:
        raise RuntimeError(
            "Cannot remove subject-scoped observation coverage while scoped records exist; "
            "preserve longitudinal coverage history before downgrade."
        )
    indexes = {index["name"] for index in inspector.get_indexes(TABLE)}
    if INDEX in indexes:
        op.drop_index(INDEX, table_name=TABLE)
    op.drop_column(TABLE, "subject_id")
