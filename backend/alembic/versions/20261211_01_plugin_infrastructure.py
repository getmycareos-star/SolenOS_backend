"""Add caregiver-scoped plugin connections and OAuth state."""
from alembic import op
import sqlalchemy as sa
revision = "20261211_01_plugin_infrastructure"
down_revision = "20261210_01_cuaf_foundation"
branch_labels = None
depends_on = None

def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("SolenOS plugin infrastructure requires PostgreSQL.")
    op.create_table(
        "plugin_connections",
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
        sa.UniqueConstraint("person_id", "caregiver_id", "integration", name="uq_plugin_connection_owner"),
    )
    op.create_index("ix_plugin_connections_owner_status", "plugin_connections", ["person_id", "caregiver_id", "status"])
    op.create_table(
        "plugin_oauth_states",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("state_sha256", sa.String(64), nullable=False, unique=True),
        sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
        sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("integration", sa.String(80), nullable=False),
        sa.Column("redirect_uri", sa.String(1000), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_plugin_oauth_state_expiry", "plugin_oauth_states", ["expires_at"])
    bind.execute(sa.text("ALTER TABLE plugin_connections ENABLE ROW LEVEL SECURITY"))
    bind.execute(sa.text("ALTER TABLE plugin_connections FORCE ROW LEVEL SECURITY"))
    bind.execute(sa.text("""
        CREATE POLICY plugin_connections_scope_policy ON plugin_connections
        USING (person_id = NULLIF(current_setting('app.current_person_id', true), '')
          AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), ''))
        WITH CHECK (person_id = NULLIF(current_setting('app.current_person_id', true), '')
          AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), ''))
    """))
    bind.execute(sa.text("ALTER TABLE plugin_oauth_states ENABLE ROW LEVEL SECURITY"))
    bind.execute(sa.text("ALTER TABLE plugin_oauth_states FORCE ROW LEVEL SECURITY"))
    bind.execute(sa.text("""
        CREATE POLICY plugin_oauth_states_scope_policy ON plugin_oauth_states
        USING (person_id = NULLIF(current_setting('app.current_person_id', true), '')
          AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), ''))
        WITH CHECK (person_id = NULLIF(current_setting('app.current_person_id', true), '')
          AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), ''))
    """))

def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("SolenOS plugin infrastructure requires PostgreSQL.")
    op.drop_table("plugin_oauth_states")
    op.drop_table("plugin_connections")
