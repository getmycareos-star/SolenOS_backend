"""Individually revocable credentials for learning reviewers."""
from alembic import op
import sqlalchemy as sa

revision = "20261208_04_learning_reviewers"
down_revision = "20261208_03_learning_population"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "learning_reviewer_credentials",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("reviewer_id", sa.String(length=120), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("role", sa.String(length=24), nullable=False, server_default="reviewer"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("token_hash", name="uq_learning_reviewer_token_hash"),
        sa.CheckConstraint("role IN ('admin','reviewer','read_only')", name="ck_learning_reviewer_role"),
    )
    op.create_index(
        "ix_learning_reviewer_active",
        "learning_reviewer_credentials",
        ["reviewer_id", "revoked_at"],
    )


def downgrade():
    op.drop_index("ix_learning_reviewer_active", table_name="learning_reviewer_credentials")
    op.drop_table("learning_reviewer_credentials")
