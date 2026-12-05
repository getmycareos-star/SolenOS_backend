"""Reject TRUNCATE against the SCAL authorization decision ledger."""
from alembic import op
from sqlalchemy import inspect

revision = "20261205_04_scal_audit_truncate_guard"
down_revision = "20261205_03_merge_learning_scal_heads"
branch_labels = None
depends_on = None

TABLE = "access_policy_decisions"
FUNCTION = "reject_access_policy_decision_mutation"
TRUNCATE_TRIGGER = "trg_access_policy_decisions_no_truncate"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("SCAL authorization audit persistence requires PostgreSQL.")
    if not inspect(bind).has_table(TABLE):
        raise RuntimeError("SCAL authorization decision ledger is missing.")
    op.execute(f"DROP TRIGGER IF EXISTS {TRUNCATE_TRIGGER} ON {TABLE}")
    op.execute(f"""
        CREATE TRIGGER {TRUNCATE_TRIGGER}
        BEFORE TRUNCATE ON {TABLE}
        FOR EACH STATEMENT
        EXECUTE FUNCTION {FUNCTION}()
    """)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("SCAL authorization audit persistence requires PostgreSQL.")
    if inspect(bind).has_table(TABLE):
        op.execute(f"DROP TRIGGER IF EXISTS {TRUNCATE_TRIGGER} ON {TABLE}")
