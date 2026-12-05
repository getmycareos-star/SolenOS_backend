"""Reject TRUNCATE against the append-only SCAL authorization ledger.

Row-level UPDATE/DELETE triggers do not fire for TRUNCATE. This migration
adds a statement-level guard so ordinary application and operator sessions
cannot erase the complete authorization decision history with one statement.
Database superusers and owners who can disable triggers remain outside this
application-level control and must be restricted operationally.
"""
from alembic import op
from sqlalchemy import inspect

revision = "20261205_03_scal_truncate_guard"
down_revision = "20261205_02_scal_audit_identity_width"
branch_labels = None
depends_on = None

TABLE = "access_policy_decisions"
FUNCTION = "reject_access_policy_decision_truncate"
TRIGGER = "trg_access_policy_decisions_no_truncate"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("SCAL authorization audit persistence requires PostgreSQL.")
    if not inspect(bind).has_table(TABLE):
        raise RuntimeError("SCAL authorization audit table is missing.")
    op.execute(f"""
        CREATE OR REPLACE FUNCTION {FUNCTION}() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'SCAL authorization decision records are append-only';
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute(f"DROP TRIGGER IF EXISTS {TRIGGER} ON {TABLE}")
    op.execute(f"""
        CREATE TRIGGER {TRIGGER}
        BEFORE TRUNCATE ON {TABLE}
        FOR EACH STATEMENT
        EXECUTE FUNCTION {FUNCTION}()
    """)
    op.execute(f"REVOKE TRUNCATE ON TABLE {TABLE} FROM PUBLIC")


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("SCAL authorization audit persistence requires PostgreSQL.")
    if inspect(bind).has_table(TABLE):
        op.execute(f"DROP TRIGGER IF EXISTS {TRIGGER} ON {TABLE}")
    # Deliberately keep the PUBLIC TRUNCATE privilege revoked after downgrade.
    op.execute(f"DROP FUNCTION IF EXISTS {FUNCTION}()")
