"""Store caregiver event-understanding notes encrypted at rest."""
from alembic import op
import sqlalchemy as sa

revision = "20261212_02_calendar_notes"
down_revision = "20261212_01_calendar_sync"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Calendar intelligence requires PostgreSQL.")
    columns = {item["name"] for item in sa.inspect(bind).get_columns("external_calendar_events")}
    if "caregiver_note_ciphertext" not in columns:
        op.add_column(
            "external_calendar_events",
            sa.Column("caregiver_note_ciphertext", sa.Text(), nullable=True),
        )


def downgrade():
    # The durable-schema baseline may have created this ORM column before
    # this feature revision. Preserve ownership-ambiguous schema and data.
    pass
