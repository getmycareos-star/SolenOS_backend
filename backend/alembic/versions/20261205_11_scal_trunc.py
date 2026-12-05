"""Reconcile SCAL TRUNCATE enforcement onto one dedicated statement trigger.

Earlier revisions introduced the guard on parallel migration branches and
rebound the trigger to the row-mutation function during the merge. Keep the
row-level UPDATE/DELETE function separate from the statement-level TRUNCATE
function so future privacy-erasure changes cannot accidentally weaken or
change TRUNCATE enforcement.
"""
from alembic import op
from sqlalchemy import inspect

revision = "20261205_11_scal_trunc"
down_revision = "20261205_10_scal_privacy_erasure"
branch_labels = None
depends_on = None

TABLE = "access_policy_decisions"
FUNCTION = "reject_access_policy_decision_truncate"
TRIGGER = "trg_access_policy_decisions_no_truncate"
ROW_FUNCTION = "reject_access_policy_decision_mutation"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("SCAL authorization audit persistence requires PostgreSQL.")
    if not inspect(bind).has_table(TABLE):
        raise RuntimeError("SCAL authorization decision ledger is missing.")

    op.execute(f"""
        CREATE OR REPLACE FUNCTION {FUNCTION}() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'SCAL authorization decision records cannot be truncated';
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
    op.execute(
        f"COMMENT ON FUNCTION {FUNCTION}() IS "
        "'SCAL append-only ledger guard: rejects every TRUNCATE statement.'"
    )
    op.execute(
        f"COMMENT ON TRIGGER {TRIGGER} ON {TABLE} IS "
        "'Statement-level guard; UPDATE/DELETE are governed by a separate row trigger.'"
    )


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("SCAL authorization audit persistence requires PostgreSQL.")
    if not inspect(bind).has_table(TABLE):
        return

    # Restore the immediately preceding revision's trigger binding exactly.
    op.execute(f"DROP TRIGGER IF EXISTS {TRIGGER} ON {TABLE}")
    op.execute(f"""
        CREATE TRIGGER {TRIGGER}
        BEFORE TRUNCATE ON {TABLE}
        FOR EACH STATEMENT
        EXECUTE FUNCTION {ROW_FUNCTION}()
    """)
