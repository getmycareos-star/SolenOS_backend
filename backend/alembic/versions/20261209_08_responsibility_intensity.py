"""Add qualitative caregiver-reported responsibility intensity."""

from alembic import op
import sqlalchemy as sa

revision = "20261209_08_responsibility_intensity"
down_revision = "20261209_07_respite_outcome"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Responsibility intensity history requires PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("caregiver_responsibility_time_estimates"):
        raise RuntimeError("Responsibility time estimates table is required.")
    columns = {
        item["name"]
        for item in inspector.get_columns("caregiver_responsibility_time_estimates")
    }
    if "intensity_level" not in columns:
        op.add_column(
            "caregiver_responsibility_time_estimates",
            sa.Column("intensity_level", sa.String(length=16), nullable=True),
        )
    checks = {
        item["name"]
        for item in sa.inspect(bind).get_check_constraints(
            "caregiver_responsibility_time_estimates"
        )
    }
    if "ck_caregiver_resp_time_intensity" not in checks:
        op.create_check_constraint(
            "ck_caregiver_resp_time_intensity",
            "caregiver_responsibility_time_estimates",
            "intensity_level IS NULL OR intensity_level IN ('low','moderate','high','very_high')",
        )


def downgrade():
    raise RuntimeError("Refusing to remove caregiver-reported workload intensity history.")
