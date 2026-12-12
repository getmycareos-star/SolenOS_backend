"""Distinguish release authorization from an operator-reported deployment."""
from alembic import op
import sqlalchemy as sa

revision = "20261209_03_release_attestation"
down_revision = "20261209_02_learning_rollback"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    existing = {column["name"] for column in sa.inspect(bind).get_columns("learning_change_executions")}
    additions = (
        ("release_deployment_ref", sa.String(length=180)),
        ("release_environment", sa.String(length=24)),
        ("release_recorded_by", sa.String(length=120)),
        ("release_recorded_at", sa.DateTime(timezone=True)),
    )
    for name, column_type in additions:
        if name not in existing:
            op.add_column("learning_change_executions", sa.Column(name, column_type, nullable=True))

    checks = {item.get("name") for item in sa.inspect(bind).get_check_constraints("learning_change_executions")}
    if "ck_learning_change_execution_release_status" in checks:
        op.drop_constraint("ck_learning_change_execution_release_status", "learning_change_executions", type_="check")
    op.create_check_constraint(
        "ck_learning_change_execution_release_status",
        "learning_change_executions",
        "release_status IN ('not_authorized','authorized','deployment_reported','rollback_required','rolled_back')",
    )


def downgrade():
    bind = op.get_bind()
    checks = {item.get("name") for item in sa.inspect(bind).get_check_constraints("learning_change_executions")}
    if "ck_learning_change_execution_release_status" in checks:
        op.drop_constraint("ck_learning_change_execution_release_status", "learning_change_executions", type_="check")
    op.create_check_constraint(
        "ck_learning_change_execution_release_status",
        "learning_change_executions",
        "release_status IN ('not_authorized','authorized','rollback_required','rolled_back')",
    )
    existing = {column["name"] for column in sa.inspect(bind).get_columns("learning_change_executions")}
    for name in ("release_recorded_at", "release_recorded_by", "release_environment", "release_deployment_ref"):
        if name in existing:
            op.drop_column("learning_change_executions", name)
