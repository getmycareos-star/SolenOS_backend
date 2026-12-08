"""Merge the learning-maintenance and signal-review evidence guard migration heads."""

revision = "20261208_02_merge_learn_maint"
down_revision = (
    "20261208_01_learn_maint",
    "20261208_01_sig_review_evidence_guard",
)
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
