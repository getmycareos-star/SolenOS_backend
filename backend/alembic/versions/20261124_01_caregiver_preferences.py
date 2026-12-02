"""Persist caregiver display and locale preferences.

Revision ID: 20261124_01_caregiver_preferences
Revises: 20261123_02_care_notification_active_source_index
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect, text

revision = "20261124_01_caregiver_preferences"
down_revision = "20261123_02_care_notification_active_source_index"
branch_labels = None
depends_on = None

COLUMNS = {
    "timezone_configured": sa.Column("timezone_configured", sa.Boolean(), nullable=False, server_default=sa.false()),
    "preferred_name": sa.Column("preferred_name", sa.String(80), nullable=True),
    "locale": sa.Column("locale", sa.String(16), nullable=True),
    "date_format": sa.Column("date_format", sa.String(24), nullable=True),
    "measurement_system": sa.Column("measurement_system", sa.String(24), nullable=True),
    "communication_style": sa.Column("communication_style", sa.String(24), nullable=True),
}


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    if not inspector.has_table("caregivers"):
        raise RuntimeError("Cannot add caregiver preferences: caregivers table is missing")

    existing = {column["name"] for column in inspector.get_columns("caregivers")}
    for name, column in COLUMNS.items():
        if name not in existing:
            op.add_column("caregivers", column)
            existing.add(name)

    # The canonical caregiver timezone is required by the preference backfill.
    # Fail explicitly rather than issue SQL against an incompatible schema.
    if "timezone" not in existing:
        raise RuntimeError(
            "Cannot backfill caregiver timezone preferences: caregivers.timezone is missing"
        )

    # A non-UTC legacy timezone was deliberately supplied in prior flows.
    # A legacy UTC default is not proof that the caregiver confirmed UTC.
    bind.execute(text(
        "UPDATE caregivers SET timezone_configured = TRUE "
        "WHERE timezone IS NOT NULL AND TRIM(timezone) <> '' AND timezone <> 'UTC'"
    ))

    if inspector.has_table("care_notification_preferences"):
        notification_columns = {
            column["name"]
            for column in inspect(bind).get_columns("care_notification_preferences")
        }
        required_notification_columns = {"person_id", "caregiver_id", "timezone_name"}
        if required_notification_columns.issubset(notification_columns):
            # Older notification settings were the only explicit caregiver
            # timezone control. Backfill a non-UTC saved value only when the
            # canonical caregiver timezone is still the untouched UTC default.
            bind.execute(text("""
                UPDATE caregivers
                SET timezone = (
                    SELECT preference.timezone_name
                    FROM care_notification_preferences AS preference
                    WHERE preference.person_id = caregivers.person_id
                      AND preference.caregiver_id = caregivers.id
                    LIMIT 1
                ),
                timezone_configured = TRUE
                WHERE timezone = 'UTC'
                  AND timezone_configured = FALSE
                  AND EXISTS (
                      SELECT 1 FROM care_notification_preferences AS preference
                      WHERE preference.person_id = caregivers.person_id
                        AND preference.caregiver_id = caregivers.id
                        AND preference.timezone_name IS NOT NULL
                        AND TRIM(preference.timezone_name) <> ''
                        AND preference.timezone_name <> 'UTC'
                  )
            """))

    # Some legacy profile tables predate the timezone mirror. Only reconcile
    # the mirror when every referenced column is present. Never infer or add
    # profile data as part of this caregiver-preferences migration.
    if inspector.has_table("caregiver_profiles"):
        profile_columns = {
            column["name"]
            for column in inspect(bind).get_columns("caregiver_profiles")
        }
        required_profile_columns = {"person_id", "session_caregiver_id", "timezone"}
        if required_profile_columns.issubset(profile_columns):
            bind.execute(text("""
                UPDATE caregiver_profiles
                SET timezone = (
                    SELECT caregiver.timezone
                    FROM caregivers AS caregiver
                    WHERE caregiver.id = caregiver_profiles.session_caregiver_id
                      AND caregiver.person_id = caregiver_profiles.person_id
                      AND caregiver.timezone_configured = TRUE
                    LIMIT 1
                )
                WHERE timezone = 'UTC'
                  AND EXISTS (
                      SELECT 1 FROM caregivers AS caregiver
                      WHERE caregiver.id = caregiver_profiles.session_caregiver_id
                        AND caregiver.person_id = caregiver_profiles.person_id
                        AND caregiver.timezone_configured = TRUE
                  )
            """))

    final = {column["name"] for column in inspect(bind).get_columns("caregivers")}
    missing = set(COLUMNS) - final
    if missing:
        raise RuntimeError(
            "Caregiver preference migration incomplete: " + ", ".join(sorted(missing))
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    if not inspector.has_table("caregivers"):
        return

    existing = {
        column["name"] for column in inspector.get_columns("caregivers")
    }
    # Only roll back when every preference column is empty or still contains
    # its migration default. This protects pre-existing preference data while
    # allowing the disposable PostgreSQL migration round-trip to downgrade.
    for name in COLUMNS:
        if name not in existing:
            continue
        predicate = (
            f"{name} IS TRUE"
            if name == "timezone_configured"
            else f"{name} IS NOT NULL"
        )
        has_saved_value = bind.execute(
            text(f"SELECT EXISTS (SELECT 1 FROM caregivers WHERE {predicate})")
        ).scalar()
        if has_saved_value:
            raise RuntimeError(
                "Refusing to downgrade caregiver preferences: "
                f"caregivers.{name} contains saved data. Preserve it with a "
                "verified backup or use a reviewed forward fix."
            )

    for name in reversed(tuple(COLUMNS)):
        if name in existing:
            op.drop_column("caregivers", name)
