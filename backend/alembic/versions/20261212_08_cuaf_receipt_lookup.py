"""Repair ambiguous CUAF receipt lookup in already-migrated databases.

The original CUAF guard function used an unqualified authorization_id column
inside PL/pgSQL, where the column name collides with the authorization_id
function variable. This forward-only repair patches the stored function body
without replaying or weakening the assertion-write authorization boundary.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261212_08_cuaf_receipt_lookup"
down_revision = "20261212_07_self_assessment_runs"
branch_labels = None
depends_on = None

OLD = "WHERE authorization_id = authorization_row.id;"
NEW = "WHERE cuaf_assertion_write_receipts.authorization_id = authorization_row.id;"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("CUAF assertion guard repair requires PostgreSQL.")

    definition = bind.execute(sa.text(
        "SELECT pg_get_functiondef('enforce_cuaf_care_assertion_mutation()'::regprocedure)"
    )).scalar_one()

    if NEW in definition:
        return
    if definition.count(OLD) != 1:
        raise RuntimeError(
            "CUAF assertion guard definition did not match the expected "
            "pre-repair function; refusing an unsafe text patch."
        )

    repaired = definition.replace(OLD, NEW, 1)
    bind.execute(sa.text(repaired))


def downgrade():
    # Deliberately forward-only: restoring the ambiguous function would
    # reintroduce a production write-path failure.
    return
