"""Merge the calendar and CUAF migration branch tips.

Only terminal branch revisions belong in down_revision. Listing ancestors
alongside their descendants makes Alembic attempt to remove the same version
head twice during the merge transition.
"""
revision = "20261212_03_merge_calendar_cuaf"
down_revision = (
    "20261212_02_calendar_notes",
    "20261212_02_cuaf_context_verification",
)
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
