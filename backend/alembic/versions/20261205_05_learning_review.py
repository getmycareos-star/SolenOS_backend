"""Add k-anonymous learning aggregates and governed improvement lifecycle."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261205_05_learning_review"
down_revision = "20261205_04_scal_audit_truncate_guard"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Continuous learning governance requires PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table("product_feedback"):
        raise RuntimeError("Product feedback table is missing.")
    feedback_columns = {c["name"] for c in inspector.get_columns("product_feedback")}
    for name, column in (
        ("resolution_note", sa.Column("resolution_note", sa.Text(), nullable=True)),
        ("reviewer_id", sa.Column("reviewer_id", sa.String(120), nullable=True)),
        ("reviewed_at", sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True)),
    ):
        if name not in feedback_columns:
            op.add_column("product_feedback", column)

    if not inspector.has_table("learning_aggregates"):
        op.create_table(
            "learning_aggregates",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("workflow", sa.String(48), nullable=False),
            sa.Column("event_name", sa.String(64), nullable=False),
            sa.Column("event_count", sa.Integer(), nullable=False),
            sa.Column("distinct_people", sa.Integer(), nullable=False),
            sa.Column("minimum_subject_threshold", sa.Integer(), nullable=False, server_default="5"),
            sa.Column("fingerprint", sa.String(64), nullable=False),
            sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
            sa.Column("window_end", sa.DateTime(timezone=True), nullable=False),
            sa.Column("status", sa.String(24), nullable=False, server_default="needs_review"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("fingerprint", name="uq_learning_aggregate_fingerprint"),
        )
    if not inspector.has_table("learning_improvements"):
        op.create_table(
            "learning_improvements",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("aggregate_id", sa.String(36), sa.ForeignKey("learning_aggregates.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("title", sa.String(180), nullable=False),
            sa.Column("hypothesis", sa.Text(), nullable=False),
            sa.Column("status", sa.String(24), nullable=False, server_default="proposed"),
            sa.Column("success_criteria", sa.JSON(), nullable=False),
            sa.Column("baseline_metrics", sa.JSON(), nullable=False),
            sa.Column("result_metrics", sa.JSON(), nullable=False),
            sa.Column("reviewer_id", sa.String(120), nullable=False),
            sa.Column("verification_note", sa.Text()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("verified_at", sa.DateTime(timezone=True)),
        )
    for name, table, columns in (
        ("ix_learning_aggregates_window", "learning_aggregates", ["window_end"]),
        ("ix_learning_improvements_status", "learning_improvements", ["status"]),
        ("ix_learning_improvements_aggregate", "learning_improvements", ["aggregate_id"]),
    ):
        existing = {x["name"] for x in inspect(bind).get_indexes(table)}
        if name not in existing:
            op.create_index(name, table, columns)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Continuous learning governance requires PostgreSQL.")
    inspector = inspect(bind)
    if inspector.has_table("learning_improvements"):
        op.drop_table("learning_improvements")
    if inspector.has_table("learning_aggregates"):
        op.drop_table("learning_aggregates")
    if inspector.has_table("product_feedback"):
        columns = {c["name"] for c in inspect(bind).get_columns("product_feedback")}
        for name in ("reviewed_at", "reviewer_id", "resolution_note"):
            if name in columns:
                op.drop_column("product_feedback", name)
