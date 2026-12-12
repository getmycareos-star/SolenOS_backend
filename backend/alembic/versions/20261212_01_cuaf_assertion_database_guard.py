"""Enforce CUAF authorization at the PostgreSQL care-assertion boundary."""
from alembic import op
import sqlalchemy as sa

revision = "20261212_01_cuaf_assertion_database_guard"
down_revision = "20261211_02_task_context_expectations"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("CUAF assertion enforcement requires PostgreSQL.")

    inspector = sa.inspect(bind)
    required = {
        "care_assertions", "cuaf_action_proposals", "cuaf_authorizations",
        "cuaf_assertion_write_receipts",
    }
    missing = required - set(inspector.get_table_names())
    if "cuaf_assertion_write_receipts" in missing:
        op.create_table(
            "cuaf_assertion_write_receipts",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("authorization_id", sa.String(36), sa.ForeignKey("cuaf_authorizations.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("proposal_id", sa.String(36), sa.ForeignKey("cuaf_action_proposals.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("assertion_id", sa.String(), nullable=False),
            sa.Column("mutation_kind", sa.String(16), nullable=False),
            sa.Column("operation", sa.String(120), nullable=False),
            sa.Column("payload_sha256", sa.String(64), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint(
                "authorization_id", "assertion_id", "mutation_kind",
                name="uq_cuaf_assertion_write_authorization_target",
            ),
        )
    if missing - {"cuaf_assertion_write_receipts"}:
        raise RuntimeError("CUAF assertion enforcement prerequisites are missing: " + ", ".join(sorted(missing - {"cuaf_assertion_write_receipts"})))

    columns = {item["name"] for item in sa.inspect(bind).get_columns("care_assertions")}
    if "cuaf_authorization_id" not in columns:
        op.add_column(
            "care_assertions",
            sa.Column("cuaf_authorization_id", sa.String(36), nullable=True),
        )
    foreign_keys = {item.get("name") for item in sa.inspect(bind).get_foreign_keys("care_assertions")}
    if "fk_care_assertions_cuaf_authorization" not in foreign_keys:
        op.create_foreign_key(
            "fk_care_assertions_cuaf_authorization",
            "care_assertions", "cuaf_authorizations",
            ["cuaf_authorization_id"], ["id"], ondelete="RESTRICT",
        )
    indexes = {item["name"] for item in sa.inspect(bind).get_indexes("care_assertions")}
    if "ix_care_assertions_cuaf_authorization_id" not in indexes:
        op.create_index(
            "ix_care_assertions_cuaf_authorization_id",
            "care_assertions", ["cuaf_authorization_id"],
        )

    receipt_indexes = {item["name"] for item in sa.inspect(bind).get_indexes("cuaf_assertion_write_receipts")}
    if "ix_cuaf_assertion_write_person_created" not in receipt_indexes:
        op.create_index(
            "ix_cuaf_assertion_write_person_created",
            "cuaf_assertion_write_receipts", ["person_id", "created_at"],
        )

    bind.execute(sa.text("ALTER TABLE cuaf_assertion_write_receipts ENABLE ROW LEVEL SECURITY"))
    bind.execute(sa.text("ALTER TABLE cuaf_assertion_write_receipts FORCE ROW LEVEL SECURITY"))
    bind.execute(sa.text("DROP POLICY IF EXISTS cuaf_assertion_write_receipts_scope ON cuaf_assertion_write_receipts"))
    bind.execute(sa.text("""
        CREATE POLICY cuaf_assertion_write_receipts_scope
        ON cuaf_assertion_write_receipts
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
        CREATE OR REPLACE FUNCTION reject_cuaf_assertion_write_receipt_mutation()
        RETURNS trigger AS $cuaf$
        BEGIN
            RAISE EXCEPTION 'CUAF assertion write receipts are append-only';
        END;
        $cuaf$ LANGUAGE plpgsql
    """))
    bind.execute(sa.text("DROP TRIGGER IF EXISTS trg_cuaf_assertion_write_receipts_immutable ON cuaf_assertion_write_receipts"))
    bind.execute(sa.text("""
        CREATE TRIGGER trg_cuaf_assertion_write_receipts_immutable
        BEFORE UPDATE OR DELETE ON cuaf_assertion_write_receipts
        FOR EACH ROW EXECUTE FUNCTION reject_cuaf_assertion_write_receipt_mutation()
    """))
    bind.execute(sa.text("DROP TRIGGER IF EXISTS trg_cuaf_assertion_write_receipts_no_truncate ON cuaf_assertion_write_receipts"))
    bind.execute(sa.text("""
        CREATE TRIGGER trg_cuaf_assertion_write_receipts_no_truncate
        BEFORE TRUNCATE ON cuaf_assertion_write_receipts
        FOR EACH STATEMENT EXECUTE FUNCTION reject_cuaf_assertion_write_receipt_mutation()
    """))

    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION enforce_cuaf_care_assertion_mutation()
        RETURNS trigger AS $cuaf$
        DECLARE
            authorization_row cuaf_authorizations%ROWTYPE;
            proposal_row cuaf_action_proposals%ROWTYPE;
            authorization_id text;
            operation_name text;
            mutation_name text;
            used_writes integer;
            allowed_writes integer;
            payload_json jsonb;
        BEGIN
            -- Only referential cascades may remove assertion rows during an
            -- approved privacy erasure. Every direct mutation requires a fully
            -- bound caregiver request, including inserts and updates.
            IF TG_OP = 'DELETE' AND pg_trigger_depth() > 1 THEN
                RETURN OLD;
            END IF;

            IF NULLIF(current_setting('app.current_person_id', true), '') IS NULL
               OR NULLIF(current_setting('app.current_caregiver_id', true), '') IS NULL THEN
                RAISE EXCEPTION 'A scoped caregiver identity is required for every care assertion mutation';
            END IF;

            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Care assertions cannot be physically deleted; use an explicitly authorized withdrawal';
            END IF;

            IF NEW.person_id IS DISTINCT FROM NULLIF(current_setting('app.current_person_id', true), '') THEN
                RAISE EXCEPTION 'Care assertion mutation is outside the active care-recipient scope';
            END IF;

            authorization_id := NEW.cuaf_authorization_id::text;
            IF authorization_id IS NULL OR authorization_id = '' THEN
                RAISE EXCEPTION 'CUAF authorization is required for every care assertion mutation';
            END IF;

            SELECT * INTO authorization_row
            FROM cuaf_authorizations
            WHERE id = authorization_id
              AND decision = 'approved'
              AND person_id = NEW.person_id
              AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
            FOR UPDATE;

            IF authorization_row.id IS NULL THEN
                RAISE EXCEPTION 'The CUAF authorization is missing, rejected, expired, or outside this caregiver scope';
            END IF;

            SELECT * INTO proposal_row
            FROM cuaf_action_proposals
            WHERE id = authorization_row.proposal_id
              AND person_id = NEW.person_id
              AND caregiver_id = authorization_row.caregiver_id
              AND status = 'approved'
            FOR UPDATE;

            IF proposal_row.id IS NULL
               OR proposal_row.payload_sha256 <> authorization_row.approved_payload_sha256
               OR proposal_row.expires_at <= now()
               OR (authorization_row.expires_at IS NOT NULL AND authorization_row.expires_at <= now()) THEN
                RAISE EXCEPTION 'The approved CUAF action is stale or no longer executable';
            END IF;

            operation_name := proposal_row.operation;
            payload_json := proposal_row.payload::jsonb;

            -- Keep raw-SQL writes inside the same epistemic and actor boundary
            -- as create_assertion(). A valid approval is not permission to
            -- self-certify a report or attribute it to another caregiver.
            -- Actor attribution is never caller-controlled, including on UPDATE.
            IF NEW.created_by_caregiver_id IS NOT NULL
               AND NEW.created_by_caregiver_id <> authorization_row.caregiver_id THEN
                RAISE EXCEPTION 'A care assertion cannot be attributed to another caregiver';
            END IF;
            IF NEW.updated_by_caregiver_id IS NOT NULL
               AND NEW.updated_by_caregiver_id <> authorization_row.caregiver_id THEN
                RAISE EXCEPTION 'A care assertion update cannot be attributed to another caregiver';
            END IF;

            IF TG_OP = 'INSERT' THEN
                IF NEW.epistemic_state IN ('verified', 'conflicting', 'missing') THEN
                    RAISE EXCEPTION 'A CUAF assertion cannot self-assign a verified or derived epistemic state';
                END IF;
                IF NEW.assertion_status NOT IN ('reported', 'accepted', 'review_required', 'caregiver_reviewed') THEN
                    RAISE EXCEPTION 'The requested initial assertion status is not permitted';
                END IF;
                IF NEW.is_baseline IS TRUE
                   AND payload_json->>'is_baseline' IS DISTINCT FROM 'true' THEN
                    RAISE EXCEPTION 'Baseline designation must be explicitly included in the approved CUAF payload';
                END IF;
                IF NEW.epistemic_state = 'inferred' AND NEW.source_proposal_id IS NULL THEN
                    RAISE EXCEPTION 'An inferred assertion requires its persisted source proposal';
                END IF;
                IF NEW.epistemic_state = 'observed'
                   AND (NEW.observed_at IS NULL
                        OR (COALESCE(NEW.source_text, '') = '' AND COALESCE(NEW.evidence_ids, '[]')::jsonb = '[]'::jsonb)) THEN
                    RAISE EXCEPTION 'An observed assertion requires a timestamp and source evidence';
                END IF;
            END IF;
            IF NEW.person_id::text <> NULLIF(current_setting('app.current_person_id', true), '')
               OR authorization_row.caregiver_id::text <> NULLIF(current_setting('app.current_caregiver_id', true), '') THEN
                RAISE EXCEPTION 'CUAF authorization identity does not match the active care-record scope';
            END IF;

            IF TG_OP = 'INSERT' THEN
                mutation_name := 'insert';
                IF operation_name NOT IN ('lcr.assertion.create', 'lcr.assertion.correct', 'document.candidate.accept') THEN
                    RAISE EXCEPTION 'This CUAF operation cannot create a care assertion';
                END IF;
                IF payload_json->>'asserted_value' IS NULL
                   OR payload_json->>'asserted_value' IS DISTINCT FROM NEW.asserted_value
                   OR payload_json->>'subject_id' IS DISTINCT FROM NEW.subject_id
                   OR payload_json->>'subject_type' IS DISTINCT FROM NEW.subject_type
                   OR payload_json->>'field' IS DISTINCT FROM NEW.field
                   OR payload_json->>'assertion_kind' IS DISTINCT FROM NEW.assertion_kind THEN
                    RAISE EXCEPTION 'The persisted assertion does not match the exact approved CUAF payload';
                END IF;
                IF payload_json->>'source_event_id' IS DISTINCT FROM NEW.source_event_id THEN
                    RAISE EXCEPTION 'The assertion source event differs from the approved CUAF payload';
                END IF;
                IF payload_json->>'source_message_id' IS DISTINCT FROM NEW.source_message_id THEN
                    RAISE EXCEPTION 'The assertion source message differs from the approved CUAF payload';
                END IF;
                IF COALESCE(payload_json->>'source_proposal_id', payload_json->>'proposal_id')
                   IS DISTINCT FROM NEW.source_proposal_id THEN
                    RAISE EXCEPTION 'The assertion source proposal differs from the approved CUAF payload';
                END IF;
                IF payload_json->>'source_conversation_id' IS DISTINCT FROM NEW.source_conversation_id THEN
                    RAISE EXCEPTION 'The assertion source conversation differs from the approved CUAF payload';
                END IF;
                IF NEW.source_proposal_id IS NOT NULL
                   AND payload_json->>'source_proposal_id' IS DISTINCT FROM NEW.source_proposal_id THEN
                    RAISE EXCEPTION 'The assertion source proposal differs from the approved CUAF payload';
                END IF;
                IF NEW.source_conversation_id IS NOT NULL
                   AND payload_json->>'source_conversation_id' IS DISTINCT FROM NEW.source_conversation_id THEN
                    RAISE EXCEPTION 'The assertion source conversation differs from the approved CUAF payload';
                END IF;
                IF payload_json ? 'epistemic_state'
                   AND payload_json->>'epistemic_state' IS DISTINCT FROM NEW.epistemic_state THEN
                    RAISE EXCEPTION 'The assertion epistemic state differs from the approved CUAF payload';
                END IF;
                IF payload_json ? 'assertion_status'
                   AND payload_json->>'assertion_status' IS DISTINCT FROM NEW.assertion_status THEN
                    RAISE EXCEPTION 'The assertion review status differs from the approved CUAF payload';
                END IF;
                IF payload_json ? 'event_time_text'
                   AND payload_json->>'event_time_text' IS DISTINCT FROM NEW.event_time_text THEN
                    RAISE EXCEPTION 'The assertion event-time description differs from the approved CUAF payload';
                END IF;
                IF COALESCE(
                       payload_json->'evidence_ids',
                       CASE WHEN payload_json->>'source_evidence_id' IS NOT NULL
                            THEN jsonb_build_array(payload_json->>'source_evidence_id')
                            ELSE '[]'::jsonb END
                   ) IS DISTINCT FROM COALESCE(NEW.evidence_ids, '[]')::jsonb THEN
                    RAISE EXCEPTION 'The assertion evidence set differs from the approved CUAF payload';
                END IF;
                IF payload_json ? 'source_evidence_id'
                   AND NOT (COALESCE(NEW.evidence_ids, '[]')::jsonb @> jsonb_build_array(payload_json->>'source_evidence_id')) THEN
                    RAISE EXCEPTION 'The assertion is missing the approved source evidence';
                END IF;
            ELSIF TG_OP = 'UPDATE' THEN
                mutation_name := 'update';
                IF operation_name = 'lcr.assertion.correct' THEN
                    IF payload_json->>'previous_assertion_id' IS DISTINCT FROM OLD.id
                       OR payload_json->>'expected_asserted_value' IS DISTINCT FROM OLD.asserted_value
                       OR NEW.assertion_status <> 'superseded'
                       OR (to_jsonb(NEW) - ARRAY['assertion_status','updated_by_caregiver_id','cuaf_authorization_id'])
                          IS DISTINCT FROM
                          (to_jsonb(OLD) - ARRAY['assertion_status','updated_by_caregiver_id','cuaf_authorization_id']) THEN
                        RAISE EXCEPTION 'The superseded assertion does not match the approved CUAF correction';
                    END IF;
                ELSIF operation_name IN ('lcr.assertion.withdraw', 'lcr.record.delete') THEN
                    IF payload_json->>'assertion_id' IS DISTINCT FROM OLD.id
                       OR payload_json->>'expected_asserted_value' IS DISTINCT FROM OLD.asserted_value
                       OR NEW.assertion_status <> 'withdrawn'
                       OR (to_jsonb(NEW) - ARRAY['assertion_status','updated_by_caregiver_id','cuaf_authorization_id'])
                          IS DISTINCT FROM
                          (to_jsonb(OLD) - ARRAY['assertion_status','updated_by_caregiver_id','cuaf_authorization_id']) THEN
                        RAISE EXCEPTION 'The withdrawn assertion does not match the approved CUAF action';
                    END IF;
                ELSIF operation_name = 'lcr.assertion.review' THEN
                    IF payload_json->>'assertion_id' IS DISTINCT FROM OLD.id
                       OR payload_json->>'expected_asserted_value' IS DISTINCT FROM OLD.asserted_value
                       OR payload_json->>'assertion_status' IS DISTINCT FROM NEW.assertion_status
                       OR NEW.assertion_status NOT IN ('caregiver_reviewed','accepted','review_required')
                       OR (to_jsonb(NEW) - ARRAY['assertion_status','updated_by_caregiver_id','cuaf_authorization_id'])
                          IS DISTINCT FROM
                          (to_jsonb(OLD) - ARRAY['assertion_status','updated_by_caregiver_id','cuaf_authorization_id']) THEN
                        RAISE EXCEPTION 'The assertion review does not match the approved CUAF action';
                    END IF;
                ELSE
                    RAISE EXCEPTION 'This CUAF operation cannot update an existing care assertion';
                END IF;
            END IF;

            allowed_writes := CASE WHEN operation_name = 'lcr.assertion.correct' THEN 2 ELSE 1 END;
            SELECT count(*) INTO used_writes
            FROM cuaf_assertion_write_receipts
            WHERE authorization_id = authorization_row.id;
            IF used_writes >= allowed_writes THEN
                RAISE EXCEPTION 'The CUAF authorization has already been consumed';
            END IF;

            INSERT INTO cuaf_assertion_write_receipts (
                id, person_id, caregiver_id, authorization_id, proposal_id,
                assertion_id, mutation_kind, operation, payload_sha256
            ) VALUES (
                gen_random_uuid()::text, NEW.person_id, authorization_row.caregiver_id,
                authorization_row.id, proposal_row.id, NEW.id,
                mutation_name, operation_name, proposal_row.payload_sha256
            );

            RETURN NEW;
        END;
        $cuaf$ LANGUAGE plpgsql
    """))
    bind.execute(sa.text("DROP TRIGGER IF EXISTS trg_care_assertions_cuaf_authorization ON care_assertions"))
    bind.execute(sa.text("""
        CREATE TRIGGER trg_care_assertions_cuaf_authorization
        BEFORE INSERT OR UPDATE OR DELETE ON care_assertions
        FOR EACH ROW EXECUTE FUNCTION enforce_cuaf_care_assertion_mutation()
    """))
    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION reject_cuaf_care_assertion_truncate()
        RETURNS trigger AS $cuaf$
        BEGIN
            RAISE EXCEPTION 'Care assertions cannot be truncated; use governed correction, withdrawal, or approved privacy erasure';
        END;
        $cuaf$ LANGUAGE plpgsql
    """))
    bind.execute(sa.text("DROP TRIGGER IF EXISTS trg_care_assertions_cuaf_no_truncate ON care_assertions"))
    bind.execute(sa.text("""
        CREATE TRIGGER trg_care_assertions_cuaf_no_truncate
        BEFORE TRUNCATE ON care_assertions
        FOR EACH STATEMENT EXECUTE FUNCTION reject_cuaf_care_assertion_truncate()
    """))


def downgrade():
    raise RuntimeError("CUAF assertion authorization provenance and write receipts are retained; destructive downgrade is prohibited.")
