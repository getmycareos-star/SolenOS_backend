"""Record explicit caregiver appointment coverage and responses.

Revision ID: 20261209_02_cac
Revises: 20261209_01_crte
"""
from alembic import op
import sqlalchemy as sa

revision = "20261209_02_cac"
down_revision = "20261209_01_crte"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Caregiver appointment coverage requires PostgreSQL.")
    required = {"persons", "caregivers", "appointments"}
    missing = required - set(sa.inspect(bind).get_table_names())
    if missing:
        raise RuntimeError("Appointment coverage requires existing care tables: " + ", ".join(sorted(missing)))
    inspector = sa.inspect(bind)
    if not inspector.has_table("caregiver_appointment_coverage_events"):
        op.create_table(
            "caregiver_appointment_coverage_events",
        sa.Column("id", sa.String(), primary_key=True, nullable=False),
        sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
        sa.Column("appointment_id", sa.String(), sa.ForeignKey("appointments.id", ondelete="CASCADE"), nullable=False),
        sa.Column("assigned_caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("actor_caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="SET NULL"), nullable=True),
        sa.Column("event_action", sa.String(16), nullable=False),
        sa.Column("coverage_role", sa.String(32), nullable=False),
        sa.Column("effective_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("provenance", sa.Text(), nullable=False),
        sa.CheckConstraint("event_action IN ('proposed','accepted','declined','withdrawn','completed')", name="ck_caregiver_appt_coverage_action"),
        sa.CheckConstraint("coverage_role IN ('attend','transport','preparation','follow_up','supervision')", name="ck_caregiver_appt_coverage_role"),
    )
    inspector = sa.inspect(bind)
    indexes = {item["name"] for item in inspector.get_indexes("caregiver_appointment_coverage_events")}
    if "ix_caregiver_appt_coverage_latest" not in indexes:
        op.create_index(
            "ix_caregiver_appt_coverage_latest",
            "caregiver_appointment_coverage_events",
            ["person_id", "appointment_id", "assigned_caregiver_id", "coverage_role", "recorded_at"],
        )
    bind.execute(sa.text("ALTER TABLE caregiver_appointment_coverage_events ENABLE ROW LEVEL SECURITY"))
    bind.execute(sa.text("ALTER TABLE caregiver_appointment_coverage_events FORCE ROW LEVEL SECURITY"))
    bind.execute(sa.text("DROP POLICY IF EXISTS caregiver_appointment_coverage_person_scope ON caregiver_appointment_coverage_events"))
    bind.execute(sa.text("""
        CREATE POLICY caregiver_appointment_coverage_person_scope
        ON caregiver_appointment_coverage_events
        USING (person_id = NULLIF(current_setting('app.current_person_id', true), ''))
        WITH CHECK (person_id = NULLIF(current_setting('app.current_person_id', true), ''))
    """))
    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION reject_caregiver_appointment_coverage_mutation()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'Caregiver appointment coverage events are append-only';
        END;
        $$ LANGUAGE plpgsql
    """))
    bind.execute(sa.text("DROP TRIGGER IF EXISTS caregiver_appointment_coverage_events_immutable ON caregiver_appointment_coverage_events"))
    bind.execute(sa.text("""
        CREATE TRIGGER caregiver_appointment_coverage_events_immutable
        BEFORE UPDATE OR DELETE ON caregiver_appointment_coverage_events
        FOR EACH ROW EXECUTE FUNCTION reject_caregiver_appointment_coverage_mutation()
    """))


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Caregiver appointment coverage requires PostgreSQL.")
    bind.execute(sa.text("DROP TRIGGER IF EXISTS caregiver_appointment_coverage_events_immutable ON caregiver_appointment_coverage_events"))
    bind.execute(sa.text("DROP FUNCTION IF EXISTS reject_caregiver_appointment_coverage_mutation()"))
    op.drop_index("ix_caregiver_appt_coverage_latest", table_name="caregiver_appointment_coverage_events")
    op.drop_table("caregiver_appointment_coverage_events")
