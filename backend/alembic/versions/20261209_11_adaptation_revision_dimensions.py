"""Persist explicit preference and care-profile versions per adaptation revision."""

from alembic import op
import sqlalchemy as sa

revision = "20261209_11_adaptation_revision_dimensions"
down_revision = "20261209_10_merge_workflow_and_improvement"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Adaptation revision dimensions require PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("caregiver_adaptation_revisions"):
        raise RuntimeError("Caregiver adaptation revision history is required.")
    columns = {
        item["name"]
        for item in inspector.get_columns("caregiver_adaptation_revisions")
    }
    if "preference_version" not in columns:
        op.add_column(
            "caregiver_adaptation_revisions",
            sa.Column("preference_version", sa.Integer(), nullable=False, server_default="0"),
        )
    if "care_profile_version" not in columns:
        op.add_column(
            "caregiver_adaptation_revisions",
            sa.Column("care_profile_version", sa.Integer(), nullable=False, server_default="0"),
        )
    checks = {
        item["name"]
        for item in sa.inspect(bind).get_check_constraints("caregiver_adaptation_revisions")
    }
    if "ck_caregiver_adaptation_revision_preference_version" not in checks:
        op.create_check_constraint(
            "ck_caregiver_adaptation_revision_preference_version",
            "caregiver_adaptation_revisions",
            "preference_version >= 0",
        )
    if "ck_caregiver_adaptation_revision_care_profile_version" not in checks:
        op.create_check_constraint(
            "ck_caregiver_adaptation_revision_care_profile_version",
            "caregiver_adaptation_revisions",
            "care_profile_version >= 0",
        )


def downgrade():
    raise RuntimeError("Refusing to discard adaptation version provenance from immutable revision history.")
