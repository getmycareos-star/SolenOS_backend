"""Persist explainable product-improvement decision assessments.

The durable-schema baseline may already have created this ORM table. Reconcile
that supported path without replacing records, and fail closed if the existing
table does not satisfy the full decision-record schema contract.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261209_01_learning_decisions"
down_revision = "20261208_04_learning_reviewers"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Improvement decisions require PostgreSQL.")
    table_name = "learning_decisions"
    inspector = sa.inspect(bind)
    if not inspector.has_table(table_name):
        op.create_table(
            table_name,
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("aggregate_id", sa.String(36), sa.ForeignKey("learning_aggregates.id", ondelete="CASCADE"), nullable=False),
            sa.Column("fingerprint", sa.String(160), nullable=False),
            sa.Column("algorithm_version", sa.String(48), nullable=False),
            sa.Column("priority_score", sa.Integer(), nullable=False),
            sa.Column("priority_band", sa.String(16), nullable=False),
            sa.Column("weakness_type", sa.String(48), nullable=False),
            sa.Column("evidence_quality", sa.String(24), nullable=False),
            sa.Column("impact_assessment", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("strategy_options", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("population_digest", sa.String(64), nullable=True),
            sa.Column("dimensions", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("evidence_snapshot", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("evidence_gaps", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("recommendation", sa.Text(), nullable=False),
            sa.Column("status", sa.String(24), nullable=False, server_default="candidate"),
            sa.Column("decision_note", sa.Text(), nullable=True),
            sa.Column("reviewer_id", sa.String(120), nullable=True),
            sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("improvement_id", sa.String(36), sa.ForeignKey("learning_improvements.id", ondelete="SET NULL"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("fingerprint", name="uq_learning_decisions_fingerprint"),
            sa.CheckConstraint("priority_score BETWEEN 0 AND 100", name="ck_learning_decision_score"),
            sa.CheckConstraint("priority_band IN ('low','medium','high','critical')", name="ck_learning_decision_priority_band"),
            sa.CheckConstraint("status IN ('candidate','accepted','deferred','rejected','proposal_created','stale')", name="ck_learning_decision_status"),
        )
        inspector = sa.inspect(bind)

    required_columns = {
        "id", "aggregate_id", "fingerprint", "algorithm_version", "priority_score",
        "priority_band", "weakness_type", "evidence_quality", "impact_assessment",
        "strategy_options", "population_digest", "dimensions", "evidence_snapshot",
        "evidence_gaps", "recommendation", "status", "decision_note", "reviewer_id",
        "reviewed_at", "improvement_id", "created_at", "updated_at",
    }
    actual_columns = {item["name"] for item in inspector.get_columns(table_name)}
    missing = required_columns - actual_columns
    if missing:
        raise RuntimeError(
            "Existing learning_decisions table is incomplete; "
            f"missing columns: {sorted(missing)}"
        )
    primary_key = inspector.get_pk_constraint(table_name).get("constrained_columns") or []
    if primary_key != ["id"]:
        raise RuntimeError(
            "Existing learning_decisions table has an unexpected primary key; "
            f"expected ['id'], got {primary_key!r}"
        )

    foreign_keys = inspector.get_foreign_keys(table_name)
    actual_foreign_keys = {
        (
            (item.get("constrained_columns") or [None])[0],
            item.get("referred_table"),
            (item.get("referred_columns") or [None])[0],
        )
        for item in foreign_keys
        if len(item.get("constrained_columns") or []) == 1
        and len(item.get("referred_columns") or []) == 1
    }
    required_foreign_keys = {
        ("aggregate_id", "learning_aggregates", "id"),
        ("improvement_id", "learning_improvements", "id"),
    }
    if not required_foreign_keys.issubset(actual_foreign_keys):
        raise RuntimeError("Existing learning_decisions table is missing a required foreign key")

    unique_constraints = {
        tuple(item.get("column_names") or [])
        for item in inspector.get_unique_constraints(table_name)
    }
    unique_indexes = {
        tuple(item.get("column_names") or [])
        for item in inspector.get_indexes(table_name)
        if item.get("unique")
    }
    if ("fingerprint",) not in unique_constraints | unique_indexes:
        op.create_unique_constraint("uq_learning_decisions_fingerprint", table_name, ["fingerprint"])

    checks = {item.get("name") for item in inspector.get_check_constraints(table_name)}
    for name, expression in (
        ("ck_learning_decision_score", "priority_score BETWEEN 0 AND 100"),
        ("ck_learning_decision_priority_band", "priority_band IN ('low','medium','high','critical')"),
        ("ck_learning_decision_status", "status IN ('candidate','accepted','deferred','rejected','proposal_created','stale')"),
    ):
        if name not in checks:
            op.create_check_constraint(name, table_name, expression)

    indexes = {item["name"] for item in inspector.get_indexes(table_name)}
    for name, columns in (
        ("ix_learning_decisions_priority", ["status", "priority_score"]),
        ("ix_learning_decisions_aggregate", ["aggregate_id"]),
        ("ix_learning_decisions_improvement", ["improvement_id"]),
        ("ix_learning_decisions_weakness", ["weakness_type"]),
    ):
        if name not in indexes:
            op.create_index(name, table_name, columns)


def downgrade():
    # The durable-schema baseline may have created this table before the
    # feature revision. Its ownership is ambiguous; preserve data and schema.
    pass
