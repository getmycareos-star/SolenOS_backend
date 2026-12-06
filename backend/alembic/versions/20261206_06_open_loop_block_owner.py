"""Track whether an Open Loop block is owned by dependency reconciliation.

Revision ID: 20261206_06_open_loop_block_owner
Revises: 20261206_05_responsibility_transfer_integrity
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261206_06_open_loop_block_owner"
down_revision = "20261206_05_responsibility_transfer_integrity"
branch_labels = None
depends_on = None

TABLE = "open_loop_records"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Open Loop dependency-state ownership requires PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table(TABLE):
        raise RuntimeError("open_loop_records is missing; refusing partial upgrade.")
    columns = {column["name"] for column in inspector.get_columns(TABLE)}
    if "dependency_blocked" not in columns:
        op.add_column(
            TABLE,
            sa.Column(
                "dependency_blocked",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
        )
    # Existing blocked records are deliberately left false. Their original
    # blocking reason cannot be reconstructed safely from status alone.


def downgrade() -> None:
    raise RuntimeError(
        "Refusing to discard explicit blocked-state ownership and risk reopening unrelated care matters."
    )
