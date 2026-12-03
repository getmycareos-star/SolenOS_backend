"""Preserve timezone context for source-grounded observations.
Revision ID: 20261203_02_obs_tz
Revises: 20261203_01_care_sig_review
"""
from alembic import op
import sqlalchemy as sa

revision = "20261203_02_obs_tz"
down_revision = "20261203_01_care_sig_review"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Observation timezone provenance requires PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("evidence_observations"):
        raise RuntimeError("Required evidence_observations table is missing.")
    columns = {column["name"] for column in inspector.get_columns("evidence_observations")}
    if "occurred_at_timezone" not in columns:
        op.add_column(
            "evidence_observations",
            sa.Column("occurred_at_timezone", sa.String(length=80), nullable=True),
        )


def downgrade() -> None:
    raise RuntimeError("Refusing to discard historical observation timezone provenance.")
