"""Add durable Care Profile Layer state and independent adaptation counters.

Revision ID: 20261206_09_caregiver_adaptation_profile_state
Revises: 20261206_08_merge_coordination_heads
"""
from alembic import op
import sqlalchemy as sa


revision = "20261206_09_caregiver_adaptation_profile_state"
down_revision = "20261206_08_merge_coordination_heads"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("caregiver_adaptation_profiles"):
        raise RuntimeError("Caregiver adaptation profile table must exist before profile-state extension.")

    columns = {item["name"] for item in sa.inspect(bind).get_columns("caregiver_adaptation_profiles")}
    if "care_profile_state" not in columns:
        op.add_column("caregiver_adaptation_profiles", sa.Column("care_profile_state", sa.JSON(), nullable=True))
    if "care_profile_version" not in columns:
        op.add_column(
            "caregiver_adaptation_profiles",
            sa.Column("care_profile_version", sa.Integer(), nullable=False, server_default="0"),
        )
    if "revision_version" not in columns:
        op.add_column(
            "caregiver_adaptation_profiles",
            sa.Column("revision_version", sa.Integer(), nullable=False, server_default="0"),
        )
        # Existing preference revisions already used the profile version. Seed
        # the global revision counter from that immutable history before new
        # care-profile revisions begin.
        op.execute(sa.text("""
            UPDATE caregiver_adaptation_profiles AS profile
            SET revision_version = COALESCE(
                (
                    SELECT MAX(revision.version)
                    FROM caregiver_adaptation_revisions AS revision
                    WHERE revision.person_id = profile.person_id
                      AND revision.caregiver_id = profile.caregiver_id
                ),
                profile.version,
                0
            )
        """))

    op.execute(sa.text("""
        UPDATE caregiver_adaptation_profiles AS profile
        SET revision_version = GREATEST(
            profile.revision_version,
            COALESCE(
                (
                    SELECT MAX(revision.version)
                    FROM caregiver_adaptation_revisions AS revision
                    WHERE revision.person_id = profile.person_id
                      AND revision.caregiver_id = profile.caregiver_id
                ),
                profile.version,
                0
            )
        )
    """))
    op.execute(sa.text("""
        UPDATE caregiver_adaptation_profiles
        SET care_profile_version = 1
        WHERE care_profile_state IS NOT NULL AND care_profile_version = 0
    """))

    check_names = {
        item["name"] for item in sa.inspect(bind).get_check_constraints("caregiver_adaptation_profiles")
    }
    if "ck_caregiver_adaptation_care_profile_version" not in check_names:
        op.create_check_constraint(
            "ck_caregiver_adaptation_care_profile_version",
            "caregiver_adaptation_profiles",
            "care_profile_version >= 0",
        )
    if "ck_caregiver_adaptation_revision_counter" not in check_names:
        op.create_check_constraint(
            "ck_caregiver_adaptation_revision_counter",
            "caregiver_adaptation_profiles",
            "revision_version >= 0",
        )

    revision_checks = {
        item["name"]: item["sqltext"]
        for item in sa.inspect(bind).get_check_constraints("caregiver_adaptation_revisions")
    }
    source_check = revision_checks.get("ck_caregiver_adaptation_revision_source", "")
    if "care_profile_update" not in source_check:
        if "ck_caregiver_adaptation_revision_source" in revision_checks:
            op.drop_constraint(
                "ck_caregiver_adaptation_revision_source",
                "caregiver_adaptation_revisions",
                type_="check",
            )
        op.create_check_constraint(
            "ck_caregiver_adaptation_revision_source",
            "caregiver_adaptation_revisions",
            "change_source IN ('explicit_preference', 'care_profile_update', 'restore')",
        )


def downgrade() -> None:
    raise RuntimeError(
        "Refusing to remove durable caregiver profile state or adaptation history."
    )
