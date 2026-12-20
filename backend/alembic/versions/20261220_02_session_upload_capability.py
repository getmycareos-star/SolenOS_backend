"""Add single-use, short-lived document upload capability storage.

Revision ID: 20261220_02_upload_capability
Revises: 20261220_01_cuaf_trigger_search_path
Create Date: 2026-12-20
"""
from alembic import op
import sqlalchemy as sa

revision = "20261220_02_upload_capability"
down_revision = "20261220_01_cuaf_trigger_search_path"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "anonymous_sessions",
        sa.Column("upload_capability_hash", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "anonymous_sessions",
        sa.Column("upload_capability_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "anonymous_sessions",
        sa.Column("upload_capability_consumed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_anonymous_sessions_upload_capability_hash",
        "anonymous_sessions",
        ["upload_capability_hash"],
        unique=True,
    )
    op.create_index(
        "ix_anonymous_sessions_upload_capability_expires_at",
        "anonymous_sessions",
        ["upload_capability_expires_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_anonymous_sessions_upload_capability_expires_at",
        table_name="anonymous_sessions",
    )
    op.drop_index(
        "ix_anonymous_sessions_upload_capability_hash",
        table_name="anonymous_sessions",
    )
    op.drop_column("anonymous_sessions", "upload_capability_consumed_at")
    op.drop_column("anonymous_sessions", "upload_capability_expires_at")
    op.drop_column("anonymous_sessions", "upload_capability_hash")
