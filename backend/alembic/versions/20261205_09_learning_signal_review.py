"""Add audited reviewer lifecycle fields to learning recurrence signals."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261205_09_learning_signal_review"
down_revision = "20261205_08_learning_signal_caregiver_scope"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Learning signal review requires PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table("learning_signals"):
        raise RuntimeError("Learning signals table is missing.")
    columns = {c["name"] for c in inspector.get_columns("learning_signals")}
    for name, column in (
        ("reviewer_id", sa.Column("reviewer_id", sa.String(120), nullable=True)),
        ("reviewed_at", sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True)),
        ("resolution_note", sa.Column("resolution_note", sa.Text(), nullable=True)),
    ):
        if name not in columns:
            op.add_column("learning_signals", column)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Learning signal review requires PostgreSQL.")
    columns = {c["name"] for c in inspect(bind).get_columns("learning_signals")}
    for name in ("resolution_note", "reviewed_at", "reviewer_id"):
        if name in columns:
            op.drop_column("learning_signals", name)
