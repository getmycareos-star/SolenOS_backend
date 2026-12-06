"""Add caregiver-scoped task duration baselines.

Revision ID: 20261206_13_cgwb
Revises: 20261206_12_cgav
"""
from alembic import op
import sqlalchemy as sa

revision = "20261206_13_cgwb"
down_revision = "20261206_12_cgav"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Caregiver workflow baselines require PostgreSQL.")
    inspector = sa.inspect(bind)
    required = {"persons", "caregivers"}
    missing = required - set(inspector.get_table_names())
    if missing:
        raise RuntimeError("Caregiver workflow baselines require identity tables: " + ", ".join(sorted(missing)))
    if not inspector.has_table("caregiver_workflow_baselines"):
        op.create_table(
            "caregiver_workflow_baselines",
            sa.Column("id", sa.String(36), primary_key=True, nullable=False),
            sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("workflow", sa.String(48), nullable=False),
            sa.Column("task_key", sa.String(64), nullable=False),
            sa.Column("baseline_seconds", sa.Integer(), nullable=False),
            sa.Column("baseline_method", sa.String(24), nullable=False),
            sa.Column("sample_count", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("baseline_seconds BETWEEN 5 AND 14400", name="ck_caregiver_workflow_baseline_seconds"),
            sa.CheckConstraint("baseline_method IN ('caregiver_estimate', 'timed_observation')", name="ck_caregiver_workflow_baseline_method"),
            sa.CheckConstraint("sample_count BETWEEN 1 AND 10", name="ck_caregiver_workflow_baseline_samples"),
        )
    bind.execute(sa.text("ALTER TABLE caregiver_workflow_baselines ENABLE ROW LEVEL SECURITY"))
    bind.execute(sa.text("ALTER TABLE caregiver_workflow_baselines FORCE ROW LEVEL SECURITY"))
    bind.execute(sa.text("DROP POLICY IF EXISTS caregiver_workflow_baselines_scope_policy ON caregiver_workflow_baselines"))
    bind.execute(sa.text("""
        CREATE POLICY caregiver_workflow_baselines_scope_policy
        ON caregiver_workflow_baselines
        USING (
            person_id = NULLIF(current_setting('app.current_person_id', true), '')
            AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
        )
        WITH CHECK (
            person_id = NULLIF(current_setting('app.current_person_id', true), '')
            AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
        )
    """))
    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION reject_caregiver_workflow_baseline_update()
        RETURNS trigger AS $baseline$
        BEGIN
            RAISE EXCEPTION 'caregiver workflow baselines are append-only';
        END;
        $baseline$ LANGUAGE plpgsql
    """))
    bind.execute(sa.text("""
        DROP TRIGGER IF EXISTS trg_caregiver_workflow_baseline_no_update
        ON caregiver_workflow_baselines
    """))
    bind.execute(sa.text("""
        CREATE TRIGGER trg_caregiver_workflow_baseline_no_update
        BEFORE UPDATE ON caregiver_workflow_baselines
        FOR EACH ROW EXECUTE FUNCTION reject_caregiver_workflow_baseline_update()
    """))
    indexes = {item["name"] for item in sa.inspect(bind).get_indexes("caregiver_workflow_baselines")}
    if "ix_caregiver_workflow_baseline_scope" not in indexes:
        op.create_index("ix_caregiver_workflow_baseline_scope", "caregiver_workflow_baselines", ["person_id", "caregiver_id", "workflow", "task_key", "recorded_at"])


def downgrade():
    # Keep historical baselines; rollback is intentionally non-destructive.
    pass
