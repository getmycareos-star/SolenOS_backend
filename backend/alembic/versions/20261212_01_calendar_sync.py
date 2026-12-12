"""Persist encrypted external calendar events, versions and sync checkpoints.

The durable-schema baseline imports the calendar ORM models and can create
these tables before this feature revision executes. Reconcile that supported
path without replacing records; verify the schema before enabling RLS.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261212_01_calendar_sync"
down_revision = "20261211_01_plugin_infrastructure"
branch_labels = None
depends_on = None


def _ensure_table(bind, table_name, columns, constraints=()):
    inspector = sa.inspect(bind)
    if not inspector.has_table(table_name):
        op.create_table(table_name, *columns, *constraints)
        inspector = sa.inspect(bind)
    actual_columns = {item["name"] for item in inspector.get_columns(table_name)}
    expected_columns = {column.name for column in columns}
    missing = expected_columns - actual_columns
    if missing:
        raise RuntimeError(
            f"Existing {table_name} table is incomplete; missing columns: {sorted(missing)}"
        )
    primary_key = inspector.get_pk_constraint(table_name).get("constrained_columns") or []
    if primary_key != ["id"]:
        raise RuntimeError(
            f"Existing {table_name} table has an unexpected primary key: {primary_key!r}"
        )
    return sa.inspect(bind)


def _ensure_unique(inspector, table_name, columns, name):
    unique = {
        tuple(item.get("column_names") or [])
        for item in inspector.get_unique_constraints(table_name)
    }
    unique.update(
        tuple(item.get("column_names") or [])
        for item in inspector.get_indexes(table_name)
        if item.get("unique")
    )
    if tuple(columns) not in unique:
        op.create_unique_constraint(name, table_name, columns)


def _ensure_index(inspector, table_name, name, columns):
    indexes = {item["name"] for item in inspector.get_indexes(table_name)}
    if name not in indexes:
        op.create_index(name, table_name, columns)


def _scope_table(bind, table):
    bind.execute(sa.text(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY"))
    bind.execute(sa.text(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"))
    policy = f"{table}_scope_policy"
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


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Calendar intelligence requires PostgreSQL.")

    sync_columns = [
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
        sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("integration", sa.String(80), nullable=False),
        sa.Column("calendar_id", sa.String(240), nullable=False),
        sa.Column("sync_token_ciphertext", sa.Text(), nullable=True),
        sa.Column("sync_status", sa.String(24), nullable=False, server_default="never_synced"),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(80), nullable=True),
        sa.Column("last_event_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    ]
    inspector = _ensure_table(
        bind, "calendar_sync_states", sync_columns,
        (sa.UniqueConstraint(
            "person_id", "caregiver_id", "integration", "calendar_id",
            name="uq_calendar_sync_owner_calendar",
        ),),
    )
    _ensure_unique(
        inspector, "calendar_sync_states",
        ["person_id", "caregiver_id", "integration", "calendar_id"],
        "uq_calendar_sync_owner_calendar",
    )
    _ensure_index(
        inspector, "calendar_sync_states", "ix_calendar_sync_owner_status",
        ["person_id", "caregiver_id", "sync_status"],
    )

    event_columns = [
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
        sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("integration", sa.String(80), nullable=False),
        sa.Column("calendar_id", sa.String(240), nullable=False),
        sa.Column("external_event_id", sa.String(512), nullable=False),
        sa.Column("recurring_event_id", sa.String(512), nullable=True),
        sa.Column("start_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("end_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("event_timezone", sa.String(120), nullable=True),
        sa.Column("all_day", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("event_status", sa.String(24), nullable=False, server_default="confirmed"),
        sa.Column("provider_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("provider_etag", sa.String(256), nullable=True),
        sa.Column("source_hash", sa.String(64), nullable=False),
        sa.Column("source_payload_ciphertext", sa.Text(), nullable=False),
        sa.Column("normalized_ciphertext", sa.Text(), nullable=False),
        sa.Column("classification", sa.String(48), nullable=False, server_default="unknown"),
        sa.Column("classification_confidence", sa.String(16), nullable=False, server_default="low"),
        sa.Column("classification_evidence", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")),
        sa.Column("understanding_status", sa.String(32), nullable=False, server_default="awaiting_caregiver"),
        sa.Column("caregiver_confirmed_category", sa.String(48), nullable=True),
        sa.Column("caregiver_note_ciphertext", sa.Text(), nullable=True),
        sa.Column("understood_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("understood_by_caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="SET NULL"), nullable=True),
        sa.Column("appointment_id", sa.String(), sa.ForeignKey("appointments.id", ondelete="SET NULL"), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    ]
    inspector = _ensure_table(
        bind, "external_calendar_events", event_columns,
        (sa.UniqueConstraint(
            "person_id", "caregiver_id", "integration", "calendar_id", "external_event_id",
            name="uq_external_calendar_event_identity",
        ),),
    )
    _ensure_unique(
        inspector, "external_calendar_events",
        ["person_id", "caregiver_id", "integration", "calendar_id", "external_event_id"],
        "uq_external_calendar_event_identity",
    )
    _ensure_index(
        inspector, "external_calendar_events", "ix_external_calendar_events_schedule",
        ["person_id", "caregiver_id", "start_at"],
    )
    _ensure_index(
        inspector, "external_calendar_events", "ix_external_calendar_events_status",
        ["person_id", "caregiver_id", "event_status"],
    )

    version_columns = [
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("event_id", sa.String(36), sa.ForeignKey("external_calendar_events.id", ondelete="CASCADE"), nullable=False),
        sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
        sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("source_hash", sa.String(64), nullable=False),
        sa.Column("source_payload_ciphertext", sa.Text(), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    ]
    inspector = _ensure_table(
        bind, "external_calendar_event_versions", version_columns,
        (sa.UniqueConstraint("event_id", "version_number", name="uq_external_calendar_event_version"),),
    )
    _ensure_unique(
        inspector, "external_calendar_event_versions",
        ["event_id", "version_number"], "uq_external_calendar_event_version",
    )
    _ensure_index(
        inspector, "external_calendar_event_versions", "ix_external_calendar_event_versions_owner",
        ["person_id", "caregiver_id", "event_id"],
    )

    for table in ("calendar_sync_states", "external_calendar_events", "external_calendar_event_versions"):
        _scope_table(bind, table)


def downgrade():
    # The durable-schema baseline may have created these ORM tables before
    # this feature migration. Preserve ownership-ambiguous tables and records.
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Calendar intelligence requires PostgreSQL.")
    for table in ("external_calendar_event_versions", "external_calendar_events", "calendar_sync_states"):
        bind.execute(sa.text(f"DROP POLICY IF EXISTS {table}_scope_policy ON {table}"))
