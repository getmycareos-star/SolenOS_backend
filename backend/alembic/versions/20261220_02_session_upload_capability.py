"""Create one-use, short-lived document upload capability storage.

Revision ID: 20261220_02_upload_capability
Revises: 20261220_01_cuaf_trigger_search_path
Create Date: 2026-12-20
"""
from alembic import op
import sqlalchemy as sa

revision = "20261220_02_upload_capability"
down_revision = "20261220_01_cuaf_trigger_search_path"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "session_upload_capabilities",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("person_id", sa.String(), nullable=False),
        sa.Column("caregiver_id", sa.String(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["session_id"], ["anonymous_sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["person_id"], ["persons.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["caregiver_id"], ["caregivers.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_session_upload_capabilities_session_id",
        "session_upload_capabilities",
        ["session_id"],
    )
    op.create_index(
        "ix_session_upload_capabilities_person_id",
        "session_upload_capabilities",
        ["person_id"],
    )
    op.create_index(
        "ix_session_upload_capabilities_caregiver_id",
        "session_upload_capabilities",
        ["caregiver_id"],
    )
    op.create_index(
        "ix_session_upload_capabilities_token_hash",
        "session_upload_capabilities",
        ["token_hash"],
        unique=True,
    )
    op.create_index(
        "ix_session_upload_capabilities_expires_at",
        "session_upload_capabilities",
        ["expires_at"],
    )
    op.execute("ALTER TABLE session_upload_capabilities ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE session_upload_capabilities FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY session_upload_capabilities_tenant_scope
        ON session_upload_capabilities
        FOR ALL
        USING (
            (
                person_id = NULLIF(current_setting('app.current_person_id', true), '')
                AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
            )
            OR token_hash = NULLIF(current_setting('app.upload_capability_hash', true), '')
        )
        WITH CHECK (
            person_id = NULLIF(current_setting('app.current_person_id', true), '')
            AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
        )
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION solenos_guard_session_upload_capability_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $
        BEGIN
            IF TG_OP = 'DELETE' THEN
                -- Direct deletion is forbidden; parent-session/person cleanup
                -- may still cascade through the declared foreign keys.
                IF pg_trigger_depth() > 1 THEN
                    RETURN OLD;
                END IF;
                RAISE EXCEPTION 'session upload capability records are retained for audit';
            END IF;
            IF OLD.consumed_at IS NOT NULL
               OR NEW.consumed_at IS NULL
               OR NEW.id IS DISTINCT FROM OLD.id
               OR NEW.session_id IS DISTINCT FROM OLD.session_id
               OR NEW.person_id IS DISTINCT FROM OLD.person_id
               OR NEW.caregiver_id IS DISTINCT FROM OLD.caregiver_id
               OR NEW.token_hash IS DISTINCT FROM OLD.token_hash
               OR NEW.expires_at IS DISTINCT FROM OLD.expires_at
               OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                RAISE EXCEPTION 'only first-time upload capability consumption is permitted';
            END IF;
            RETURN NEW;
        END;
        $
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_session_upload_capabilities_consume_once
        BEFORE UPDATE OR DELETE ON session_upload_capabilities
        FOR EACH ROW EXECUTE FUNCTION solenos_guard_session_upload_capability_mutation()
        """
    )
    op.execute(
        """
        DO $grant$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'solenos_runtime') THEN
                EXECUTE 'REVOKE UPDATE, DELETE, TRUNCATE ON TABLE session_upload_capabilities FROM solenos_runtime';
                EXECUTE 'GRANT SELECT, INSERT, UPDATE ON TABLE session_upload_capabilities TO solenos_runtime';
            END IF;
        END
        $grant$;
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP POLICY IF EXISTS session_upload_capabilities_tenant_scope "
        "ON session_upload_capabilities"
    )
    op.execute("ALTER TABLE session_upload_capabilities NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE session_upload_capabilities DISABLE ROW LEVEL SECURITY")
    op.execute("DROP TRIGGER IF EXISTS trg_session_upload_capabilities_consume_once ON session_upload_capabilities")
    op.execute("DROP FUNCTION IF EXISTS solenos_guard_session_upload_capability_mutation()")
    op.drop_index(
        "ix_session_upload_capabilities_expires_at",
        table_name="session_upload_capabilities",
    )
    op.drop_index(
        "ix_session_upload_capabilities_token_hash",
        table_name="session_upload_capabilities",
    )
    op.drop_index(
        "ix_session_upload_capabilities_caregiver_id",
        table_name="session_upload_capabilities",
    )
    op.drop_index(
        "ix_session_upload_capabilities_person_id",
        table_name="session_upload_capabilities",
    )
    op.drop_index(
        "ix_session_upload_capabilities_session_id",
        table_name="session_upload_capabilities",
    )
    op.drop_table("session_upload_capabilities")
