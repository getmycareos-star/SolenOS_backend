"""Add a separately governed software-change execution and release gate.

The durable-schema baseline registers the complete ORM metadata and may create
this table before this feature revision runs. Reconcile that supported path
without replacing rows; fail closed when an existing table is structurally
incomplete.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261209_01_learning_execution"
down_revision = "20261208_04_learning_reviewers"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    table_name = "learning_change_executions"

    if not inspector.has_table(table_name):
        op.create_table(
            table_name,
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("improvement_id", sa.String(length=36), nullable=False),
            sa.Column("change_class", sa.String(length=32), nullable=False),
            sa.Column("root_cause_summary", sa.Text(), nullable=False),
            sa.Column("affected_components", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("implementation_spec", sa.Text(), nullable=False),
            sa.Column("affected_quality_contracts", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("required_test_nodes", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("rollback_plan", sa.Text(), nullable=False),
            sa.Column("implementation_commit_sha", sa.String(length=40), nullable=True),
            sa.Column("implementation_evidence", sa.JSON(), nullable=True),
            sa.Column("implementation_recorded_by", sa.String(length=120), nullable=True),
            sa.Column("implementation_recorded_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("release_status", sa.String(length=24), nullable=False, server_default="not_authorized"),
            sa.Column("release_approved_by", sa.String(length=120), nullable=True),
            sa.Column("release_approved_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("release_deployment_ref", sa.String(length=180), nullable=True),
            sa.Column("release_environment", sa.String(length=24), nullable=True),
            sa.Column("release_recorded_by", sa.String(length=120), nullable=True),
            sa.Column("release_recorded_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("rollback_status", sa.String(length=24), nullable=False, server_default="not_started"),
            sa.Column("rollback_note", sa.Text(), nullable=True),
            sa.Column("rollback_commit_sha", sa.String(length=40), nullable=True),
            sa.Column("rollback_evidence", sa.JSON(), nullable=True),
            sa.Column("rollback_recorded_by", sa.String(length=120), nullable=True),
            sa.Column("rollback_recorded_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["improvement_id"], ["learning_improvements.id"], ondelete="RESTRICT"),
            sa.UniqueConstraint("improvement_id", name="uq_learning_change_execution_improvement"),
            sa.CheckConstraint(
                "change_class IN ('retrieval','workflow','software','governance','observability')",
                name="ck_learning_change_execution_class",
            ),
            sa.CheckConstraint(
                "release_status IN ('not_authorized','authorized','deployment_reported','rollback_required','rolled_back')",
                name="ck_learning_change_execution_release_status",
            ),
            sa.CheckConstraint(
                "rollback_status IN ('not_started','required','in_progress','verified')",
                name="ck_learning_change_execution_rollback_status",
            ),
        )
        inspector = sa.inspect(bind)

    required_columns = {
        "id", "improvement_id", "change_class", "root_cause_summary",
        "affected_components", "implementation_spec", "affected_quality_contracts",
        "required_test_nodes", "rollback_plan", "implementation_commit_sha",
        "implementation_evidence", "implementation_recorded_by", "implementation_recorded_at",
        "release_status", "release_approved_by", "release_approved_at",
        "release_deployment_ref", "release_environment", "release_recorded_by",
        "release_recorded_at", "rollback_status", "rollback_note", "rollback_commit_sha",
        "rollback_evidence", "rollback_recorded_by", "rollback_recorded_at",
        "created_at", "updated_at",
    }
    actual_columns = {column["name"] for column in inspector.get_columns(table_name)}
    missing_columns = required_columns - actual_columns
    if missing_columns:
        raise RuntimeError(
            "Existing learning_change_executions table is incomplete; "
            f"missing columns: {sorted(missing_columns)}"
        )

    primary_key = inspector.get_pk_constraint(table_name).get("constrained_columns") or []
    if primary_key != ["id"]:
        raise RuntimeError(
            "Existing learning_change_executions table has an unexpected primary key; "
            f"expected ['id'], got {primary_key!r}"
        )

    foreign_keys = inspector.get_foreign_keys(table_name)
    if not any(
        item.get("constrained_columns") == ["improvement_id"]
        and item.get("referred_table") == "learning_improvements"
        and item.get("referred_columns") == ["id"]
        for item in foreign_keys
    ):
        raise RuntimeError(
            "Existing learning_change_executions table is missing its improvement ownership foreign key"
        )

    unique_constraints = {
        tuple(item.get("column_names") or [])
        for item in inspector.get_unique_constraints(table_name)
    }
    unique_indexes = {
        tuple(item.get("column_names") or [])
        for item in inspector.get_indexes(table_name)
        if item.get("unique")
    }
    if ("improvement_id",) not in unique_constraints | unique_indexes:
        op.create_unique_constraint(
            "uq_learning_change_execution_improvement",
            table_name,
            ["improvement_id"],
        )

    check_constraints = {
        item.get("name"): " ".join((item.get("sqltext") or "").split()).casefold()
        for item in inspector.get_check_constraints(table_name)
    }
    expected_checks = {
        "ck_learning_change_execution_class": (
            "change_class in ('retrieval','workflow','software','governance','observability')"
        ),
        "ck_learning_change_execution_release_status": (
            "release_status in ('not_authorized','authorized','deployment_reported','rollback_required','rolled_back')"
        ),
        "ck_learning_change_execution_rollback_status": (
            "rollback_status in ('not_started','required','in_progress','verified')"
        ),
    }
    for name, expected in expected_checks.items():
        if name not in check_constraints:
            op.create_check_constraint(name, table_name, expected)

    indexes = {item["name"] for item in inspector.get_indexes(table_name)}
    if "ix_learning_change_execution_release_status" not in indexes:
        op.create_index(
            "ix_learning_change_execution_release_status",
            table_name,
            ["release_status", "created_at"],
        )


def downgrade():
    # The durable-schema baseline may have created this table before this
    # feature revision. Ownership is therefore ambiguous; preserve its data.
    pass
