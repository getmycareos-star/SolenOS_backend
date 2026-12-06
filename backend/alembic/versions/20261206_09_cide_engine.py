"""Add governed decision snapshots and append-only outcomes for CIDE."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261206_09_cide_engine"
down_revision = "20261206_08_merge_coordination_heads"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("CIDE decision persistence requires PostgreSQL.")
    inspector = inspect(bind)
    for table in ("care_decisions", "decision_outcomes"):
        if not inspector.has_table(table):
            raise RuntimeError(f"Required canonical table {table} is missing.")

    decision_columns = {column["name"] for column in inspector.get_columns("care_decisions")}
    decision_additions = (
        ("decision_scope_key", sa.String(180)),
        ("decision_fingerprint", sa.String(64)),
        ("decision_engine_version", sa.String(64)),
        ("classification", sa.String(48)),
        ("urgency", sa.String(24)),
        ("severity", sa.String(32)),
        ("confidence", sa.Float()),
        ("baseline_comparison", sa.JSON()),
        ("evidence_assessment", sa.JSON()),
        ("temporal_assessment", sa.JSON()),
        ("contextual_factors", sa.JSON()),
        ("known_information", sa.JSON()),
        ("missing_information", sa.JSON()),
        ("conflicting_information", sa.JSON()),
        ("recommended_action", sa.Text()),
        ("escalation_reason", sa.Text()),
        ("source_snapshot", sa.JSON()),
    )
    for name, column_type in decision_additions:
        if name not in decision_columns:
            op.add_column("care_decisions", sa.Column(name, column_type, nullable=True))
    if "supersedes_decision_id" not in decision_columns:
        op.add_column(
            "care_decisions",
            sa.Column(
                "supersedes_decision_id", sa.String(36),
                sa.ForeignKey("care_decisions.id"), nullable=True,
            ),
        )

    outcome_columns = {column["name"] for column in inspector.get_columns("decision_outcomes")}
    for name, column in (
        ("cide_event_type", sa.Column("cide_event_type", sa.String(48), nullable=True)),
        ("cide_idempotency_key", sa.Column("cide_idempotency_key", sa.String(96), nullable=True)),
        ("cide_response_payload", sa.Column("cide_response_payload", sa.JSON(), nullable=True)),
    ):
        if name not in outcome_columns:
            op.add_column("decision_outcomes", column)

    indexes = {item["name"] for item in inspect(bind).get_indexes("care_decisions")}
    if "ix_care_decisions_person_scope_created" not in indexes:
        op.create_index("ix_care_decisions_person_scope_created", "care_decisions",
                        ["person_id", "decision_scope_key", "created_at"])
    if "ix_care_decisions_person_classification_created" not in indexes:
        op.create_index("ix_care_decisions_person_classification_created", "care_decisions",
                        ["person_id", "classification", "created_at"])
    unique_indexes = {item["name"] for item in inspect(bind).get_indexes("care_decisions")}
    unique_constraints = {item["name"] for item in inspect(bind).get_unique_constraints("care_decisions")}
    if "uq_care_decisions_person_fingerprint" not in unique_indexes | unique_constraints:
        op.create_unique_constraint("uq_care_decisions_person_fingerprint", "care_decisions",
                                    ["person_id", "decision_fingerprint"])

    outcome_indexes = {item["name"] for item in inspect(bind).get_indexes("decision_outcomes")}
    outcome_uniques = {item["name"] for item in inspect(bind).get_unique_constraints("decision_outcomes")}
    if "ix_decision_outcomes_person_decision_created" not in outcome_indexes:
        op.create_index("ix_decision_outcomes_person_decision_created", "decision_outcomes",
                        ["person_id", "decision_id", "created_at"])
    if "uq_decision_outcomes_person_decision_cide_key" not in outcome_indexes | outcome_uniques:
        op.create_unique_constraint("uq_decision_outcomes_person_decision_cide_key", "decision_outcomes",
                                    ["person_id", "decision_id", "cide_idempotency_key"])

    op.execute("""
    CREATE OR REPLACE FUNCTION reject_cide_decision_mutation() RETURNS trigger AS $$
    BEGIN
        IF OLD.decision_engine_version IS NOT NULL THEN
            RAISE EXCEPTION 'CIDE decisions are immutable; create a superseding decision';
        END IF;
        IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_cide_decisions_immutable ON care_decisions")
    op.execute("""
    CREATE TRIGGER trg_cide_decisions_immutable
    BEFORE UPDATE OR DELETE ON care_decisions
    FOR EACH ROW EXECUTE FUNCTION reject_cide_decision_mutation()
    """)
    op.execute("""
    CREATE OR REPLACE FUNCTION reject_cide_outcome_mutation() RETURNS trigger AS $$
    BEGIN
        IF OLD.cide_event_type IS NOT NULL THEN
            RAISE EXCEPTION 'CIDE outcomes are append-only';
        END IF;
        IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_cide_outcomes_append_only ON decision_outcomes")
    op.execute("""
    CREATE TRIGGER trg_cide_outcomes_append_only
    BEFORE UPDATE OR DELETE ON decision_outcomes
    FOR EACH ROW EXECUTE FUNCTION reject_cide_outcome_mutation()
    """)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("CIDE decision persistence requires PostgreSQL.")
    inspector = inspect(bind)
    if inspector.has_table("care_decisions"):
        count = bind.execute(sa.text(
            "SELECT COUNT(*) FROM care_decisions WHERE decision_engine_version IS NOT NULL"
        )).scalar() or 0
        if count:
            raise RuntimeError("Refusing to remove CIDE decision history; export/reconcile it first.")
    if inspector.has_table("decision_outcomes"):
        count = bind.execute(sa.text(
            "SELECT COUNT(*) FROM decision_outcomes WHERE cide_event_type IS NOT NULL"
        )).scalar() or 0
        if count:
            raise RuntimeError("Refusing to remove CIDE outcome history; export/reconcile it first.")

    op.execute("DROP TRIGGER IF EXISTS trg_cide_outcomes_append_only ON decision_outcomes")
    op.execute("DROP FUNCTION IF EXISTS reject_cide_outcome_mutation()")
    op.execute("DROP TRIGGER IF EXISTS trg_cide_decisions_immutable ON care_decisions")
    op.execute("DROP FUNCTION IF EXISTS reject_cide_decision_mutation()")

    if "uq_decision_outcomes_person_decision_cide_key" in {
        item["name"] for item in inspect(bind).get_unique_constraints("decision_outcomes")
    }:
        op.drop_constraint(
            "uq_decision_outcomes_person_decision_cide_key",
            "decision_outcomes", type_="unique",
        )
    if "ix_decision_outcomes_person_decision_created" in {
        item["name"] for item in inspect(bind).get_indexes("decision_outcomes")
    }:
        op.drop_index("ix_decision_outcomes_person_decision_created", table_name="decision_outcomes")
    if "uq_care_decisions_person_fingerprint" in {
        item["name"] for item in inspect(bind).get_unique_constraints("care_decisions")
    }:
        op.drop_constraint("uq_care_decisions_person_fingerprint", "care_decisions", type_="unique")
    for name in ("ix_care_decisions_person_scope_created", "ix_care_decisions_person_classification_created"):
        if name in {item["name"] for item in inspect(bind).get_indexes("care_decisions")}:
            op.drop_index(name, table_name="care_decisions")

    for name in (
        "supersedes_decision_id", "source_snapshot", "escalation_reason", "recommended_action",
        "conflicting_information", "missing_information", "known_information", "contextual_factors",
        "temporal_assessment", "evidence_assessment", "baseline_comparison", "confidence",
        "severity", "urgency", "classification", "decision_engine_version",
        "decision_fingerprint", "decision_scope_key",
    ):
        if name in {column["name"] for column in inspect(bind).get_columns("care_decisions")}:
            op.drop_column("care_decisions", name)
    for name in ("cide_response_payload", "cide_idempotency_key", "cide_event_type"):
        if name in {column["name"] for column in inspect(bind).get_columns("decision_outcomes")}:
            op.drop_column("decision_outcomes", name)
