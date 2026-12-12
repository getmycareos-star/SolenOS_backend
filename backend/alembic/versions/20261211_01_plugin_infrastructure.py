"""Add caregiver-scoped plugin connections and OAuth state."""
from alembic import op
import sqlalchemy as sa

revision = "20261211_01_plugin_infrastructure"
down_revision = "20261210_01_cuaf_foundation"
branch_labels = None
depends_on = None


def _ensure_table(bind, inspector, table_name, columns, constraints=()):
    if not inspector.has_table(table_name):
        op.create_table(table_name, *columns, *constraints)
        inspector = sa.inspect(bind)
    actual_columns = {item["name"] for item in inspector.get_columns(table_name)}
    expected_columns = {column.name for column in columns if isinstance(column, sa.Column)}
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


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("SolenOS plugin infrastructure requires PostgreSQL.")

    connections_columns = [
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
        sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("integration", sa.String(80), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="connected"),
        sa.Column("access_token_ciphertext", sa.String(), nullable=True),
        sa.Column("refresh_token_ciphertext", sa.String(), nullable=True),
        sa.Column("token_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("granted_scopes", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")),
        sa.Column("connected_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_sync_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(80), nullable=True),
    ]
    inspector = _ensure_table(
        bind,
        sa.inspect(bind),
        "plugin_connections",
        connections_columns,
        (
            sa.UniqueConstraint("person_id", "caregiver_id", "integration", name="uq_plugin_connection_owner"),
        ),
    )
    connection_unique = {
        tuple(item.get("column_names") or [])
        for item in inspector.get_unique_constraints("plugin_connections")
    }
    connection_unique.update(
        tuple(item.get("column_names") or [])
        for item in inspector.get_indexes("plugin_connections")
        if item.get("unique")
    )
    if ("person_id", "caregiver_id", "integration") not in connection_unique:
        op.create_unique_constraint(
            "uq_plugin_connection_owner",
            "plugin_connections",
            ["person_id", "caregiver_id", "integration"],
        )
    connection_indexes = {item["name"] for item in inspector.get_indexes("plugin_connections")}
    if "ix_plugin_connections_owner_status" not in connection_indexes:
        op.create_index(
            "ix_plugin_connections_owner_status",
            "plugin_connections",
            ["person_id", "caregiver_id", "status"],
        )

    oauth_columns = [
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("state_sha256", sa.String(64), nullable=False, unique=True),
        sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
        sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("integration", sa.String(80), nullable=False),
        sa.Column("redirect_uri", sa.String(1000), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    ]
    inspector = _ensure_table(bind, inspector, "plugin_oauth_states", oauth_columns)
    oauth_unique = {
        tuple(item.get("column_names") or [])
        for item in inspector.get_unique_constraints("plugin_oauth_states")
    }
    oauth_unique.update(
        tuple(item.get("column_names") or [])
        for item in inspector.get_indexes("plugin_oauth_states")
        if item.get("unique")
    )
    if ("state_sha256",) not in oauth_unique:
        op.create_unique_constraint(
            "uq_plugin_oauth_states_state_sha256",
            "plugin_oauth_states",
            ["state_sha256"],
        )
    oauth_indexes = {item["name"] for item in inspector.get_indexes("plugin_oauth_states")}
    if "ix_plugin_oauth_state_expiry" not in oauth_indexes:
        op.create_index("ix_plugin_oauth_state_expiry", "plugin_oauth_states", ["expires_at"])

    for table_name, policy_name in (
        ("plugin_connections", "plugin_connections_scope_policy"),
        ("plugin_oauth_states", "plugin_oauth_states_scope_policy"),
    ):
        bind.execute(sa.text(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY"))
        bind.execute(sa.text(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY"))
        bind.execute(sa.text(f"DROP POLICY IF EXISTS {policy_name} ON {table_name}"))
    bind.execute(sa.text("""
        CREATE POLICY plugin_connections_scope_policy ON plugin_connections
        USING (person_id = NULLIF(current_setting('app.current_person_id', true), '')
          AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), ''))
        WITH CHECK (person_id = NULLIF(current_setting('app.current_person_id', true), '')
          AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), ''))
    """))
    bind.execute(sa.text("""
        CREATE POLICY plugin_oauth_states_scope_policy ON plugin_oauth_states
        USING (person_id = NULLIF(current_setting('app.current_person_id', true), '')
          AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), ''))
        WITH CHECK (person_id = NULLIF(current_setting('app.current_person_id', true), '')
          AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), ''))
    """))


def downgrade():
    # The durable-schema baseline may have created these ORM tables before
    # this feature migration. Preserve data and ownership-ambiguous tables.
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("SolenOS plugin infrastructure requires PostgreSQL.")
    bind.execute(sa.text("DROP POLICY IF EXISTS plugin_oauth_states_scope_policy ON plugin_oauth_states"))
    bind.execute(sa.text("DROP POLICY IF EXISTS plugin_connections_scope_policy ON plugin_connections"))
