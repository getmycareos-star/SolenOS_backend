"""Persist prerequisite version vectors on immutable claim assessments."""

from alembic import op
import sqlalchemy as sa

revision = "20261209_12_claim_dependency_snapshot"
down_revision = "20261209_11_adaptation_revision_dimensions"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Claim dependency snapshots require PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("evidence_claim_assessments"):
        raise RuntimeError("Evidence claim assessments table is required.")
    columns = {item["name"] for item in inspector.get_columns("evidence_claim_assessments")}
    if "dependency_snapshot" not in columns:
        op.add_column(
            "evidence_claim_assessments",
            sa.Column("dependency_snapshot", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
        )


def downgrade():
    raise RuntimeError("Refusing to discard immutable claim dependency review provenance.")
