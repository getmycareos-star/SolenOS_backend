"""Persist exact input snapshots for care significance assessments.

Revision ID: 20261203_04_significance_snapshot
Revises: 20261203_03_hist_sig_merge
"""
from alembic import op
import sqlalchemy as sa

revision = "20261203_04_significance_snapshot"
down_revision = "20261203_03_hist_sig_merge"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "significance_assessments",
        sa.Column("source_snapshot", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("significance_assessments", "source_snapshot")
