"""Merge calendar intelligence and CUAF database-guard migration heads."""
revision = "20261212_03_merge_calendar_cuaf"
down_revision = (
    "20261212_02_calendar_notes",
    "20261212_01_cuaf_assertion_database_guard",
    "20261212_02_cuaf_context_verification",
)
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
