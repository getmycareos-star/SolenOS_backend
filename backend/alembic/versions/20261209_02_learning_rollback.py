"""Persist independently verified rollback evidence for controlled releases."""
from alembic import op
import sqlalchemy as sa

revision = "20261209_02_learning_rollback"
down_revision = "20261209_01_learning_execution"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("learning_change_executions", sa.Column("rollback_commit_sha", sa.String(length=40), nullable=True))
    op.add_column("learning_change_executions", sa.Column("rollback_evidence", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("learning_change_executions", "rollback_evidence")
    op.drop_column("learning_change_executions", "rollback_commit_sha")
