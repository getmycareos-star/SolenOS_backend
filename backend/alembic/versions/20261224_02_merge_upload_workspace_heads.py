"""Merge the independent upload-capability and workspace-activity migration branches.

This revision intentionally performs no schema mutation. Both parent revisions
remain applied exactly once; this merge restores a single Alembic head so new
migrations and production upgrades have one unambiguous target.
"""
revision = "20261224_02_merge_upload_workspace_heads"
down_revision = (
    "20261220_02_upload_capability",
    "20261224_01_workspace_activity",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
