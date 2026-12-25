"""Constrain correction dependency review supersession to the same consumer scope."""

from alembic import op

revision = "20261225_03_dependency_supersession_scope"
down_revision = "20261225_02_correction_source_payload_immutable"
branch_labels = None
depends_on = None

FUNCTION = "validate_care_dependency_reassessment_supersession"
TRIGGER = "trg_care_dependency_reassessment_supersession_scope"
INDEX = "uq_care_dependency_reassessments_supersedes"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Care dependency supersession integrity requires PostgreSQL.")

    op.execute(f"""
        CREATE UNIQUE INDEX IF NOT EXISTS {INDEX}
        ON care_dependency_reassessments (supersedes_id)
        WHERE supersedes_id IS NOT NULL
    """)
    op.execute(f"""
        CREATE OR REPLACE FUNCTION {FUNCTION}()
        RETURNS trigger AS $$
        DECLARE
            correction_person_id text;
            actor_person_id text;
            prior_person_id text;
            prior_correction_id text;
            prior_dependent_type text;
            prior_dependent_id text;
            prior_changed_record_type text;
            prior_changed_record_id text;
            prior_consumer_kind text;
            prior_outcome_status text;
        BEGIN
            SELECT person_id INTO correction_person_id
            FROM corrections
            WHERE id = NEW.correction_id
            FOR KEY SHARE;
            IF NOT FOUND OR correction_person_id IS DISTINCT FROM NEW.person_id THEN
                RAISE EXCEPTION
                    'dependency reassessment correction must belong to the same person';
            END IF;

            IF NEW.created_by_caregiver_id IS NOT NULL THEN
                SELECT person_id INTO actor_person_id
                FROM caregivers
                WHERE id = NEW.created_by_caregiver_id
                FOR KEY SHARE;
                IF NOT FOUND OR actor_person_id IS DISTINCT FROM NEW.person_id THEN
                    RAISE EXCEPTION
                        'dependency reassessment caregiver must belong to the same person';
                END IF;
            END IF;

            IF NEW.supersedes_id IS NULL THEN
                IF NEW.outcome_status <> 'review_required' THEN
                    RAISE EXCEPTION
                        'a dependency review outcome must supersede a pending review_required record';
                END IF;
                RETURN NEW;
            END IF;

            IF NEW.outcome_status NOT IN (
                'reviewed_current', 'reviewed_rejected', 'reviewed_corrected'
            ) THEN
                RAISE EXCEPTION
                    'only a reviewed dependency outcome may supersede an earlier review record';
            END IF;

            SELECT person_id, correction_id, dependent_type, dependent_id,
                   changed_record_type, changed_record_id, consumer_kind, outcome_status
            INTO prior_person_id, prior_correction_id, prior_dependent_type,
                 prior_dependent_id, prior_changed_record_type, prior_changed_record_id,
                 prior_consumer_kind, prior_outcome_status
            FROM care_dependency_reassessments
            WHERE id = NEW.supersedes_id
            FOR KEY SHARE;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'superseded dependency review record does not exist';
            END IF;

            IF prior_person_id IS DISTINCT FROM NEW.person_id
               OR prior_correction_id IS DISTINCT FROM NEW.correction_id
               OR prior_dependent_type IS DISTINCT FROM NEW.dependent_type
               OR prior_dependent_id IS DISTINCT FROM NEW.dependent_id
               OR prior_changed_record_type IS DISTINCT FROM NEW.changed_record_type
               OR prior_changed_record_id IS DISTINCT FROM NEW.changed_record_id
               OR prior_consumer_kind IS DISTINCT FROM NEW.consumer_kind
               OR prior_outcome_status <> 'review_required' THEN
                RAISE EXCEPTION
                    'dependency review supersession must match the same person, correction, consumer and pending outcome';
            END IF;

            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute(f"DROP TRIGGER IF EXISTS {TRIGGER} ON care_dependency_reassessments")
    op.execute(f"""
        CREATE TRIGGER {TRIGGER}
        BEFORE INSERT ON care_dependency_reassessments
        FOR EACH ROW EXECUTE FUNCTION {FUNCTION}()
    """)


def downgrade() -> None:
    # Keep supersession scope and single-review guarantees on downgrade.
    return
