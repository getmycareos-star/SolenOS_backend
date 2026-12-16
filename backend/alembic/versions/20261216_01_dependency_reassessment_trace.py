"""Persist request and correction revision lineage on dependent invalidations."""
from alembic import op
import sqlalchemy as sa

revision = "20261216_01_dependency_reassessment_trace"
down_revision = "20261212_11_quality_engine_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Correction dependency trace requires PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("care_dependency_reassessments"):
        raise RuntimeError("care_dependency_reassessments is missing")
    columns = {item["name"] for item in inspector.get_columns("care_dependency_reassessments")}
    if "request_id" not in columns:
        op.add_column(
            "care_dependency_reassessments",
            sa.Column("request_id", sa.String(64), nullable=True),
        )
    columns = {item["name"] for item in sa.inspect(bind).get_columns("care_dependency_reassessments")}
    if "correction_revision_sha256" not in columns:
        op.add_column(
            "care_dependency_reassessments",
            sa.Column("correction_revision_sha256", sa.String(64), nullable=True),
        )
    columns = {item["name"] for item in sa.inspect(bind).get_columns("care_dependency_reassessments")}
    missing = {"request_id", "correction_revision_sha256"} - columns
    if missing:
        raise RuntimeError("care_dependency_reassessments trace columns missing: " + ", ".join(sorted(missing)))


def downgrade() -> None:
    # Preserve append-only correction lineage; do not erase trace evidence.
    return
