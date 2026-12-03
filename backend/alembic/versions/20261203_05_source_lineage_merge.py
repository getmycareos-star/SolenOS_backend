"""Merge significance source snapshots and longitudinal source fingerprints.

Revision ID: 20261203_05_source_lineage_merge
Revises: 20261203_04_change_source_fingerprint, 20261203_04_significance_snapshot
"""
revision = "20261203_05_source_lineage_merge"
down_revision = (
    "20261203_04_change_source_fingerprint",
    "20261203_04_significance_snapshot",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Both parent revisions add independent nullable metadata columns.
    # This merge reconciles the migration graph without altering stored data.
    pass


def downgrade() -> None:
    raise RuntimeError(
        "Refusing to split the source-lineage migration history."
    )
