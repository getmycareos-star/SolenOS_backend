"""Add versioned task, context and expectation contracts to Open Loops."""
from alembic import op
import sqlalchemy as sa

revision = "20261211_02_task_context_expectations"
down_revision = "20261211_01_plugin_infrastructure"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Task/context/expectation intelligence requires PostgreSQL.")
    op.create_table(
        "open_loop_intelligence",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
        sa.Column("loop_id", sa.String(), sa.ForeignKey("open_loop_records.id", ondelete="CASCADE"), nullable=False),
        sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("task_statement", sa.Text(), nullable=False),
        sa.Column("context_note", sa.Text(), nullable=True),
        sa.Column("context_refs", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")),
        sa.Column("expectations", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")),
        sa.Column("owner_caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="SET NULL"), nullable=True),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("person_id", "loop_id", name="uq_open_loop_intelligence_person_loop"),
    )
    op.create_index("ix_open_loop_intelligence_person", "open_loop_intelligence", ["person_id"])
    op.create_index("ix_open_loop_intelligence_loop", "open_loop_intelligence", ["loop_id"])
    op.create_table(
        "open_loop_intelligence_revisions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
        sa.Column("loop_id", sa.String(), sa.ForeignKey("open_loop_records.id", ondelete="CASCADE"), nullable=False),
        sa.Column("intelligence_id", sa.String(36), sa.ForeignKey("open_loop_intelligence.id", ondelete="CASCADE"), nullable=False),
        sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("change_reason", sa.String(1000), nullable=True),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("intelligence_id", "revision", name="uq_open_loop_intelligence_revision"),
    )
    op.create_index("ix_open_loop_intelligence_revision_loop", "open_loop_intelligence_revisions", ["person_id", "loop_id", "created_at"])
    op.create_index("ix_open_loop_intelligence_revisions_person_id", "open_loop_intelligence_revisions", ["person_id"])
    op.create_index("ix_open_loop_intelligence_revisions_loop_id", "open_loop_intelligence_revisions", ["loop_id"])
    op.create_index("ix_open_loop_intelligence_revisions_intelligence_id", "open_loop_intelligence_revisions", ["intelligence_id"])
    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION reject_open_loop_intelligence_revision_mutation()
        RETURNS trigger AS $$
        BEGIN
            -- Permit only referential cascades for care-record deletion. Direct
            -- revision mutation remains prohibited.
            IF TG_OP = 'DELETE' AND pg_trigger_depth() > 1 THEN
                RETURN OLD;
            END IF;
            RAISE EXCEPTION 'Open Loop intelligence revisions are append-only';
        END;
        $$ LANGUAGE plpgsql
    """))
    bind.execute(sa.text("""
        CREATE TRIGGER trg_open_loop_intelligence_revisions_immutable
        BEFORE UPDATE OR DELETE ON open_loop_intelligence_revisions
        FOR EACH ROW EXECUTE FUNCTION reject_open_loop_intelligence_revision_mutation()
    """))
    for table in ("open_loop_intelligence", "open_loop_intelligence_revisions"):
        bind.execute(sa.text(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY"))
        bind.execute(sa.text(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"))
        bind.execute(sa.text(f"""
            CREATE POLICY {table}_scope_policy ON {table}
            USING (person_id = NULLIF(current_setting('app.current_person_id', true), ''))
            WITH CHECK (person_id = NULLIF(current_setting('app.current_person_id', true), ''))
        """))


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Task/context/expectation intelligence requires PostgreSQL.")
    bind.execute(sa.text("DROP TRIGGER IF EXISTS trg_open_loop_intelligence_revisions_immutable ON open_loop_intelligence_revisions"))
    bind.execute(sa.text("DROP FUNCTION IF EXISTS reject_open_loop_intelligence_revision_mutation()"))
    op.drop_table("open_loop_intelligence_revisions")
    op.drop_table("open_loop_intelligence")
