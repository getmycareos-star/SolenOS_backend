"""Index active uncertainty assessments by their scoped lookup key.

Revision ID: 20261129_02_uncertainty_assessment_scope_index
Revises: 20261129_01_care_state_revisions
"""
from alembic import op
import sqlalchemy as sa

revision = "20261129_02_uncertainty_assessment_scope_index"
down_revision = "20261129_01_care_state_revisions"
branch_labels = None
depends_on = None

INDEX_NAME = "ix_uncertainty_assessments_active_scope"
INDEX_COLUMNS = ["person_id", "subject_type", "subject_id", "field", "is_active"]


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Uncertainty assessment scope index requires PostgreSQL.")

    inspector = sa.inspect(bind)
    if not inspector.has_table("uncertainty_assessments"):
        raise RuntimeError("uncertainty_assessments table is missing.")

    indexes = {item["name"]: item for item in inspector.get_indexes("uncertainty_assessments")}
    existing = indexes.get(INDEX_NAME)
    if existing:
        if existing.get("column_names") != INDEX_COLUMNS:
            raise RuntimeError(
                f"{INDEX_NAME} exists with unexpected columns: {existing.get('column_names')}"
            )
        return

    op.create_index(
        INDEX_NAME,
        "uncertainty_assessments",
        INDEX_COLUMNS,
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    indexes = {
        item["name"]
        for item in sa.inspect(bind).get_indexes("uncertainty_assessments")
    }
    if INDEX_NAME in indexes:
        op.drop_index(INDEX_NAME, table_name="uncertainty_assessments")
