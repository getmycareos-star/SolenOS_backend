"""Create durable, caregiver-scoped adaptation state and event history.

Revision ID: 20261206_05_caregiver_adaptation
Revises: 20261206_04_coverage_corr

Adaptation state is separate from care facts. This migration adds no LCR writes.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261206_05_caregiver_adaptation"
down_revision = "20261206_04_coverage_corr"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Caregiver adaptation persistence requires PostgreSQL.")
    inspector = sa.inspect(bind)
    required = {"persons", "caregivers"}
    missing = required - set(inspector.get_table_names())
    if missing:
        raise RuntimeError("Caregiver adaptation requires existing identity tables: " + ", ".join(sorted(missing)))
    if not inspector.has_table("caregiver_adaptation_profiles"):
        op.create_table(
            "caregiver_adaptation_profiles",
            sa.Column("id", sa.String(36), primary_key=True, nullable=False),
            sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("care_profile_version", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("revision_version", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("preferences", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
            sa.Column("capacity_state", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
            sa.Column("adaptation_state", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
            sa.Column("care_profile_state", sa.JSON(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("person_id", "caregiver_id", name="uq_caregiver_adaptation_actor"),
            sa.CheckConstraint("version >= 1", name="ck_caregiver_adaptation_profile_version"),
            sa.CheckConstraint("care_profile_version >= 0", name="ck_caregiver_adaptation_care_profile_version"),
            sa.CheckConstraint("revision_version >= 0", name="ck_caregiver_adaptation_revision_counter"),
        )
    if not inspector.has_table("caregiver_adaptation_events"):
        op.create_table(
            "caregiver_adaptation_events",
            sa.Column("id", sa.String(36), primary_key=True, nullable=False),
            sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("event_type", sa.String(48), nullable=False),
            sa.Column("source", sa.String(32), nullable=False),
            sa.Column("event_data", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
            sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("event_type IN ('capacity_check_in', 'burden_source_reported', 'support_changed', 'responsibility_changed', 'adaptation_feedback', 'recovery_reported', 'profile_corrected')", name="ck_caregiver_adaptation_event_type"),
            sa.CheckConstraint("source = 'caregiver_report'", name="ck_caregiver_adaptation_event_source"),
        )
    if inspector.has_table("caregiver_adaptation_profiles"):
        profile_columns = {item["name"] for item in sa.inspect(bind).get_columns("caregiver_adaptation_profiles")}
        if "care_profile_state" not in profile_columns:
            op.add_column("caregiver_adaptation_profiles", sa.Column("care_profile_state", sa.JSON(), nullable=True))
        if "care_profile_version" not in profile_columns:
            op.add_column("caregiver_adaptation_profiles", sa.Column("care_profile_version", sa.Integer(), nullable=False, server_default="0"))
        if "revision_version" not in profile_columns:
            op.add_column("caregiver_adaptation_profiles", sa.Column("revision_version", sa.Integer(), nullable=False, server_default="0"))
    if not inspector.has_table("caregiver_adaptation_revisions"):
        op.create_table(
            "caregiver_adaptation_revisions",
            sa.Column("id", sa.String(36), primary_key=True, nullable=False),
            sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("snapshot", sa.JSON(), nullable=False),
            sa.Column("change_source", sa.String(32), nullable=False, server_default="explicit_preference"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("person_id", "caregiver_id", "version", name="uq_caregiver_adaptation_revision_version"),
            sa.CheckConstraint("version >= 1", name="ck_caregiver_adaptation_revision_version"),
            sa.CheckConstraint("change_source IN ('explicit_preference', 'care_profile_update', 'restore')", name="ck_caregiver_adaptation_revision_source"),
        )

    # Defense in depth: enforce both care-record and caregiver ownership in
    # PostgreSQL. The API still performs grant/permission checks; RLS is not a
    # substitute for the application authorization boundary.
    for table in ("caregiver_adaptation_profiles", "caregiver_adaptation_events", "caregiver_adaptation_revisions"):
        bind.execute(sa.text(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY"))
        bind.execute(sa.text(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"))
        policy = table + "_scope_policy"
        bind.execute(sa.text(f"DROP POLICY IF EXISTS {policy} ON {table}"))
        bind.execute(sa.text(f"""
            CREATE POLICY {policy} ON {table}
            USING (
                person_id = NULLIF(current_setting('app.current_person_id', true), '')
                AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
            )
            WITH CHECK (
                person_id = NULLIF(current_setting('app.current_person_id', true), '')
                AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
            )
        """))
    # History may be erased through the privacy deletion path, but ordinary
    # application writes cannot rewrite a previously recorded report.
    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION reject_caregiver_adaptation_event_update()
        RETURNS trigger AS $adaptation$
        BEGIN
            RAISE EXCEPTION 'caregiver adaptation events are append-only';
        END;
        $adaptation$ LANGUAGE plpgsql
    """))
    bind.execute(sa.text("""
        DROP TRIGGER IF EXISTS trg_caregiver_adaptation_event_no_update
        ON caregiver_adaptation_events
    """))
    bind.execute(sa.text("""
        CREATE TRIGGER trg_caregiver_adaptation_event_no_update
        BEFORE UPDATE ON caregiver_adaptation_events
        FOR EACH ROW EXECUTE FUNCTION reject_caregiver_adaptation_event_update()
    """))
    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION reject_caregiver_adaptation_revision_update()
        RETURNS trigger AS $revision$
        BEGIN
            RAISE EXCEPTION 'caregiver adaptation revisions are append-only';
        END;
        $revision$ LANGUAGE plpgsql
    """))
    bind.execute(sa.text("""
        DROP TRIGGER IF EXISTS trg_caregiver_adaptation_revision_no_update
        ON caregiver_adaptation_revisions
    """))
    bind.execute(sa.text("""
        CREATE TRIGGER trg_caregiver_adaptation_revision_no_update
        BEFORE UPDATE ON caregiver_adaptation_revisions
        FOR EACH ROW EXECUTE FUNCTION reject_caregiver_adaptation_revision_update()
    """))
    inspector = sa.inspect(bind)
    for name, table, columns in [
        ("ix_caregiver_adaptation_person_updated", "caregiver_adaptation_profiles", ["person_id", "updated_at"]),
        ("ix_caregiver_adaptation_events_scope_time", "caregiver_adaptation_events", ["person_id", "caregiver_id", "occurred_at"]),
        ("ix_caregiver_adaptation_events_type_time", "caregiver_adaptation_events", ["person_id", "event_type", "occurred_at"]),
        ("ix_caregiver_adaptation_revisions_scope_time", "caregiver_adaptation_revisions", ["person_id", "caregiver_id", "created_at"]),
    ]:
        indexes = {item["name"] for item in inspector.get_indexes(table)}
        if name not in indexes:
            op.create_index(name, table, columns)


def downgrade():
    # Retain caregiver adaptation history on downgrade; removing it would erase
    # potentially useful continuity information. Rollback is intentionally additive.
    pass
