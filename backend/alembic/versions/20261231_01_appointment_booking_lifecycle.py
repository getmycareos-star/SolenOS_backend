"""Persist explicit appointment booking lifecycle separately from attendance status."""
from alembic import op
import sqlalchemy as sa

revision = "20261231_01_appointment_booking_lifecycle"
down_revision = "20261228_02_appointment_revision_ledger"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Appointment booking lifecycle requires PostgreSQL.")
    columns = {item["name"] for item in sa.inspect(bind).get_columns("appointments")}
    if "booking_status" not in columns:
        op.add_column("appointments", sa.Column(
            "booking_status", sa.String(length=32), nullable=False,
            server_default="unverified_legacy",
        ))
    if "booking_confirmation_evidence_id" not in columns:
        op.add_column("appointments", sa.Column(
            "booking_confirmation_evidence_id", sa.String(length=36),
            sa.ForeignKey("evidence.id"), nullable=True,
        ))
    if "booking_status_reason" not in columns:
        op.add_column("appointments", sa.Column("booking_status_reason", sa.Text(), nullable=True))
    if "booking_status_changed_at" not in columns:
        op.add_column("appointments", sa.Column(
            "booking_status_changed_at", sa.DateTime(timezone=True), nullable=True,
        ))
    op.execute("""
        UPDATE appointments
        SET booking_status = 'unverified_legacy'
        WHERE booking_status IS NULL OR booking_status = ''
    """)
    checks = {item["name"] for item in sa.inspect(bind).get_check_constraints("appointments")}
    if "ck_appointments_booking_status" not in checks:
        op.create_check_constraint(
            "ck_appointments_booking_status",
            "appointments",
            "booking_status IN ('unverified_legacy','not_booked','booking_requested','confirmed','cancelled','rescheduled')",
        )


def downgrade() -> None:
    bind = op.get_bind()
    checks = {item["name"] for item in sa.inspect(bind).get_check_constraints("appointments")}
    if "ck_appointments_booking_status" in checks:
        op.drop_constraint("ck_appointments_booking_status", "appointments", type_="check")
    op.drop_column("appointments", "booking_status_changed_at")
    op.drop_column("appointments", "booking_status_reason")
    op.drop_column("appointments", "booking_confirmation_evidence_id")
    op.drop_column("appointments", "booking_status")
