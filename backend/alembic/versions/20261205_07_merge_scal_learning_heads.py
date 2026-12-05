"""Merge the SCAL audit hardening and learning verification migration heads.

Both branches are intentional: SCAL adds the append-only authorization
TRUNCATE guard, while the learning branch adds its independent verification
schema. This merge revision joins the two chains without changing data.
"""
revision = "20261205_07_merge_scal_learning_heads"
down_revision = (
    "20261205_03_scal_truncate_guard",
    "20261205_06_learning_verify",
)
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
