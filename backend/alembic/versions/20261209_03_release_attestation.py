"""Distinguish release authorization from an operator-reported deployment."""
from alembic import op
import sqlalchemy as sa

revision = "20261209_03_release_attestation"
down_revision = "20261209_02_learning_rollback"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("learning_change_executions", sa.Column("release_deployment_ref", sa.String(length=180), nullable=True))
    op.add_column("learning_change_executions", sa.Column("release_environment", sa.String(length=24), nullable=True))
    op.add_column("learning_change_executions", sa.Column("release_recorded_by", sa.String(length=120), nullable=True))
    op.add_column("learning_change_executions", sa.Column("release_recorded_at", sa.DateTime(timezone=True), nullable=True))
    op.drop_constraint("ck_learning_change_execution_release_status", "learning_change_executions", type_="check")
    op.create_check_constraint(
        "ck_learning_change_execution_release_status",
        "learning_change_executions",
        "release_status IN ('not_authorized','authorized','deployment_reported','rollback_required','rolled_back')",
    )


def downgrade():
    op.drop_constraint("ck_learning_change_execution_release_status", "learning_change_executions", type_="check")
    op.create_check_constraint(
        "ck_learning_change_execution_release_status",
        "learning_change_executions",
        "release_status IN ('not_authorized','authorized','rollback_required','rolled_back')",
    )
    op.drop_column("learning_change_executions", "release_recorded_at")
    op.drop_column("learning_change_executions", "release_recorded_by")
    op.drop_column("learning_change_executions", "release_environment")
    op.drop_column("learning_change_executions", "release_deployment_ref")
