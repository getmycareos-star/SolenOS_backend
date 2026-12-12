"""Persist exact-commit Quality Engine evidence from trusted GitHub Actions OIDC."""
from alembic import op
import sqlalchemy as sa

revision = "20261212_11_quality_engine_evidence"
down_revision = "20261212_10_daily_intelligence_source_revision_vector"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Quality Engine evidence storage requires PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("quality_engine_evidence"):
        op.create_table(
            "quality_engine_evidence",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("commit_sha", sa.String(40), nullable=False),
            sa.Column("repository", sa.String(160), nullable=False),
            sa.Column("source_workflow_run_id", sa.String(32), nullable=False),
            sa.Column("source_workflow_run_url", sa.String(500), nullable=False),
            sa.Column("certification_workflow_run_id", sa.String(32), nullable=False),
            sa.Column("certification_workflow_run_url", sa.String(500), nullable=False),
            sa.Column("workflow_ref", sa.String(500), nullable=False),
            sa.Column("artifact_sha256", sa.String(64), nullable=False),
            sa.Column("artifact", sa.JSON(), nullable=False),
            sa.Column("certification_manifest", sa.JSON(), nullable=False),
            sa.Column("gate_result", sa.String(24), nullable=False),
            sa.Column("quality_test_result", sa.String(24), nullable=False),
            sa.Column("ingested_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint(
                "commit_sha", "source_workflow_run_id",
                name="uq_quality_engine_evidence_commit_source_run",
            ),
            sa.CheckConstraint("gate_result = 'passed'", name="ck_quality_engine_evidence_passed_gate"),
            sa.CheckConstraint("quality_test_result = 'passed'", name="ck_quality_engine_evidence_passed_tests"),
        )
    indexes = {item["name"] for item in sa.inspect(bind).get_indexes("quality_engine_evidence")}
    if "ix_quality_engine_evidence_ingested" not in indexes:
        op.create_index("ix_quality_engine_evidence_ingested", "quality_engine_evidence", ["ingested_at"])
    if "ix_quality_engine_evidence_commit" not in indexes:
        op.create_index("ix_quality_engine_evidence_commit", "quality_engine_evidence", ["commit_sha", "ingested_at"])

    bind.execute(sa.text("ALTER TABLE quality_engine_evidence ENABLE ROW LEVEL SECURITY"))
    bind.execute(sa.text("ALTER TABLE quality_engine_evidence FORCE ROW LEVEL SECURITY"))
    bind.execute(sa.text("DROP POLICY IF EXISTS quality_engine_evidence_access_policy ON quality_engine_evidence"))
    bind.execute(sa.text("""
        CREATE POLICY quality_engine_evidence_access_policy
            ON quality_engine_evidence
            USING (
                current_setting('app.quality_evidence_ingestion', true) = 'true'
                OR current_setting('app.quality_evidence_reviewer', true) = 'true'
            )
            WITH CHECK (
                current_setting('app.quality_evidence_ingestion', true) = 'true'
                OR current_setting('app.quality_evidence_reviewer', true) = 'true'
            )
    """))
    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION solenos_reject_quality_evidence_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $function$
        BEGIN
            RAISE EXCEPTION 'Quality Engine evidence is append-only';
        END;
        $function$
    """))
    bind.execute(sa.text("DROP TRIGGER IF EXISTS trg_quality_engine_evidence_append_only ON quality_engine_evidence"))
    bind.execute(sa.text("""
        CREATE TRIGGER trg_quality_engine_evidence_append_only
        BEFORE UPDATE OR DELETE ON quality_engine_evidence
        FOR EACH ROW EXECUTE FUNCTION solenos_reject_quality_evidence_mutation()
    """))
    bind.execute(sa.text("""
        DO $grant$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'solenos_runtime') THEN
                EXECUTE 'GRANT SELECT, INSERT ON TABLE quality_engine_evidence TO solenos_runtime';
            END IF;
        END
        $grant$;
    """))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql" or not sa.inspect(bind).has_table("quality_engine_evidence"):
        return
    bind.execute(sa.text("DROP TRIGGER IF EXISTS trg_quality_engine_evidence_append_only ON quality_engine_evidence"))
    bind.execute(sa.text("DROP POLICY IF EXISTS quality_engine_evidence_access_policy ON quality_engine_evidence"))
    bind.execute(sa.text("DROP FUNCTION IF EXISTS solenos_reject_quality_evidence_mutation()"))
    op.drop_table("quality_engine_evidence")
