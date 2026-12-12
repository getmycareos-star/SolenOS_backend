"""Bind daily intelligence projections to the exact care-source revisions used."""
from alembic import op
import sqlalchemy as sa

revision = "20261212_10_daily_intelligence_source_revision_vector"
down_revision = "20261212_09_care_dependency_reassessments"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Daily intelligence source revision vectors require PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("daily_intelligence"):
        raise RuntimeError("Cannot bind daily intelligence source revisions: daily_intelligence is missing")
    columns = {item["name"] for item in inspector.get_columns("daily_intelligence")}
    if "source_revision_vector" not in columns:
        op.add_column(
            "daily_intelligence",
            sa.Column(
                "source_revision_vector",
                sa.JSON(),
                nullable=False,
                server_default=sa.text("'[]'::jsonb"),
            ),
        )
    columns = {item["name"] for item in sa.inspect(bind).get_columns("daily_intelligence")}
    if "source_revision_vector" not in columns:
        raise RuntimeError("daily_intelligence.source_revision_vector was not created")


def downgrade() -> None:
    # Preserve source lineage; downgrade must not erase projection provenance.
    return
