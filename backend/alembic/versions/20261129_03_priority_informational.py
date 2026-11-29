"""Add the informational priority value to the PostgreSQL priority enum.

Revision ID: 20261129_03_priority_informational
Revises: 20261129_02_uncertainty_assessment_scope_index
"""
from alembic import op
import sqlalchemy as sa

revision = "20261129_03_priority_informational"
down_revision = "20261129_02_uncertainty_assessment_scope_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Priority enum reconciliation requires PostgreSQL.")

    enum_exists = bind.execute(sa.text(
        "SELECT EXISTS ("
        "SELECT 1 FROM pg_type t "
        "JOIN pg_namespace n ON n.oid = t.typnamespace "
        "WHERE t.typname = 'priority' AND n.nspname = current_schema()"
        ")"
    )).scalar()
    if not enum_exists:
        raise RuntimeError("PostgreSQL priority enum is missing.")

    value_exists = bind.execute(sa.text(
        "SELECT EXISTS ("
        "SELECT 1 FROM pg_type t "
        "JOIN pg_enum e ON e.enumtypid = t.oid "
        "JOIN pg_namespace n ON n.oid = t.typnamespace "
        "WHERE t.typname = 'priority' AND n.nspname = current_schema() "
        "AND e.enumlabel = 'informational'"
        ")"
    )).scalar()
    if not value_exists:
        op.execute("ALTER TYPE priority ADD VALUE 'informational'")


def downgrade() -> None:
    # PostgreSQL enum values are intentionally retained on downgrade because
    # removing a value safely requires rewriting every dependent column.
    return
