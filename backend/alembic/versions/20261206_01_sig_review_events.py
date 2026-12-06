"""Persist append-only caregiver review decisions for significance assessments.

Revision ID: 20261206_01_sig_review_events
Revises: 20261205_12_invite_uq
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261206_01_sig_review_events"
down_revision = "20261205_12_invite_uq"
branch_labels = None
depends_on = None

TABLE = "significance_assessment_review_events"
FUNCTION = "reject_significance_assessment_review_mutation"
TRIGGER = "trg_significance_assessment_review_append_only"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Significance assessment review history requires PostgreSQL.")
    inspector = inspect(bind)
    for required in ("significance_assessments", "persons", "caregivers"):
        if not inspector.has_table(required):
            raise RuntimeError(f"Required table {required} is missing.")
    if not inspector.has_table(TABLE):
        op.create_table(
            TABLE,
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("assessment_id", sa.String(),
                      sa.ForeignKey("significance_assessments.id", ondelete="RESTRICT"),
                      nullable=False),
            sa.Column("person_id", sa.String(),
                      sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("actor_caregiver_id", sa.String(),
                      sa.ForeignKey("caregivers.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("action", sa.String(length=32), nullable=False),
            sa.Column("reason", sa.Text(), nullable=False),
            sa.Column("corrected_interpretation", sa.Text(), nullable=True),
            sa.Column("evidence_ids", sa.Text(), nullable=False),
            sa.Column("expected_previous_review_id", sa.String(), nullable=True),
            sa.Column("sequence_number", sa.Integer(), nullable=False),
            sa.Column("request_fingerprint", sa.String(length=64), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True),
                      server_default=sa.func.now(), nullable=False),
            sa.CheckConstraint(
                "action IN ('acknowledge', 'dispute', 'correct', 'follow_up')",
                name="ck_sig_review_action",
            ),
            sa.CheckConstraint(
                "length(btrim(reason)) >= 8",
                name="ck_sig_review_reason_nonempty",
            ),
            sa.CheckConstraint(
                "(action = 'correct' AND corrected_interpretation IS NOT NULL "
                "AND length(btrim(corrected_interpretation)) >= 3) OR "
                "(action <> 'correct' AND corrected_interpretation IS NULL)",
                name="ck_sig_review_correction_shape",
            ),
            sa.CheckConstraint(
                "jsonb_typeof(evidence_ids::jsonb) = 'array'",
                name="ck_sig_review_evidence_array",
            ),
            sa.CheckConstraint(
                "length(request_fingerprint) = 64 AND request_fingerprint !~ '[^0-9a-f]'",
                name="ck_sig_review_fingerprint_sha256",
            ),
            sa.CheckConstraint(
                "sequence_number >= 1",
                name="ck_sig_review_sequence_positive",
            ),
            sa.UniqueConstraint(
                "assessment_id", "sequence_number",
                name="uq_sig_review_assessment_sequence",
            ),
            sa.UniqueConstraint(
                "person_id", "actor_caregiver_id", "request_fingerprint",
                name="uq_sig_review_person_actor_request",
            ),
        )
    indexes = {item["name"] for item in inspect(bind).get_indexes(TABLE)}
    if "ix_sig_review_assessment_person_created" not in indexes:
        op.create_index(
            "ix_sig_review_assessment_person_created", TABLE,
            ["assessment_id", "person_id", "created_at"],
        )
    bind.execute(sa.text(f"""
        CREATE OR REPLACE FUNCTION {FUNCTION}()
        RETURNS trigger AS $$
        BEGIN
            -- Match the reviewed privacy-erasure workflow: only DELETE may
            -- use its transaction-local capability. UPDATE and TRUNCATE are
            -- never permitted, including during erasure.
            IF TG_OP = 'DELETE'
               AND current_setting('solenos.privacy_erasure', true) = 'on' THEN
                RETURN OLD;
            END IF;
            RAISE EXCEPTION 'Significance assessment review history is append-only outside approved privacy erasure'
                USING ERRCODE = '55000';
        END;
        $$ LANGUAGE plpgsql
    """))
    bind.execute(sa.text(f"DROP TRIGGER IF EXISTS {TRIGGER} ON {TABLE}"))
    bind.execute(sa.text(
        f"CREATE TRIGGER {TRIGGER} BEFORE UPDATE OR DELETE ON {TABLE} "
        f"FOR EACH ROW EXECUTE FUNCTION {FUNCTION}()"
    ))
    bind.execute(sa.text(f"""
        CREATE OR REPLACE FUNCTION validate_significance_assessment_review_insert()
        RETURNS trigger AS $
        DECLARE
            assessment_person_id text;
            assessment_active boolean;
            assessment_superseded_by text;
            latest_review_id text;
            latest_sequence integer;
        BEGIN
            -- Serialize even direct SQL writers on the assessment row. API
            -- writers take the same lock before validating the predecessor.
            SELECT person_id, is_active, superseded_by_assessment_id
              INTO assessment_person_id, assessment_active, assessment_superseded_by
              FROM significance_assessments
             WHERE id = NEW.assessment_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Significance assessment does not exist'
                    USING ERRCODE = '23503';
            END IF;
            IF assessment_person_id IS DISTINCT FROM NEW.person_id THEN
                RAISE EXCEPTION 'Review person does not match assessment person'
                    USING ERRCODE = '23514';
            END IF;
            IF assessment_active IS NOT TRUE OR assessment_superseded_by IS NOT NULL THEN
                RAISE EXCEPTION 'Superseded significance assessments cannot receive new reviews'
                    USING ERRCODE = '55000';
            END IF;

            SELECT id, sequence_number
              INTO latest_review_id, latest_sequence
              FROM {TABLE}
             WHERE assessment_id = NEW.assessment_id
             ORDER BY sequence_number DESC
             LIMIT 1;

            IF latest_review_id IS NULL THEN
                IF NEW.sequence_number <> 1 OR NEW.expected_previous_review_id IS NOT NULL THEN
                    RAISE EXCEPTION 'First significance review must begin at sequence one'
                        USING ERRCODE = '23514';
                END IF;
            ELSIF NEW.sequence_number <> latest_sequence + 1
               OR NEW.expected_previous_review_id IS DISTINCT FROM latest_review_id THEN
                RAISE EXCEPTION 'Significance review sequence or predecessor is stale'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $ LANGUAGE plpgsql
    """))
    bind.execute(sa.text(
        f"CREATE TRIGGER trg_significance_assessment_review_validate_insert "
        f"BEFORE INSERT ON {TABLE} FOR EACH ROW "
        f"EXECUTE FUNCTION validate_significance_assessment_review_insert()"
    ))
    truncate_trigger = "trg_significance_assessment_review_no_truncate"
    bind.execute(sa.text(f"DROP TRIGGER IF EXISTS {truncate_trigger} ON {TABLE}"))
    bind.execute(sa.text(
        f"CREATE TRIGGER {truncate_trigger} BEFORE TRUNCATE ON {TABLE} "
        f"FOR EACH STATEMENT EXECUTE FUNCTION {FUNCTION}()"
    ))
    # PUBLIC must never acquire a bulk-delete capability through default grants.
    bind.execute(sa.text(f"REVOKE TRUNCATE ON TABLE {TABLE} FROM PUBLIC"))


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Significance assessment review history requires PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table(TABLE):
        return
    has_history = bind.execute(sa.text(f"SELECT 1 FROM {TABLE} LIMIT 1")).first()
    if has_history:
        raise RuntimeError(
            "Cannot discard caregiver significance review history; export and reconcile it first."
        )
    bind.execute(sa.text(f"DROP TRIGGER IF EXISTS {TRIGGER} ON {TABLE}"))
    bind.execute(sa.text("DROP TRIGGER IF EXISTS trg_significance_assessment_review_validate_insert ON " + TABLE))
    bind.execute(sa.text(f"DROP TRIGGER IF EXISTS trg_significance_assessment_review_no_truncate ON {TABLE}"))
    bind.execute(sa.text("DROP FUNCTION IF EXISTS validate_significance_assessment_review_insert()"))
    bind.execute(sa.text(f"DROP FUNCTION IF EXISTS {FUNCTION}()"))
    indexes = {item["name"] for item in inspect(bind).get_indexes(TABLE)}
    if "ix_sig_review_assessment_person_created" in indexes:
        op.drop_index("ix_sig_review_assessment_person_created", table_name=TABLE)
    op.drop_table(TABLE)
",
                name="ck_sig_review_fingerprint_sha256",
            ),
            sa.UniqueConstraint(
                "person_id", "actor_caregiver_id", "request_fingerprint",
                name="uq_sig_review_person_actor_request",
            ),
        )
    indexes = {item["name"] for item in inspect(bind).get_indexes(TABLE)}
    if "ix_sig_review_assessment_person_created" not in indexes:
        op.create_index(
            "ix_sig_review_assessment_person_created", TABLE,
            ["assessment_id", "person_id", "created_at"],
        )
    bind.execute(sa.text(f"""
        CREATE OR REPLACE FUNCTION {FUNCTION}()
        RETURNS trigger AS $$
        BEGIN
            -- Match the reviewed privacy-erasure workflow: only DELETE may
            -- use its transaction-local capability. UPDATE and TRUNCATE are
            -- never permitted, including during erasure.
            IF TG_OP = 'DELETE'
               AND current_setting('solenos.privacy_erasure', true) = 'on' THEN
                RETURN OLD;
            END IF;
            RAISE EXCEPTION 'Significance assessment review history is append-only outside approved privacy erasure'
                USING ERRCODE = '55000';
        END;
        $$ LANGUAGE plpgsql
    """))
    bind.execute(sa.text(f"DROP TRIGGER IF EXISTS {TRIGGER} ON {TABLE}"))
    bind.execute(sa.text(
        f"CREATE TRIGGER {TRIGGER} BEFORE UPDATE OR DELETE ON {TABLE} "
        f"FOR EACH ROW EXECUTE FUNCTION {FUNCTION}()"
    ))
    truncate_trigger = "trg_significance_assessment_review_no_truncate"
    bind.execute(sa.text(f"DROP TRIGGER IF EXISTS {truncate_trigger} ON {TABLE}"))
    bind.execute(sa.text(
        f"CREATE TRIGGER {truncate_trigger} BEFORE TRUNCATE ON {TABLE} "
        f"FOR EACH STATEMENT EXECUTE FUNCTION {FUNCTION}()"
    ))
    # PUBLIC must never acquire a bulk-delete capability through default grants.
    bind.execute(sa.text(f"REVOKE TRUNCATE ON TABLE {TABLE} FROM PUBLIC"))


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Significance assessment review history requires PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table(TABLE):
        return
    has_history = bind.execute(sa.text(f"SELECT 1 FROM {TABLE} LIMIT 1")).first()
    if has_history:
        raise RuntimeError(
            "Cannot discard caregiver significance review history; export and reconcile it first."
        )
    bind.execute(sa.text(f"DROP TRIGGER IF EXISTS {TRIGGER} ON {TABLE}"))
    bind.execute(sa.text(f"DROP TRIGGER IF EXISTS trg_significance_assessment_review_no_truncate ON {TABLE}"))
    bind.execute(sa.text(f"DROP FUNCTION IF EXISTS {FUNCTION}()"))
    indexes = {item["name"] for item in inspect(bind).get_indexes(TABLE)}
    if "ix_sig_review_assessment_person_created" in indexes:
        op.drop_index("ix_sig_review_assessment_person_created", table_name=TABLE)
    op.drop_table(TABLE)
