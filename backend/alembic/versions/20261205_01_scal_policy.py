"""Create append-only SCAL authorization denial records."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect
revision = "20261205_01_scal_policy"
down_revision = "20261204_01_exec_completion"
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
        op.create_table(
            TABLE,
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("person_id", sa.String(36), sa.ForeignKey("persons.id", ondelete="SET NULL")),
            sa.Column("actor_caregiver_id", sa.String(36), sa.ForeignKey("caregivers.id", ondelete="SET NULL")),
            sa.Column("permission_key", sa.String(80), nullable=False),
            sa.Column("resource_type", sa.String(80), nullable=False),
            sa.Column("decision", sa.String(16), nullable=False),
            sa.Column("reason_code", sa.String(80), nullable=False),
            sa.Column("policy_version", sa.String(40), nullable=False),
            sa.Column("request_id", sa.String(128)),
            sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    indexes = {x["name"] for x in inspect(bind).get_indexes(TABLE)}
    for name, cols in (
        ("ix_access_policy_decisions_person_time", ["person_id", "occurred_at"]),
        ("ix_access_policy_decisions_actor_time", ["actor_caregiver_id", "occurred_at"]),
        ("ix_access_policy_decisions_request_id", ["request_id"]),
    ):
        if name not in indexes:
            op.create_index(name, TABLE, cols)
    op.execute(f"""CREATE OR REPLACE FUNCTION {FUNCTION}() RETURNS trigger AS $$
    BEGIN RAISE EXCEPTION 'SCAL authorization decision records are append-only'; END;
    $$ LANGUAGE plpgsql""")
    op.execute(f"DROP TRIGGER IF EXISTS {TRIGGER} ON {TABLE}")
    op.execute(f"""CREATE TRIGGER {TRIGGER} BEFORE UPDATE OR DELETE ON {TABLE}
    FOR EACH ROW EXECUTE FUNCTION {FUNCTION}()""")

def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("SCAL authorization audit persistence requires PostgreSQL.")
    op.execute(f"DROP TRIGGER IF EXISTS {TRIGGER} ON {TABLE}")
    op.execute(f"DROP FUNCTION IF EXISTS {FUNCTION}()")
    if inspect(bind).has_table(TABLE):
        op.drop_table(TABLE)
