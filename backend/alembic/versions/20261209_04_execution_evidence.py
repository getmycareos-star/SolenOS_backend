"""Persist the complete verified implementation evidence binding."""
from alembic import op
import sqlalchemy as sa

revision = "20261209_04_execution_evidence"
down_revision = "20261209_03_release_attestation"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    existing = {column["name"] for column in sa.inspect(bind).get_columns("learning_change_executions")}
    if "implementation_evidence" not in existing:
        op.add_column("learning_change_executions", sa.Column("implementation_evidence", sa.JSON(), nullable=True))


def downgrade():
    bind = op.get_bind()
    existing = {column["name"] for column in sa.inspect(bind).get_columns("learning_change_executions")}
    if "implementation_evidence" in existing:
        op.drop_column("learning_change_executions", "implementation_evidence")
