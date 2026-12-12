"""Persist independently verified rollback evidence for controlled releases."""
from alembic import op
import sqlalchemy as sa

revision = "20261209_02_learning_rollback"
down_revision = "20261209_01_learning_execution"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    existing = {column["name"] for column in sa.inspect(bind).get_columns("learning_change_executions")}
    if "rollback_commit_sha" not in existing:
        op.add_column("learning_change_executions", sa.Column("rollback_commit_sha", sa.String(length=40), nullable=True))
    if "rollback_evidence" not in existing:
        op.add_column("learning_change_executions", sa.Column("rollback_evidence", sa.JSON(), nullable=True))


def downgrade():
    bind = op.get_bind()
    existing = {column["name"] for column in sa.inspect(bind).get_columns("learning_change_executions")}
    if "rollback_evidence" in existing:
        op.drop_column("learning_change_executions", "rollback_evidence")
    if "rollback_commit_sha" in existing:
        op.drop_column("learning_change_executions", "rollback_commit_sha")
