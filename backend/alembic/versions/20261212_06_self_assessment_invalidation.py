"""Persist event-driven invalidation for caregiver-scoped assessment snapshots.

The existing care-state revision stream and consented caregiver adaptation
telemetry are the invalidation sources. This migration adds no new event
producer and never mutates accepted care facts.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261212_06_self_assessment_invalidation"
down_revision = "20261212_05_cuaf_jsonb_guard"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Self-assessment invalidation requires PostgreSQL.")

    inspector = sa.inspect(bind)
    if not inspector.has_table("self_assessment_snapshots"):
        raise RuntimeError("Self-assessment snapshots must exist before invalidation is enabled.")

    columns = {item["name"] for item in inspector.get_columns("self_assessment_snapshots")}
    if "invalidated_at" not in columns:
        op.add_column(
            "self_assessment_snapshots",
            sa.Column("invalidated_at", sa.DateTime(timezone=True), nullable=True),
        )
    if "invalidation_reason" not in columns:
        op.add_column(
            "self_assessment_snapshots",
            sa.Column("invalidation_reason", sa.String(120), nullable=True),
        )

    if not inspector.has_table("self_assessment_invalidation_events"):
        op.create_table(
            "self_assessment_invalidation_events",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("person_id", sa.String(36), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(36), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=True),
            sa.Column("source_table", sa.String(80), nullable=False),
            sa.Column("source_record_id", sa.String(128), nullable=True),
            sa.Column("change_kind", sa.String(16), nullable=False),
            sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("change_kind IN ('INSERT','UPDATE','DELETE')", name="ck_self_assessment_invalidation_change_kind"),
        )
    event_indexes = {item["name"] for item in sa.inspect(bind).get_indexes("self_assessment_invalidation_events")}
    if "ix_self_assessment_invalidation_person_time" not in event_indexes:
        op.create_index(
            "ix_self_assessment_invalidation_person_time",
            "self_assessment_invalidation_events", ["person_id", "occurred_at"],
        )
    if "ix_self_assessment_invalidation_scope_time" not in event_indexes:
        op.create_index(
            "ix_self_assessment_invalidation_scope_time",
            "self_assessment_invalidation_events", ["person_id", "caregiver_id", "occurred_at"],
        )

    bind.execute(sa.text("ALTER TABLE self_assessment_invalidation_events ENABLE ROW LEVEL SECURITY"))
    bind.execute(sa.text("ALTER TABLE self_assessment_invalidation_events FORCE ROW LEVEL SECURITY"))
    bind.execute(sa.text(
        "DROP POLICY IF EXISTS self_assessment_invalidation_events_scope_policy ON self_assessment_invalidation_events"
    ))
    bind.execute(sa.text("""
        DO $grant$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'solenos_runtime') THEN
                EXECUTE 'GRANT SELECT, INSERT ON TABLE self_assessment_snapshots TO solenos_runtime';
                EXECUTE 'GRANT UPDATE (invalidated_at, invalidation_reason) ON TABLE self_assessment_snapshots TO solenos_runtime';
                EXECUTE 'GRANT SELECT, INSERT ON TABLE self_assessment_invalidation_events TO solenos_runtime';
            END IF;
        END
        $grant$;
    """))

    bind.execute(sa.text("""
        CREATE POLICY self_assessment_invalidation_events_scope_policy
            ON self_assessment_invalidation_events
            USING (
                person_id = NULLIF(current_setting('app.current_person_id', true), '')
                AND (caregiver_id IS NULL OR caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), ''))
            )
            WITH CHECK (
                person_id = NULLIF(current_setting('app.current_person_id', true), '')
                AND (caregiver_id IS NULL OR caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), ''))
            )
    """))

    indexes = {item["name"] for item in sa.inspect(bind).get_indexes("self_assessment_snapshots")}
    if "ix_self_assessment_scope_invalidation" not in indexes:
        op.create_index(
            "ix_self_assessment_scope_invalidation",
            "self_assessment_snapshots",
            ["person_id", "caregiver_id", "invalidated_at"],
        )

    # The snapshot table contains caregiver-private assessment evidence. Enforce
    # the same transaction-local SCAL identity as the underlying LCR sources.
    bind.execute(sa.text("ALTER TABLE self_assessment_snapshots ENABLE ROW LEVEL SECURITY"))
    bind.execute(sa.text("ALTER TABLE self_assessment_snapshots FORCE ROW LEVEL SECURITY"))
    if sa.inspect(bind).has_table("self_assessment_invalidation_events"):
        bind.execute(sa.text(
            "DROP POLICY IF EXISTS self_assessment_invalidation_events_scope_policy ON self_assessment_invalidation_events"
        ))
        op.drop_table("self_assessment_invalidation_events")
    bind.execute(sa.text(
        "DROP POLICY IF EXISTS self_assessment_snapshots_scope_policy ON self_assessment_snapshots"
    ))
    bind.execute(sa.text("""
        CREATE POLICY self_assessment_snapshots_scope_policy
            ON self_assessment_snapshots
            USING (
                person_id = NULLIF(current_setting('app.current_person_id', true), '')
                AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
            )
            WITH CHECK (
                person_id = NULLIF(current_setting('app.current_person_id', true), '')
                AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
            )
    """))

    # Triggers only invalidate the current caregiver's own snapshot. A shared
    # LCR revision is also detected by GET /latest for other caregivers through
    # the canonical care_state_revisions cursor, without bypassing RLS.
    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION solenos_invalidate_self_assessment_snapshot()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $function$
        DECLARE
            row_data jsonb;
            event_person_id text;
            event_at timestamptz;
            actor_caregiver_id text;
            event_caregiver_id text;
        BEGIN
            IF TG_OP = 'DELETE' THEN
                row_data := to_jsonb(OLD);
            ELSE
                row_data := to_jsonb(NEW);
            END IF;
            event_person_id := row_data->>'person_id';
            actor_caregiver_id := NULLIF(current_setting('app.current_caregiver_id', true), '');
            -- Database arrival time, not caregiver event time, invalidates
            -- snapshots. This also catches late-arriving and backdated records.
            event_at := clock_timestamp();

            IF event_person_id IS NULL
               OR (TG_ARGV[1] <> 'shared' AND actor_caregiver_id IS NULL) THEN
                IF TG_OP = 'DELETE' THEN RETURN OLD; ELSE RETURN NEW; END IF;
            END IF;

            -- Usage telemetry is an improvement signal only while the
            -- caregiver's explicit data-improvement consent is active.
            IF TG_TABLE_NAME = 'product_usage_events' AND NOT EXISTS (
                SELECT 1 FROM caregiver_consents consent
                WHERE consent.person_id = event_person_id
                  AND consent.caregiver_id = actor_caregiver_id
                  AND consent.revoked_at IS NULL
                  AND consent.data_improvement_consent IS TRUE
                  AND consent.medical_disclaimer_acknowledged IS TRUE
                  AND consent.privacy_model_acknowledged IS TRUE
                  AND consent.multi_caregiver_acknowledged IS TRUE
                  AND consent.no_advertising_acknowledged IS TRUE
            ) THEN
                IF TG_OP = 'DELETE' THEN RETURN OLD; ELSE RETURN NEW; END IF;
            END IF;

            event_caregiver_id := CASE
                WHEN TG_ARGV[1] = 'shared' THEN NULL
                ELSE actor_caregiver_id
            END;
            INSERT INTO self_assessment_invalidation_events (
                id, person_id, caregiver_id, source_table, source_record_id,
                change_kind, occurred_at
            ) VALUES (
                gen_random_uuid()::text, event_person_id, event_caregiver_id,
                TG_TABLE_NAME, row_data->>'id', TG_OP, event_at
            );

            IF actor_caregiver_id IS NOT NULL THEN
                UPDATE self_assessment_snapshots
                SET invalidated_at = event_at,
                    invalidation_reason = TG_ARGV[0]
                WHERE person_id = event_person_id
                  AND caregiver_id = actor_caregiver_id
                  AND assessed_at < event_at
                  AND invalidated_at IS NULL;
            END IF;

            IF TG_OP = 'DELETE' THEN RETURN OLD; ELSE RETURN NEW; END IF;
        END;
        $function$;
    """))

    triggers = (
        ("trg_self_assessment_invalidate_care_revision", "care_state_revisions", "AFTER INSERT OR DELETE", "care_state_revision", "shared"),
        ("trg_self_assessment_invalidate_adaptation_event", "caregiver_adaptation_events", "AFTER INSERT OR DELETE", "caregiver_adaptation_event", "private"),
        ("trg_self_assessment_invalidate_adaptation_profile", "caregiver_adaptation_profiles", "AFTER INSERT OR UPDATE OR DELETE", "caregiver_adaptation_profile", "private"),
        ("trg_self_assessment_invalidate_workflow_baseline", "caregiver_workflow_baselines", "AFTER INSERT OR UPDATE OR DELETE", "caregiver_workflow_baseline", "private"),
        ("trg_self_assessment_invalidate_product_usage", "product_usage_events", "AFTER INSERT OR UPDATE OR DELETE", "consented_product_usage_event", "private"),
        ("trg_self_assessment_invalidate_consent", "caregiver_consents", "AFTER INSERT OR UPDATE OR DELETE", "caregiver_consent_changed", "private"),
    )
    for trigger_name, table_name, timing, reason, scope_kind in triggers:
        if not sa.inspect(bind).has_table(table_name):
            raise RuntimeError(f"Required invalidation source table is missing: {table_name}")
        bind.execute(sa.text(f"DROP TRIGGER IF EXISTS {trigger_name} ON {table_name}"))
        bind.execute(sa.text(
            f"CREATE TRIGGER {trigger_name} {timing} ON {table_name} "
            f"FOR EACH ROW EXECUTE FUNCTION solenos_invalidate_self_assessment_snapshot('{reason}', '{scope_kind}')"
        ))

    # The revision stream is the primary shared-care invalidation cursor. These
    # direct source triggers cover persisted LCR changes that may not yet emit a
    # CareStateRevision, including late-arriving evidence and document lifecycle.
    direct_sources = (
        "living_care_records", "care_events", "evidence", "evidence_review_records",
        "evidence_claim_assessments", "evidence_freshness_assessments",
        "evidence_completeness_assessments", "evidence_observations", "care_facts",
        "capture_analyses", "care_assertions", "care_decisions", "decision_outcomes",
        "care_action_outcomes", "care_delta_runs", "open_loop_events",
        "open_loop_occurrences", "open_loop_dependencies", "caregiver_handoffs",
        "care_timeline_entries", "contradictions", "contradiction_resolution_events",
        "care_uncertainties", "uncertainty_assessments", "care_missing_information",
        "open_questions", "open_question_answer_events", "open_question_review_events",
        "open_loop_records", "open_loop_intelligence", "information_gaps",
        "care_follow_up_links", "care_reconciliation_records", "care_conflicts",
        "record_provenance", "caregiver_observations", "caregiver_contexts",
        "caregiver_perspectives", "corrections", "appointments",
        "appointment_workspace_records", "appointment_workspace_revisions",
    )
    for table_name in direct_sources:
        if not sa.inspect(bind).has_table(table_name):
            continue
        columns = {item["name"] for item in sa.inspect(bind).get_columns(table_name)}
        if "person_id" not in columns:
            continue
        trigger_name = f"trg_sa_inv_{table_name}"
        bind.execute(sa.text(f"DROP TRIGGER IF EXISTS {trigger_name} ON {table_name}"))
        bind.execute(sa.text(
            f"CREATE TRIGGER {trigger_name} AFTER INSERT OR UPDATE OR DELETE ON {table_name} "
            f"FOR EACH ROW EXECUTE FUNCTION solenos_invalidate_self_assessment_snapshot('lcr_source:{table_name}', '{'private' if table_name in {'caregiver_contexts', 'caregiver_perspectives'} else 'shared'}')"
        ))


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for trigger_name, table_name in (
        ("trg_self_assessment_invalidate_care_revision", "care_state_revisions"),
        ("trg_self_assessment_invalidate_adaptation_event", "caregiver_adaptation_events"),
        ("trg_self_assessment_invalidate_adaptation_profile", "caregiver_adaptation_profiles"),
        ("trg_self_assessment_invalidate_workflow_baseline", "caregiver_workflow_baselines"),
        ("trg_self_assessment_invalidate_product_usage", "product_usage_events"),
        ("trg_self_assessment_invalidate_consent", "caregiver_consents"),
    ):
        if sa.inspect(bind).has_table(table_name):
            bind.execute(sa.text(f"DROP TRIGGER IF EXISTS {trigger_name} ON {table_name}"))
    direct_sources = (
        "living_care_records", "care_events", "evidence", "evidence_review_records",
        "evidence_claim_assessments", "evidence_freshness_assessments",
        "evidence_completeness_assessments", "evidence_observations", "care_facts",
        "capture_analyses", "care_assertions", "care_decisions", "decision_outcomes",
        "care_action_outcomes", "care_delta_runs", "open_loop_events",
        "open_loop_occurrences", "open_loop_dependencies", "caregiver_handoffs",
        "care_timeline_entries", "contradictions", "contradiction_resolution_events",
        "care_uncertainties", "uncertainty_assessments", "care_missing_information",
        "open_questions", "open_question_answer_events", "open_question_review_events",
        "open_loop_records", "open_loop_intelligence", "information_gaps",
        "care_follow_up_links", "care_reconciliation_records", "care_conflicts",
        "record_provenance", "caregiver_observations", "caregiver_contexts",
        "caregiver_perspectives", "corrections", "appointments",
        "appointment_workspace_records", "appointment_workspace_revisions",
    )
    for table_name in direct_sources:
        if sa.inspect(bind).has_table(table_name):
            bind.execute(sa.text(f"DROP TRIGGER IF EXISTS trg_sa_inv_{table_name} ON {table_name}"))
    bind.execute(sa.text("DROP FUNCTION IF EXISTS solenos_invalidate_self_assessment_snapshot()"))
    bind.execute(sa.text(
        "DROP POLICY IF EXISTS self_assessment_snapshots_scope_policy ON self_assessment_snapshots"
    ))
    bind.execute(sa.text(
        "ALTER TABLE self_assessment_snapshots DISABLE ROW LEVEL SECURITY"
    ))
    indexes = {item["name"] for item in sa.inspect(bind).get_indexes("self_assessment_snapshots")}
    if "ix_self_assessment_scope_invalidation" in indexes:
        op.drop_index("ix_self_assessment_scope_invalidation", table_name="self_assessment_snapshots")
    columns = {item["name"] for item in sa.inspect(bind).get_columns("self_assessment_snapshots")}
    if "invalidation_reason" in columns:
        op.drop_column("self_assessment_snapshots", "invalidation_reason")
    if "invalidated_at" in columns:
        op.drop_column("self_assessment_snapshots", "invalidated_at")
