"""Add explicit, expiring caregiver availability and willingness reports.

Revision ID: 20261206_12_caregiver_availability
Revises: 20261206_11_change_temporal
"""
from alembic import op
import sqlalchemy as sa

revision = "20261206_12_caregiver_availability"
down_revision = "20261206_11_change_temporal"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Caregiver availability reports require PostgreSQL.")
    inspector = sa.inspect(bind)
    required = {"persons", "caregivers"}
    missing = required - set(inspector.get_table_names())
    if missing:
        raise RuntimeError("Caregiver availability requires identity tables: " + ", ".join(sorted(missing)))
    if not inspector.has_table("caregiver_availability_reports"):
        op.create_table(
            "caregiver_availability_reports",
            sa.Column("id", sa.String(36), primary_key=True, nullable=False),
            sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("availability_status", sa.String(16), nullable=False),
            sa.Column("willingness_status", sa.String(16), nullable=False),
            sa.Column("support_scope", sa.String(24), nullable=False, server_default="general"),
            sa.Column("report_status", sa.String(16), nullable=False, server_default="confirmed"),
            sa.Column("effective_from", sa.DateTime(timezone=True), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("reported_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("availability_status IN ('available', 'limited', 'unavailable', 'unknown')", name="ck_caregiver_availability_status"),
            sa.CheckConstraint("willingness_status IN ('willing', 'not_willing', 'unknown')", name="ck_caregiver_willingness_status"),
            sa.CheckConstraint("report_status IN ('confirmed', 'withdrawn')", name="ck_caregiver_availability_report_status"),
            sa.CheckConstraint("support_scope IN ('general', 'daily_care', 'medication', 'appointments', 'documents', 'supervision', 'transport', 'other')", name="ck_caregiver_availability_scope"),
        )
    bind.execute(sa.text("ALTER TABLE caregiver_availability_reports ENABLE ROW LEVEL SECURITY"))
    bind.execute(sa.text("ALTER TABLE caregiver_availability_reports FORCE ROW LEVEL SECURITY"))
    bind.execute(sa.text("DROP POLICY IF EXISTS caregiver_availability_reports_scope_policy ON caregiver_availability_reports"))
    bind.execute(sa.text("""
        CREATE POLICY caregiver_availability_reports_scope_policy
        ON caregiver_availability_reports
        USING (
            person_id = NULLIF(current_setting('app.current_person_id', true), '')
        )
        WITH CHECK (
            person_id = NULLIF(current_setting('app.current_person_id', true), '')
            AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
        )
    """))
    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION reject_caregiver_availability_report_update()
        RETURNS trigger AS $availability$
        BEGIN
            RAISE EXCEPTION 'caregiver availability reports are append-only';
        END;
        $availability$ LANGUAGE plpgsql
    """))
    bind.execute(sa.text("""
        DROP TRIGGER IF EXISTS trg_caregiver_availability_report_no_update
        ON caregiver_availability_reports
    """))
    bind.execute(sa.text("""
        CREATE TRIGGER trg_caregiver_availability_report_no_update
        BEFORE UPDATE ON caregiver_availability_reports
        FOR EACH ROW EXECUTE FUNCTION reject_caregiver_availability_report_update()
    """))
    inspector = sa.inspect(bind)
    indexes = {item["name"] for item in inspector.get_indexes("caregiver_availability_reports")}
    if "ix_caregiver_availability_person_actor_time" not in indexes:
        op.create_index("ix_caregiver_availability_person_actor_time", "caregiver_availability_reports", ["person_id", "caregiver_id", "reported_at"])
    if "ix_caregiver_availability_person_expiry" not in indexes:
        op.create_index("ix_caregiver_availability_person_expiry", "caregiver_availability_reports", ["person_id", "expires_at"])


def downgrade():
    # Availability history is intentionally retained on downgrade.
    pass
