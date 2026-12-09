"""Version caregiver workflow baselines against adaptation state."""

from alembic import op
import sqlalchemy as sa

revision = "20261209_09_workflow_baseline_version"
down_revision = "20261209_08_responsibility_intensity"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Caregiver workflow baseline versioning requires PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("caregiver_workflow_baselines"):
        raise RuntimeError("Caregiver workflow baseline table is required.")
    columns = {item["name"] for item in inspector.get_columns("caregiver_workflow_baselines")}
    if "adaptation_version" not in columns:
        op.add_column(
            "caregiver_workflow_baselines",
            sa.Column("adaptation_version", sa.Integer(), nullable=False, server_default="0"),
        )
    checks = {
        item["name"]
        for item in sa.inspect(bind).get_check_constraints("caregiver_workflow_baselines")
    }
    if "ck_caregiver_workflow_baseline_adaptation_version" not in checks:
        op.create_check_constraint(
            "ck_caregiver_workflow_baseline_adaptation_version",
            "caregiver_workflow_baselines",
            "adaptation_version >= 0",
        )


def downgrade():
    raise RuntimeError("Refusing to discard adaptation-version provenance from workflow baselines.")
