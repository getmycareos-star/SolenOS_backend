"""Add explicit caregiver allocation for joint responsibility time.

Revision ID: 20261209_03_jwa
Revises: 20261209_01_capacity_dismissal, 20261209_02_cac
"""
from alembic import op
import sqlalchemy as sa

revision = "20261209_03_jwa"
down_revision = ("20261209_01_capacity_dismissal", "20261209_02_cac")
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Joint caregiver workload allocation requires PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("caregiver_responsibility_time_estimates"):
        raise RuntimeError("Joint workload allocation requires caregiver responsibility time estimates.")
    columns = {column["name"] for column in inspector.get_columns("caregiver_responsibility_time_estimates")}
    if "allocation_percent" not in columns:
        op.add_column(
            "caregiver_responsibility_time_estimates",
            sa.Column("allocation_percent", sa.Numeric(5, 2), nullable=True),
        )
    op.create_check_constraint(
        "ck_caregiver_resp_time_allocation_percent",
        "caregiver_responsibility_time_estimates",
        "allocation_percent IS NULL OR allocation_percent BETWEEN 0 AND 100",
    )
    op.create_check_constraint(
        "ck_caregiver_resp_time_withdrawal_allocation",
        "caregiver_responsibility_time_estimates",
        "report_action = 'report' OR allocation_percent IS NULL",
    )


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Joint caregiver workload allocation requires PostgreSQL.")
    op.drop_constraint(
        "ck_caregiver_resp_time_withdrawal_allocation",
        "caregiver_responsibility_time_estimates",
        type_="check",
    )
    op.drop_constraint(
        "ck_caregiver_resp_time_allocation_percent",
        "caregiver_responsibility_time_estimates",
        type_="check",
    )
    op.drop_column("caregiver_responsibility_time_estimates", "allocation_percent")
