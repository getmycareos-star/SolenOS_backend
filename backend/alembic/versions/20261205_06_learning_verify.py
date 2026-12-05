"""Require a durable verification artifact for verified learning improvements."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261205_06_learning_verify"
down_revision = "20261205_05_learning_review"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Learning verification evidence requires PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table("learning_improvements"):
        raise RuntimeError("Learning improvements table is missing.")
    columns = {c["name"] for c in inspector.get_columns("learning_improvements")}
    if "verification_artifact_ref" not in columns:
        op.add_column("learning_improvements", sa.Column("verification_artifact_ref", sa.String(255), nullable=True))


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Learning verification evidence requires PostgreSQL.")
    columns = {c["name"] for c in inspect(bind).get_columns("learning_improvements")}
    if "verification_artifact_ref" in columns:
        op.drop_column("learning_improvements", "verification_artifact_ref")
