"""Require review when a prerequisite changes after dependent work was closed.

Revision ID: 20261206_07_open_loop_dependency_review
Revises: 20261206_06_open_loop_block_owner
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261206_07_open_loop_dependency_review"
down_revision = "20261206_06_open_loop_block_owner"
branch_labels = None
depends_on = None

TABLE = "open_loop_records"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Open Loop dependency review requires PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table(TABLE):
        raise RuntimeError("open_loop_records is missing; refusing partial upgrade.")
    columns = {column["name"] for column in inspector.get_columns(TABLE)}
    if "dependency_review_required" not in columns:
        op.add_column(
            TABLE,
            sa.Column(
                "dependency_review_required",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
        )
    # Historical closed records are not reopened or retroactively flagged.
    # Only future prerequisite changes can establish this review requirement.


def downgrade() -> None:
    raise RuntimeError(
        "Refusing to discard dependency review state from completed care matters."
    )
