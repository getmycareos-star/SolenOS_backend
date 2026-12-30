"""Persist caregiver-supplied provider contact and booking instructions."""
from alembic import op
import sqlalchemy as sa

revision = "20261230_02_appointment_booking_contact"
down_revision = "20261230_01_appointment_booking_integrity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Appointment booking contact migration requires PostgreSQL.")
    op.add_column("appointments", sa.Column("booking_contact", sa.Text(), nullable=True))
    op.add_column("appointments", sa.Column("booking_instructions", sa.Text(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Appointment booking contact migration requires PostgreSQL.")
    op.drop_column("appointments", "booking_instructions")
    op.drop_column("appointments", "booking_contact")
