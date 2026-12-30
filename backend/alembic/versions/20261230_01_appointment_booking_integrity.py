"""Add explicit provider-confirmation state to appointments.

Legacy appointment status describes visit timing/display and is not proof of
provider booking. Existing rows are conservatively backfilled as not_booked.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261230_01_appointment_booking_integrity"
down_revision = "20261228_02_appointment_revision_ledger"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Appointment booking integrity migration requires PostgreSQL.")

    op.execute("""
        ALTER TABLE appointments
        ADD COLUMN IF NOT EXISTS booking_status VARCHAR(32) NOT NULL DEFAULT 'not_booked'
    """)
    op.execute("""
        ALTER TABLE appointments
        ADD COLUMN IF NOT EXISTS booking_confirmation_method VARCHAR(32)
    """)
    op.execute("""
        ALTER TABLE appointments
        ADD COLUMN IF NOT EXISTS booking_confirmation_note TEXT
    """)
    op.execute("""
        ALTER TABLE appointments
        ADD COLUMN IF NOT EXISTS booking_confirmed_at TIMESTAMPTZ
    """)
    op.execute("""
        ALTER TABLE appointments
        ADD COLUMN IF NOT EXISTS booking_confirmed_by_caregiver_id VARCHAR(36)
    """)

    op.execute("""
        UPDATE appointments
        SET booking_status = 'not_booked'
        WHERE booking_status IS NULL OR booking_status NOT IN
            ('not_booked', 'booking_requested', 'confirmed', 'cancelled', 'rescheduled')
    """)

    constraints = {item["name"] for item in sa.inspect(bind).get_check_constraints("appointments")}
    if "ck_appointments_booking_status" not in constraints:
        op.create_check_constraint(
            "ck_appointments_booking_status",
            "appointments",
            "booking_status IN ('not_booked', 'booking_requested', 'confirmed', 'cancelled', 'rescheduled')",
        )
    if "ck_appointments_booking_confirmation_method" not in constraints:
        op.create_check_constraint(
            "ck_appointments_booking_confirmation_method",
            "appointments",
            "booking_confirmation_method IS NULL OR booking_confirmation_method IN "
            "('phone', 'provider_portal', 'provider_email', 'in_person', 'other')",
        )
    if "ck_appointments_confirmed_has_attribution" not in constraints:
        op.create_check_constraint(
            "ck_appointments_confirmed_has_attribution",
            "appointments",
            "booking_status <> 'confirmed' OR "
            "(booking_confirmation_method IS NOT NULL AND "
            "booking_confirmation_note IS NOT NULL AND length(btrim(booking_confirmation_note)) >= 5 AND "
            "booking_confirmed_at IS NOT NULL AND "
            "booking_confirmed_by_caregiver_id IS NOT NULL AND "
            "(scheduled_at IS NOT NULL OR scheduled_date IS NOT NULL))",
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Appointment booking integrity migration requires PostgreSQL.")
    op.drop_constraint("ck_appointments_confirmed_has_attribution", "appointments", type_="check")
    op.drop_constraint("ck_appointments_booking_confirmation_method", "appointments", type_="check")
    op.drop_constraint("ck_appointments_booking_status", "appointments", type_="check")
    op.drop_column("appointments", "booking_confirmed_by_caregiver_id")
    op.drop_column("appointments", "booking_confirmed_at")
    op.drop_column("appointments", "booking_confirmation_note")
    op.drop_column("appointments", "booking_confirmation_method")
    op.drop_column("appointments", "booking_status")
