"""Track the contributing subject set for each learning aggregate.

The digest is scoped to the aggregate fingerprint and contains no raw subject IDs.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261208_03_learning_population"
down_revision = "20261208_02_merge_learn_maint"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Learning population integrity requires PostgreSQL.")
    columns = {column["name"] for column in inspect(bind).get_columns("learning_aggregates")}
    if "subject_population_digest" not in columns:
        op.add_column(
            "learning_aggregates",
            sa.Column("subject_population_digest", sa.String(64), nullable=True),
        )


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Learning population integrity requires PostgreSQL.")
    columns = {column["name"] for column in inspect(bind).get_columns("learning_aggregates")}
    if "subject_population_digest" in columns:
        op.drop_column("learning_aggregates", "subject_population_digest")
