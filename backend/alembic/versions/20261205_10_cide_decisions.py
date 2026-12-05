"""Extend canonical care decisions with immutable CIDE decision snapshots."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261205_10_cide_decisions"
down_revision = "20261205_09_learning_signal_review"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("CIDE decision persistence requires PostgreSQL.")
    inspector = inspect(bind)
    for table in ("care_decisions", "decision_outcomes"):
        if not inspector.has_table(table):
            raise RuntimeError(f"Required canonical table {table} is missing.")

    decision_columns = {column["name"] for column in inspector.get_columns("care_decisions")}
    additions = (
        ("decision_scope_key", sa.Column("decision_scope_key", sa.String(180), nullable=True)),
        ("decision_fingerprint", sa.Column("decision_fingerprint", sa.String(64), nullable=True)),
        ("decision_engine_version", sa.Column("decision_engine_version", sa.String(64), nullable=True)),
        ("classification", sa.Column("classification", sa.String(48), nullable=True)),
        ("urgency", sa.Column("urgency", sa.String(24), nullable=True)),
        ("severity", sa.Column("severity", sa.String(24), nullable=True)),
        ("confidence", sa.Column("confidence", sa.Float(), nullable=True)),
        ("baseline_comparison", sa.Column("baseline_comparison", sa.JSON(), nullable=True)),
        ("evidence_assessment", sa.Column("evidence_assessment", sa.JSON(), nullable=True)),
        ("temporal_assessment", sa.Column("temporal_assessment", sa.JSON(), nullable=True)),
        ("contextual_factors", sa.Column("contextual_factors", sa.JSON(), nullable=True)),
        ("known_information", sa.Column("known_information", sa.JSON(), nullable=True)),
        ("missing_information", sa.Column("missing_information", sa.JSON(), nullable=True)),
        ("conflicting_information", sa.Column("conflicting_information", sa.JSON(), nullable=True)),
        ("recommended_action", sa.Column("recommended_action", sa.Text(), nullable=True)),
        ("escalation_reason", sa.Column("escalation_reason", sa.Text(), nullable=True)),
        ("source_snapshot", sa.Column("source_snapshot", sa.JSON(), nullable=True)),
        ("supersedes_decision_id", sa.Column(
            "supersedes_decision_id", sa.String(36),
            sa.ForeignKey("care_decisions.id"), nullable=True,
        )),
    )
    for name, column in additions:
        if name not in decision_columns:
            op.add_column("care_decisions", column)

    outcome_columns = {column["name"] for column in inspector.get_columns("decision_outcomes")}
    for name, column in (
        ("event_type", sa.Column("event_type", sa.String(48), nullable=True)),
        ("idempotency_key", sa.Column("idempotency_key", sa.String(96), nullable=True)),
        ("response_payload", sa.Column("response_payload", sa.JSON(), nullable=True)),
        ("source_event_id", sa.Column(
            "source_event_id", sa.String(36),
            sa.ForeignKey("care_events.id", ondelete="SET NULL"), nullable=True,
        )),
    ):
        if name not in outcome_columns:
            op.add_column("decision_outcomes", column)

    decision_indexes = {item["name"] for item in inspect(bind).get_indexes("care_decisions")}
    if "ix_care_decisions_person_scope_created" not in decision_indexes:
        op.create_index("ix_care_decisions_person_scope_created", "care_decisions",
                        ["person_id", "decision_scope_key", "created_at"])
    if "ix_care_decisions_person_classification_created" not in decision_indexes:
        op.create_index("ix_care_decisions_person_classification_created", "care_decisions",
                        ["person_id", "classification", "created_at"])
    decision_uniques = {item["name"] for item in inspect(bind).get_unique_constraints("care_decisions")}
    if "uq_care_decisions_person_fingerprint" not in decision_uniques:
        op.create_unique_constraint("uq_care_decisions_person_fingerprint", "care_decisions",
                                    ["person_id", "decision_fingerprint"])

    outcome_indexes = {item["name"] for item in inspect(bind).get_indexes("decision_outcomes")}
    if "ix_decision_outcomes_person_decision_created" not in outcome_indexes:
        op.create_index("ix_decision_outcomes_person_decision_created", "decision_outcomes",
                        ["person_id", "decision_id", "created_at"])
    outcome_uniques = {item["name"] for item in inspect(bind).get_unique_constraints("decision_outcomes")}
    if "uq_decision_outcomes_person_decision_idem" not in outcome_uniques:
        op.create_unique_constraint("uq_decision_outcomes_person_decision_idem", "decision_outcomes",
                                    ["person_id", "decision_id", "idempotency_key"])

    op.execute("""
    CREATE OR REPLACE FUNCTION reject_cide_decision_mutation() RETURNS trigger AS $cide$$
    BEGIN
        IF OLD.decision_engine_version IS NOT NULL THEN
            RAISE EXCEPTION 'CIDE decisions are immutable; create a superseding decision';
        END IF;
        IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
        RETURN NEW;
    END;
    $$cide$ LANGUAGE plpgsql
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_cide_decisions_immutable ON care_decisions")
    op.execute("""
    CREATE TRIGGER trg_cide_decisions_immutable
    BEFORE UPDATE OR DELETE ON care_decisions
    FOR EACH ROW EXECUTE FUNCTION reject_cide_decision_mutation()
    """)
    op.execute("""
    CREATE OR REPLACE FUNCTION reject_decision_outcome_mutation() RETURNS trigger AS $cide$
    BEGIN
        IF OLD.event_type IS NOT NULL OR OLD.idempotency_key IS NOT NULL THEN
            RAISE EXCEPTION 'CIDE decision outcomes are append-only';
        END IF;
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END;
    $cide$ LANGUAGE plpgsql
    """)
    op.execute("""
    CREATE OR REPLACE FUNCTION reject_cide_truncate() RETURNS trigger AS $cide$
    BEGIN
        RAISE EXCEPTION 'CIDE decision history cannot be truncated';
    END;
    $cide$ LANGUAGE plpgsql
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_care_decisions_no_truncate ON care_decisions")
    op.execute("DROP TRIGGER IF EXISTS trg_decision_outcomes_no_truncate ON decision_outcomes")
    op.execute("""
    CREATE TRIGGER trg_care_decisions_no_truncate
    BEFORE TRUNCATE ON care_decisions
    FOR EACH STATEMENT EXECUTE FUNCTION reject_cide_truncate()
    """)
    op.execute("""
    CREATE TRIGGER trg_decision_outcomes_no_truncate
    BEFORE TRUNCATE ON decision_outcomes
    FOR EACH STATEMENT EXECUTE FUNCTION reject_cide_truncate()
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_decision_outcomes_append_only ON decision_outcomes")
    op.execute("""
    CREATE TRIGGER trg_decision_outcomes_append_only
    BEFORE UPDATE OR DELETE ON decision_outcomes
    FOR EACH ROW EXECUTE FUNCTION reject_decision_outcome_mutation()
    """)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("CIDE decision persistence requires PostgreSQL.")
    inspector = inspect(bind)
    if inspector.has_table("decision_outcomes"):
        count = bind.execute(sa.text(
            "SELECT COUNT(*) FROM decision_outcomes WHERE event_type IS NOT NULL OR idempotency_key IS NOT NULL"
        )).scalar() or 0
        if count:
            raise RuntimeError("Refusing to remove CIDE outcome history; export/reconcile it first.")
    if inspector.has_table("care_decisions"):
        count = bind.execute(sa.text(
            "SELECT COUNT(*) FROM care_decisions WHERE decision_engine_version IS NOT NULL"
        )).scalar() or 0
        if count:
            raise RuntimeError("Refusing to remove CIDE decisions; export/reconcile them first.")

    op.execute("DROP TRIGGER IF EXISTS trg_decision_outcomes_no_truncate ON decision_outcomes")
    op.execute("DROP TRIGGER IF EXISTS trg_care_decisions_no_truncate ON care_decisions")
    op.execute("DROP FUNCTION IF EXISTS reject_cide_truncate()")
    op.execute("DROP TRIGGER IF EXISTS trg_decision_outcomes_append_only ON decision_outcomes")
    op.execute("DROP FUNCTION IF EXISTS reject_decision_outcome_mutation()")
    op.execute("DROP TRIGGER IF EXISTS trg_cide_decisions_immutable ON care_decisions")
    op.execute("DROP FUNCTION IF EXISTS reject_cide_decision_mutation()")
    if "uq_decision_outcomes_person_decision_idem" in {item["name"] for item in inspect(bind).get_unique_constraints("decision_outcomes")}:
        op.drop_constraint("uq_decision_outcomes_person_decision_idem", "decision_outcomes", type_="unique")
    if "ix_decision_outcomes_person_decision_created" in {item["name"] for item in inspect(bind).get_indexes("decision_outcomes")}:
        op.drop_index("ix_decision_outcomes_person_decision_created", table_name="decision_outcomes")
    if "uq_care_decisions_person_fingerprint" in {item["name"] for item in inspect(bind).get_unique_constraints("care_decisions")}:
        op.drop_constraint("uq_care_decisions_person_fingerprint", "care_decisions", type_="unique")
    for name in ("ix_care_decisions_person_scope_created", "ix_care_decisions_person_classification_created"):
        if name in {item["name"] for item in inspect(bind).get_indexes("care_decisions")}:
            op.drop_index(name, table_name="care_decisions")
    for name in (
        "supersedes_decision_id", "source_snapshot", "escalation_reason", "recommended_action",
        "conflicting_information", "missing_information", "known_information", "contextual_factors",
        "temporal_assessment", "evidence_assessment", "baseline_comparison", "confidence",
        "severity", "urgency", "classification", "decision_engine_version", "decision_fingerprint",
        "decision_scope_key",
    ):
        if name in {column["name"] for column in inspect(bind).get_columns("care_decisions")}:
            op.drop_column("care_decisions", name)
    for name in ("source_event_id", "response_payload", "idempotency_key", "event_type"):
        if name in {column["name"] for column in inspect(bind).get_columns("decision_outcomes")}:
            op.drop_column("decision_outcomes", name)
