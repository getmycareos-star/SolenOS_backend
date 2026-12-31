"""Add a durable append-only lifecycle to dependency reassessment work."""

from alembic import op

revision = "20261231_02_dependency_reassessment_lifecycle"
down_revision = "20261231_01_appointment_booking_lifecycle"
branch_labels = None
depends_on = None

FUNCTION = "validate_care_dependency_reassessment_supersession"
TRIGGER = "trg_care_dependency_reassessment_supersession_scope"
STATUS_CONSTRAINT = "ck_care_dependency_reassessment_outcome_status"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Dependency reassessment lifecycle requires PostgreSQL.")

    # A workflow can legitimately revisit a state (for example, failed ->
    # pending -> in_progress). The unique supersedes_id index, not status
    # uniqueness, provides exactly-one-successor and retry safety.
    op.execute("""
        ALTER TABLE care_dependency_reassessments
        DROP CONSTRAINT IF EXISTS uq_care_dependency_reassessment_consumer_status
    """)
    op.execute(f"""
        ALTER TABLE care_dependency_reassessments
        DROP CONSTRAINT IF EXISTS {STATUS_CONSTRAINT}
    """)
    op.execute(f"""
        ALTER TABLE care_dependency_reassessments
        ADD CONSTRAINT {STATUS_CONSTRAINT}
        CHECK (outcome_status IN (
            'pending', 'in_progress', 'completed', 'review_required',
            'failed', 'no_longer_applicable',
            'reviewed_current', 'reviewed_rejected', 'reviewed_corrected'
        ))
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
            transition_allowed boolean := false;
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
                IF NEW.outcome_status NOT IN ('pending', 'review_required') THEN
                    RAISE EXCEPTION
                        'a new dependency reassessment must begin pending or review_required';
                END IF;
                RETURN NEW;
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
                RAISE EXCEPTION 'superseded dependency reassessment does not exist';
            END IF;

            IF prior_person_id IS DISTINCT FROM NEW.person_id
               OR prior_correction_id IS DISTINCT FROM NEW.correction_id
               OR prior_dependent_type IS DISTINCT FROM NEW.dependent_type
               OR prior_dependent_id IS DISTINCT FROM NEW.dependent_id
               OR prior_changed_record_type IS DISTINCT FROM NEW.changed_record_type
               OR prior_changed_record_id IS DISTINCT FROM NEW.changed_record_id
               OR prior_consumer_kind IS DISTINCT FROM NEW.consumer_kind THEN
                RAISE EXCEPTION
                    'dependency reassessment supersession must match the same person, correction and consumer';
            END IF;

            transition_allowed :=
                (prior_outcome_status = 'pending'
                    AND NEW.outcome_status IN ('in_progress', 'review_required', 'failed', 'no_longer_applicable'))
                OR (prior_outcome_status = 'in_progress'
                    AND NEW.outcome_status IN ('pending', 'completed', 'review_required', 'failed', 'no_longer_applicable'))
                OR (prior_outcome_status = 'failed'
                    AND NEW.outcome_status IN ('pending', 'in_progress', 'review_required', 'no_longer_applicable'))
                OR (prior_outcome_status = 'review_required'
                    AND NEW.outcome_status IN ('in_progress', 'no_longer_applicable'))
                OR (prior_outcome_status IN ('pending', 'in_progress', 'completed', 'review_required', 'failed')
                    AND NEW.outcome_status IN ('reviewed_current', 'reviewed_rejected', 'reviewed_corrected'));

            IF NOT transition_allowed THEN
                RAISE EXCEPTION
                    'dependency reassessment transition from % to % is not allowed',
                    prior_outcome_status, NEW.outcome_status;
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
    # Do not restore status uniqueness: it would make valid retry histories
    # impossible and could invalidate already-recorded workflow transitions.
    # Keep the lifecycle trigger and append-only boundary intact.
    return
