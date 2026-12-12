"""Persist context verification separately from immutable interpretations."""
from alembic import op
import sqlalchemy as sa

revision = "20261212_02_cuaf_context_verification"
down_revision = "20261212_01_cuaf_assertion_database_guard"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("CUAF context verification requires PostgreSQL.")
    inspector = sa.inspect(bind)
    required = {"cuaf_interactions", "cuaf_interpretations", "persons", "caregivers"}
    missing = required - set(inspector.get_table_names())
    if missing:
        raise RuntimeError("CUAF context verification prerequisites are missing: " + ", ".join(sorted(missing)))

    if not inspector.has_table("cuaf_context_verifications"):
        op.create_table(
            "cuaf_context_verifications",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("interaction_id", sa.String(36), sa.ForeignKey("cuaf_interactions.id", ondelete="CASCADE"), nullable=False),
            sa.Column("interpretation_id", sa.String(36), sa.ForeignKey("cuaf_interpretations.id", ondelete="CASCADE"), nullable=False),
            sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("verification_revision", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(32), nullable=False),
            sa.Column("verification", sa.JSON(), nullable=False),
            sa.Column("source_snapshot_sha256", sa.String(64), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("interaction_id", "verification_revision", name="uq_cuaf_context_verification_revision"),
        )

    inspector = sa.inspect(bind)
    indexes = {item["name"] for item in inspector.get_indexes("cuaf_context_verifications")}
    for name, columns in (
        ("ix_cuaf_context_verifications_interaction_created", ["interaction_id", "created_at"]),
        ("ix_cuaf_context_verifications_person_created", ["person_id", "created_at"]),
    ):
        if name not in indexes:
            op.create_index(name, "cuaf_context_verifications", columns)

    bind.execute(sa.text("ALTER TABLE cuaf_context_verifications ENABLE ROW LEVEL SECURITY"))
    bind.execute(sa.text("ALTER TABLE cuaf_context_verifications FORCE ROW LEVEL SECURITY"))
    bind.execute(sa.text("DROP POLICY IF EXISTS cuaf_context_verifications_scope_policy ON cuaf_context_verifications"))
    bind.execute(sa.text("""
        CREATE POLICY cuaf_context_verifications_scope_policy
        ON cuaf_context_verifications
        USING (
            person_id = NULLIF(current_setting('app.current_person_id', true), '')
            AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
        )
        WITH CHECK (
            person_id = NULLIF(current_setting('app.current_person_id', true), '')
            AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
        )
    """))
    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION reject_cuaf_context_verification_mutation()
        RETURNS trigger AS $cuaf$
        BEGIN
            RAISE EXCEPTION 'CUAF context verification snapshots are append-only';
        END;
        $cuaf$ LANGUAGE plpgsql
    """))
    bind.execute(sa.text("DROP TRIGGER IF EXISTS trg_cuaf_context_verifications_immutable ON cuaf_context_verifications"))
    bind.execute(sa.text("""
        CREATE TRIGGER trg_cuaf_context_verifications_immutable
        BEFORE UPDATE ON cuaf_context_verifications
        FOR EACH ROW EXECUTE FUNCTION reject_cuaf_context_verification_mutation()
    """))
    bind.execute(sa.text("DROP TRIGGER IF EXISTS trg_cuaf_context_verifications_no_direct_delete ON cuaf_context_verifications"))
    bind.execute(sa.text("""
        CREATE TRIGGER trg_cuaf_context_verifications_no_direct_delete
        BEFORE DELETE ON cuaf_context_verifications
        FOR EACH ROW EXECUTE FUNCTION protect_cuaf_ledger_delete()
    """))
    bind.execute(sa.text("DROP TRIGGER IF EXISTS trg_cuaf_context_verifications_no_truncate ON cuaf_context_verifications"))
    bind.execute(sa.text("""
        CREATE TRIGGER trg_cuaf_context_verifications_no_truncate
        BEFORE TRUNCATE ON cuaf_context_verifications
        FOR EACH STATEMENT EXECUTE FUNCTION reject_cuaf_context_verification_mutation()
    """))


def downgrade():
    raise RuntimeError("CUAF context verification history is retained; destructive downgrade is prohibited.")
