"""Pin CUAF assertion trigger lookup to the authoritative application schema.

The trigger is installed on care_assertions in the migration schema. Test and
operational connections may add a temporary schema ahead of public on
search_path; unqualified CUAF table references must still resolve to the
authoritative migrated tables, never to shadow objects in that temporary schema.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261220_01_cuaf_trigger_search_path"
down_revision = "20261212_01_cuaf_assertion_database_guard"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("CUAF assertion trigger hardening requires PostgreSQL.")
    bind.execute(sa.text(
        "ALTER FUNCTION enforce_cuaf_care_assertion_mutation() "
        "SET search_path = pg_catalog, public"
    ))


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("CUAF assertion trigger hardening requires PostgreSQL.")
    bind.execute(sa.text(
        "ALTER FUNCTION enforce_cuaf_care_assertion_mutation() RESET search_path"
    ))
