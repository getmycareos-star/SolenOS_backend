"""Add person-scoped appointment creation idempotency."""
from alembic import op
import sqlalchemy as sa

revision = "20261230_03_appointment_create_idempotency"
down_revision = "20261230_02_appointment_booking_contact"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Appointment creation idempotency migration requires PostgreSQL.")
    op.add_column("appointments", sa.Column("creation_idempotency_key", sa.String(length=128), nullable=True))
    op.add_column("appointments", sa.Column("creation_request_sha256", sa.String(length=64), nullable=True))
    op.create_check_constraint(
        "ck_appointments_creation_idempotency_pair",
        "appointments",
        "(creation_idempotency_key IS NULL AND creation_request_sha256 IS NULL) OR "
        "(creation_idempotency_key IS NOT NULL AND length(creation_idempotency_key) >= 16 "
        "AND creation_request_sha256 IS NOT NULL AND length(creation_request_sha256) = 64)",
    )
    op.create_unique_constraint(
        "uq_appointments_person_creation_idempotency",
        "appointments",
        ["person_id", "creation_idempotency_key"],
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Appointment creation idempotency migration requires PostgreSQL.")
    op.drop_constraint("uq_appointments_person_creation_idempotency", "appointments", type_="unique")
    op.drop_constraint("ck_appointments_creation_idempotency_pair", "appointments", type_="check")
    op.drop_column("appointments", "creation_request_sha256")
    op.drop_column("appointments", "creation_idempotency_key")
