"""Allow SCAL ledger deletion only inside approved privacy erasure transactions.

The ledger remains append-only for ordinary application and operator work:
UPDATE is never allowed and DELETE requires the same transaction-local
capability already set by the independently reviewed privacy-erasure service.
TRUNCATE remains prohibited by its separate statement-level trigger.
"""
from alembic import op
from sqlalchemy import inspect

revision = "20261205_10_scal_privacy_erasure"
down_revision = "20261205_09_learning_signal_review"
branch_labels = None
depends_on = None

TABLE = "access_policy_decisions"
FUNCTION = "reject_access_policy_decision_mutation"
TRIGGER = "trg_access_policy_decisions_append_only"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("SCAL authorization audit persistence requires PostgreSQL.")
    if not inspect(bind).has_table(TABLE):
        raise RuntimeError("SCAL authorization decision ledger is missing.")

    # Privacy erasure is a narrowly scoped exception, not a general mutable
    # audit mode. Updates remain forbidden even when the GUC is enabled.
    op.execute(f"""
        CREATE OR REPLACE FUNCTION {FUNCTION}() RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'DELETE'
               AND current_setting('solenos.privacy_erasure', true) = 'on' THEN
                RETURN OLD;
            END IF;
            RAISE EXCEPTION 'SCAL authorization decision records are append-only outside approved privacy erasure';
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute(f"DROP TRIGGER IF EXISTS {TRIGGER} ON {TABLE}")
    op.execute(f"""
        CREATE TRIGGER {TRIGGER}
        BEFORE UPDATE OR DELETE ON {TABLE}
        FOR EACH ROW
        EXECUTE FUNCTION {FUNCTION}()
    """)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("SCAL authorization audit persistence requires PostgreSQL.")
    if not inspect(bind).has_table(TABLE):
        return

    # Restore the strict original trigger semantics. This downgrade is
    # intentionally conservative: no erasure exception survives rollback.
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
        BEFORE UPDATE OR DELETE ON {TABLE}
        FOR EACH ROW
        EXECUTE FUNCTION {FUNCTION}()
    """)
