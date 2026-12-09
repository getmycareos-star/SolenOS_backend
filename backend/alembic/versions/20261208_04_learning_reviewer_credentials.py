"""Individually revocable credentials for learning reviewers."""
from alembic import op
import sqlalchemy as sa

revision = "20261208_04_learning_reviewers"
down_revision = "20261208_03_learning_population"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    table_name = "learning_reviewer_credentials"

    # The durable-schema baseline uses Base.metadata.create_all() on a fresh
    # database. Because this model is registered there, the table can already
    # exist before this feature migration is reached. Reconcile rather than
    # failing with DuplicateTable; never replace or truncate existing rows.
    if not inspector.has_table(table_name):
        op.create_table(
            table_name,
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
        inspector = sa.inspect(bind)

    required_columns = {
        "id", "reviewer_id", "token_hash", "role", "created_at",
        "expires_at", "revoked_at", "last_used_at",
    }
    actual_columns = {column["name"] for column in inspector.get_columns(table_name)}
    missing_columns = required_columns - actual_columns
    if missing_columns:
        raise RuntimeError(
            "Existing learning_reviewer_credentials table is incomplete; "
            f"missing columns: {sorted(missing_columns)}"
        )

    primary_key = inspector.get_pk_constraint(table_name).get("constrained_columns") or []
    if primary_key != ["id"]:
        raise RuntimeError(
            "Existing learning_reviewer_credentials table has an unexpected primary key; "
            f"expected ['id'], got {primary_key!r}"
        )

    unique_constraints = {
        constraint["name"]
        for constraint in inspector.get_unique_constraints(table_name)
    }
    if "uq_learning_reviewer_token_hash" not in unique_constraints:
        op.create_unique_constraint(
            "uq_learning_reviewer_token_hash",
            table_name,
            ["token_hash"],
        )

    check_constraints = {
        constraint["name"]
        for constraint in inspector.get_check_constraints(table_name)
    }
    if "ck_learning_reviewer_role" not in check_constraints:
        op.create_check_constraint(
            "ck_learning_reviewer_role",
            table_name,
            "role IN ('admin','reviewer','read_only')",
        )

    indexes = {index["name"] for index in inspector.get_indexes(table_name)}
    if "ix_learning_reviewer_active" not in indexes:
        op.create_index(
            "ix_learning_reviewer_active",
            table_name,
            ["reviewer_id", "revoked_at"],
        )


def downgrade():
    op.drop_index("ix_learning_reviewer_active", table_name="learning_reviewer_credentials")
    op.drop_table("learning_reviewer_credentials")
