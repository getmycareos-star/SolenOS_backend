"""Add privacy-scoped usage, feedback and learning-signal persistence."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect
revision = "20261205_02_continuous_learning"
down_revision = "20261205_01_scal_policy"
branch_labels = None
depends_on = None

def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Continuous learning persistence requires PostgreSQL.")
    i = inspect(bind)
    if not i.has_table("product_usage_events"):
        op.create_table(
            "product_usage_events",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("person_id", sa.String(36), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(36), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("idempotency_key", sa.String(96), nullable=False),
            sa.Column("event_name", sa.String(64), nullable=False),
            sa.Column("workflow", sa.String(48), nullable=False),
            sa.Column("outcome", sa.String(24), nullable=False),
            sa.Column("properties", sa.JSON(), nullable=False),
            sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("received_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("person_id", "idempotency_key", name="uq_product_usage_person_idem"),
        )
    if not i.has_table("product_feedback"):
        op.create_table(
            "product_feedback",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("person_id", sa.String(36), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(36), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("category", sa.String(48), nullable=False),
            sa.Column("workflow", sa.String(48)),
            sa.Column("rating", sa.Integer()),
            sa.Column("detail", sa.Text()),
            sa.Column("status", sa.String(24), nullable=False, server_default="received"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("withdrawn_at", sa.DateTime(timezone=True)),
        )
    if not i.has_table("learning_signals"):
        op.create_table(
            "learning_signals",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("person_id", sa.String(36), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("signal_type", sa.String(48), nullable=False),
            sa.Column("workflow", sa.String(48), nullable=False),
            sa.Column("fingerprint", sa.String(64), nullable=False),
            sa.Column("evidence_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("confidence", sa.Float(), nullable=False, server_default="0"),
            sa.Column("evidence_event_ids", sa.JSON(), nullable=False),
            sa.Column("status", sa.String(24), nullable=False, server_default="needs_review"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("person_id", "fingerprint", name="uq_learning_signal_person_fingerprint"),
        )
    indexes = {t: {x["name"] for x in inspect(bind).get_indexes(t)} for t in ("product_usage_events", "product_feedback", "learning_signals")}
    for name, table, cols in (
        ("ix_product_usage_person_time", "product_usage_events", ["person_id", "occurred_at"]),
        ("ix_product_usage_person_workflow_time", "product_usage_events", ["person_id", "workflow", "occurred_at"]),
        ("ix_product_usage_event_time", "product_usage_events", ["event_name", "occurred_at"]),
        ("ix_product_feedback_person_created", "product_feedback", ["person_id", "created_at"]),
        ("ix_learning_signals_person_status", "learning_signals", ["person_id", "status"]),
    ):
        if name not in indexes[table]:
            op.create_index(name, table, cols)
    op.execute("""CREATE OR REPLACE FUNCTION reject_product_usage_event_mutation() RETURNS trigger AS $$
    BEGIN RAISE EXCEPTION 'Product usage events are append-only'; END;
    $$ LANGUAGE plpgsql""")
    op.execute("DROP TRIGGER IF EXISTS trg_product_usage_events_append_only ON product_usage_events")
    op.execute("""CREATE TRIGGER trg_product_usage_events_append_only BEFORE UPDATE OR DELETE ON product_usage_events
    FOR EACH ROW EXECUTE FUNCTION reject_product_usage_event_mutation()""")

def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Continuous learning persistence requires PostgreSQL.")
    op.execute("DROP TRIGGER IF EXISTS trg_product_usage_events_append_only ON product_usage_events")
    op.execute("DROP FUNCTION IF EXISTS reject_product_usage_event_mutation()")
    for table in ("learning_signals", "product_feedback", "product_usage_events"):
        if inspect(bind).has_table(table):
            op.drop_table(table)
