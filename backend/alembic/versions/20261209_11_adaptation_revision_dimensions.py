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
    # Reconstruct the two independent version counters from the immutable
    # revision sequence. The first persisted revision creates version 1;
    # subsequent explicit-preference/restore revisions increment only the
    # preference counter, while care-profile revisions increment only that
    # separate counter.
    bind.execute(sa.text("""
        WITH ordered AS (
            SELECT
                id,
                change_source,
                row_number() OVER (
                    PARTITION BY person_id, caregiver_id
                    ORDER BY version, created_at, id
                ) AS sequence_number,
                sum(CASE WHEN change_source IN ('explicit_preference', 'restore') THEN 1 ELSE 0 END)
                    OVER (
                        PARTITION BY person_id, caregiver_id
                        ORDER BY version, created_at, id
                        ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
                    ) AS preference_changes,
                sum(CASE WHEN change_source = 'care_profile_update' THEN 1 ELSE 0 END)
                    OVER (
                        PARTITION BY person_id, caregiver_id
                        ORDER BY version, created_at, id
                        ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
                    ) AS care_profile_changes,
                first_value(change_source) OVER (
                    PARTITION BY person_id, caregiver_id
                    ORDER BY version, created_at, id
                ) AS first_change_source
            FROM caregiver_adaptation_revisions
        )
        UPDATE caregiver_adaptation_revisions AS target
        SET
            preference_version = GREATEST(
                1,
                ordered.preference_changes
                - CASE WHEN ordered.first_change_source IN ('explicit_preference', 'restore') THEN 1 ELSE 0 END
            ),
            care_profile_version = ordered.care_profile_changes
        FROM ordered
        WHERE target.id = ordered.id
    """))
    # Older duration baselines predate explicit version capture. Bind each to
    # the latest reconstructed preference version at its own recorded time.
    bind.execute(sa.text("""
        UPDATE caregiver_workflow_baselines AS baseline
        SET adaptation_version = COALESCE((
            SELECT revision.preference_version
            FROM caregiver_adaptation_revisions AS revision
            WHERE revision.person_id = baseline.person_id
              AND revision.caregiver_id = baseline.caregiver_id
              AND revision.created_at <= baseline.recorded_at
            ORDER BY revision.created_at DESC, revision.version DESC
            LIMIT 1
        ), CASE WHEN EXISTS (
            SELECT 1
            FROM caregiver_adaptation_profiles AS profile
            WHERE profile.person_id = baseline.person_id
              AND profile.caregiver_id = baseline.caregiver_id
              AND profile.version = 1
              AND profile.created_at <= baseline.recorded_at
        ) THEN 1 ELSE 0 END)
    """))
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
