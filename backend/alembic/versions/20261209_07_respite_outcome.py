"""Persist explicit respite non-delivery outcomes."""

from alembic import op
import sqlalchemy as sa

revision = "20261209_07_respite_outcome"
down_revision = "20261209_06_respite_handoff"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Respite outcome history requires PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("caregiver_handoffs"):
        raise RuntimeError("Caregiver handoffs table is required.")
    columns = {item["name"] for item in inspector.get_columns("caregiver_handoffs")}
    additions = {
        "failure_reason": sa.Column("failure_reason", sa.Text(), nullable=True),
        "failed_by_caregiver_id": sa.Column("failed_by_caregiver_id", sa.String(), nullable=True),
        "failed_at": sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True),
    }
    for name, column in additions.items():
        if name not in columns:
            op.add_column("caregiver_handoffs", column)
    foreign_keys = {
        item["name"] for item in sa.inspect(bind).get_foreign_keys("caregiver_handoffs")
    }
    if "fk_caregiver_handoffs_failed_by_profile" not in foreign_keys:
        op.create_foreign_key(
            "fk_caregiver_handoffs_failed_by_profile",
            "caregiver_handoffs", "caregiver_profiles",
            ["failed_by_caregiver_id"], ["id"], ondelete="SET NULL",
        )


def downgrade():
    raise RuntimeError("Refusing to remove caregiver respite outcome history.")
