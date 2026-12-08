"""Add learning maintenance run audit and controlled-experiment fields.

Product-learning telemetry only; no care-record table is touched.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261208_01_learn_maint"
down_revision = "20261206_13_cgwb"
branch_labels = None
depends_on = None

_COLUMNS = (
    ("owner", sa.String(120), None),
    ("test_window_start", sa.DateTime(timezone=True), None),
    ("test_window_end", sa.DateTime(timezone=True), None),
    ("cohort", sa.JSON(), "{}"),
    ("guardrails", sa.JSON(), "{}"),
    ("stop_conditions", sa.JSON(), "{}"),
    ("evaluation_plan", sa.JSON(), "{}"),
    ("baseline_sha256", sa.String(64), None),
    ("approved_by", sa.String(120), None),
    ("approved_at", sa.DateTime(timezone=True), None),
    ("verification_evidence", sa.JSON(), "{}"),
    ("evidence_binding_sha256", sa.String(64), None),
)


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Learning maintenance requires PostgreSQL.")
    insp = inspect(bind)
    if not insp.has_table("learning_maintenance_runs"):
        op.create_table(
            "learning_maintenance_runs",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("job", sa.String(24), nullable=False),
            sa.Column("trigger", sa.String(24), nullable=False, server_default="scheduler"),
            sa.Column("status", sa.String(16), nullable=False, server_default="running"),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("finished_at", sa.DateTime(timezone=True)),
            sa.Column("counts", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("error_type", sa.String(120)),
            sa.CheckConstraint("status IN ('running','succeeded','failed','abandoned')", name="ck_learning_maintenance_run_status"),
        )
        op.create_index("ix_learning_maintenance_runs_job_started", "learning_maintenance_runs", ["job", "started_at"])
    existing = {c["name"] for c in insp.get_columns("learning_improvements")}
    for name, column_type, default in _COLUMNS:
        if name not in existing:
            op.add_column("learning_improvements", sa.Column(
                name, column_type, nullable=default is None,
                server_default=sa.text(f"'{default}'") if default is not None else None,
            ))
    # Retention scans order by these columns.
    ix = {i["name"] for i in insp.get_indexes("product_usage_events")}
    if "ix_product_usage_received_id" not in ix:
        op.create_index("ix_product_usage_received_id", "product_usage_events", ["received_at", "id"])
    ix = {i["name"] for i in insp.get_indexes("product_feedback")}
    if "ix_product_feedback_created_id" not in ix:
        op.create_index("ix_product_feedback_created_id", "product_feedback", ["created_at", "id"])
    op.execute("""CREATE OR REPLACE FUNCTION reject_learning_baseline_mutation() RETURNS trigger AS $$
    BEGIN
      IF NEW.baseline_metrics::text IS DISTINCT FROM OLD.baseline_metrics::text
         OR (OLD.baseline_sha256 IS NOT NULL AND NEW.baseline_sha256 IS DISTINCT FROM OLD.baseline_sha256)
         OR NEW.aggregate_id IS DISTINCT FROM OLD.aggregate_id THEN
        RAISE EXCEPTION 'Improvement baseline is immutable';
      END IF;
      RETURN NEW;
    END; $$ LANGUAGE plpgsql""")
    op.execute("DROP TRIGGER IF EXISTS trg_learning_improvement_baseline_immutable ON learning_improvements")
    op.execute("""CREATE TRIGGER trg_learning_improvement_baseline_immutable BEFORE UPDATE ON learning_improvements
    FOR EACH ROW EXECUTE FUNCTION reject_learning_baseline_mutation()""")


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Learning maintenance requires PostgreSQL.")
    op.execute("DROP TRIGGER IF EXISTS trg_learning_improvement_baseline_immutable ON learning_improvements")
    op.execute("DROP FUNCTION IF EXISTS reject_learning_baseline_mutation()")
    op.execute("DROP INDEX IF EXISTS ix_product_feedback_created_id")
    op.execute("DROP INDEX IF EXISTS ix_product_usage_received_id")
    insp = inspect(bind)
    existing = {c["name"] for c in insp.get_columns("learning_improvements")}
    for name, _, _ in reversed(_COLUMNS):
        if name in existing:
            op.drop_column("learning_improvements", name)
    if insp.has_table("learning_maintenance_runs"):
        op.drop_table("learning_maintenance_runs")
