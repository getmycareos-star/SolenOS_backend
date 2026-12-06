"""Merge the caregiver adaptation and coordination migration heads.

Revision ID: 20261206_08_merge_coordination_heads
Revises: 20261206_05_caregiver_adaptation, 20261206_07_open_loop_dependency_review
"""
revision = "20261206_08_merge_coordination_heads"
down_revision = (
    "20261206_05_caregiver_adaptation",
    "20261206_07_open_loop_dependency_review",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    # This revision joins two independently safe schema branches. Each parent
    # performs its own additive PostgreSQL migration before this merge point.
    pass


def downgrade() -> None:
    raise RuntimeError(
        "Refusing to split the coordinated schema history after the merge."
    )
