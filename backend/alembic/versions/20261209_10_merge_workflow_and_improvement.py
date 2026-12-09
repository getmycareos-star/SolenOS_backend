"""Merge the workflow baseline and controlled-improvement migration branches."""

revision = "20261209_10_merge_workflow_and_improvement"
down_revision = (
    "20261209_09_workflow_baseline_version",
    "20261209_06_merge_improvement_and_capacity",
)
branch_labels = None
depends_on = None


def upgrade():
    # Both parent branches own independent schema changes; this revision only
    # joins their history and intentionally performs no DDL.
    pass


def downgrade():
    # The merge revision owns no schema objects.
    pass
