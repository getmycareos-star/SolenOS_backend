"""Persist fingerprints of every source family used by longitudinal changes.

Revision ID: 20261203_04_change_source_fingerprint
Revises: 20261203_03_hist_sig_merge
"""
from alembic import op
import sqlalchemy as sa

revision = "20261203_04_change_source_fingerprint"
down_revision = "20261203_03_hist_sig_merge"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Longitudinal source snapshot fingerprints require PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("changes"):
        raise RuntimeError("Required changes table is missing.")
    columns = {column["name"] for column in inspector.get_columns("changes")}
    if "source_snapshot_fingerprint" not in columns:
        op.add_column(
            "changes",
            sa.Column("source_snapshot_fingerprint", sa.String(length=64), nullable=True),
        )


def downgrade() -> None:
    raise RuntimeError("Refusing to remove longitudinal source snapshot fingerprints.")
