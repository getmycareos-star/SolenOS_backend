"""Index the bounded pending care-continuity recovery queue."""

from alembic import op
import sqlalchemy as sa

revision = "20261216_02_care_recovery_index"
down_revision = "20261216_01_dependency_reassessment_trace"
branch_labels = None
depends_on = None

INDEX_NAME = "ix_care_continuity_pending_recovery"
TABLE_NAME = "care_continuity_execution_receipts"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Care-continuity recovery indexing requires PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table(TABLE_NAME):
        raise RuntimeError(f"{TABLE_NAME} is missing")
    indexes = {item["name"] for item in inspector.get_indexes(TABLE_NAME)}
    if INDEX_NAME not in indexes:
        op.create_index(
            INDEX_NAME,
            TABLE_NAME,
            ["person_id", "workflow", "status", "created_at", "id"],
        )
    verified = {item["name"] for item in sa.inspect(bind).get_indexes(TABLE_NAME)}
    if INDEX_NAME not in verified:
        raise RuntimeError(f"Required recovery index {INDEX_NAME} was not created")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    inspector = sa.inspect(bind)
    if inspector.has_table(TABLE_NAME):
        indexes = {item["name"] for item in inspector.get_indexes(TABLE_NAME)}
        if INDEX_NAME in indexes:
            op.drop_index(INDEX_NAME, table_name=TABLE_NAME)
