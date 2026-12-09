"""Merge caregiver-capacity and learning-decision migration branches."""
revision = "20261209_05_merge_capacity_learning_heads"
down_revision = (
    "20261209_04_joint_time_allocation",
    "20261209_01_learning_decisions",
)
branch_labels = None
depends_on = None


def upgrade():
    # Both parent branches contain independent, already-applied schema changes.
    pass


def downgrade():
    # This merge revision owns no schema objects.
    pass
