"""Merge historical observation timezone and care significance migration heads.

Revision ID: 20261203_03_hist_sig_merge
Revises: 20261203_02_obs_tz, 20261203_02_significance_lineage
"""
revision = "20261203_03_hist_sig_merge"
down_revision = ("20261203_02_obs_tz", "20261203_02_significance_lineage")
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Merge-only revision: both parent migrations have already applied their
    # independent, additive schema changes.
    pass


def downgrade() -> None:
    raise RuntimeError("Refusing to split the merged Alembic history heads.")
