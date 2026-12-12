"""Persist self-assessment execution state for idempotent retries and recovery."""
from alembic import op
import sqlalchemy as sa

revision = "20261212_07_self_assessment_runs"
down_revision = "20261212_06_self_assessment_invalidation"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Self-assessment run state requires PostgreSQL.")

    if not sa.inspect(bind).has_table("self_assessment_runs"):
        op.create_table(
            "self_assessment_runs",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("person_id", sa.String(36), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(36), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("idempotency_key", sa.String(64), nullable=False),
            sa.Column("status", sa.String(16), nullable=False, server_default="running"),
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("force_full", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("engine_version", sa.String(40), nullable=False),
            sa.Column("registry_version", sa.String(40), nullable=False),
            sa.Column("source_event_cursor", sa.String(36), nullable=True),
            sa.Column("snapshot_id", sa.String(36), sa.ForeignKey("self_assessment_snapshots.id", ondelete="SET NULL"), nullable=True),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("error_code", sa.String(120), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("person_id", "caregiver_id", "idempotency_key", name="uq_self_assessment_run_scope_key"),
            sa.CheckConstraint(
                "status IN ('running','completed','failed','abandoned')",
                name="ck_self_assessment_run_status",
            ),
        )

    indexes = {item["name"] for item in sa.inspect(bind).get_indexes("self_assessment_runs")}
    if "ix_self_assessment_runs_scope_created" not in indexes:
        op.create_index(
            "ix_self_assessment_runs_scope_created",
            "self_assessment_runs", ["person_id", "caregiver_id", "created_at"],
        )
    if "ix_self_assessment_runs_status_started" not in indexes:
        op.create_index(
            "ix_self_assessment_runs_status_started",
            "self_assessment_runs", ["status", "started_at"],
        )

    indexes = {item["name"] for item in sa.inspect(bind).get_indexes("self_assessment_runs")}
    if "uq_self_assessment_single_running_scope" not in indexes:
        op.create_index(
            "uq_self_assessment_single_running_scope",
            "self_assessment_runs",
            ["person_id", "caregiver_id"],
            unique=True,
            postgresql_where=sa.text("status = 'running'"),
        )

    bind.execute(sa.text("ALTER TABLE self_assessment_runs ENABLE ROW LEVEL SECURITY"))
    bind.execute(sa.text("ALTER TABLE self_assessment_runs FORCE ROW LEVEL SECURITY"))
    bind.execute(sa.text("DROP POLICY IF EXISTS self_assessment_runs_scope_policy ON self_assessment_runs"))
    bind.execute(sa.text("""
        CREATE POLICY self_assessment_runs_scope_policy
            ON self_assessment_runs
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
        DO $grant$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'solenos_runtime') THEN
                EXECUTE 'GRANT SELECT, INSERT, UPDATE ON TABLE self_assessment_runs TO solenos_runtime';
            END IF;
        END
        $grant$;
    """))


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql" or not sa.inspect(bind).has_table("self_assessment_runs"):
        return
    bind.execute(sa.text("DROP POLICY IF EXISTS self_assessment_runs_scope_policy ON self_assessment_runs"))
    bind.execute(sa.text("""
        DO $revoke$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'solenos_runtime') THEN
                EXECUTE 'REVOKE SELECT, INSERT, UPDATE ON TABLE self_assessment_runs FROM solenos_runtime';
            END IF;
        END
        $revoke$;
    """))
    op.drop_table("self_assessment_runs")
