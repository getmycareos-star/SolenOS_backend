"""Store caregiver event-understanding notes encrypted at rest."""
from alembic import op
import sqlalchemy as sa

revision = "20261212_02_calendar_notes"
down_revision = "20261212_01_calendar_sync"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        raise RuntimeError("Calendar intelligence requires PostgreSQL.")
    op.add_column("external_calendar_events", sa.Column("caregiver_note_ciphertext", sa.Text(), nullable=True))


def downgrade():
    if op.get_bind().dialect.name != "postgresql":
        raise RuntimeError("Calendar intelligence requires PostgreSQL.")
    op.drop_column("external_calendar_events", "caregiver_note_ciphertext")
