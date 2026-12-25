"""Protect original correction payload while allowing retry/worker state transitions."""

from alembic import op

revision = "20261225_02_correction_source_payload_immutable"
down_revision = "20261225_01_care_dependency_reassessment_immutable"
branch_labels = None
depends_on = None

FUNCTION = "protect_correction_source_payload"
TRIGGER = "trg_corrections_source_payload_immutable"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Correction source-payload integrity requires PostgreSQL.")

    op.execute(f"""
        CREATE OR REPLACE FUNCTION {FUNCTION}()
        RETURNS trigger AS $$
        BEGIN
            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.person_id IS DISTINCT FROM OLD.person_id
               OR NEW.target_type IS DISTINCT FROM OLD.target_type
               OR NEW.target_id IS DISTINCT FROM OLD.target_id
               OR NEW.original_text IS DISTINCT FROM OLD.original_text
               OR NEW.corrected_text IS DISTINCT FROM OLD.corrected_text
               OR NEW.reason IS DISTINCT FROM OLD.reason
               OR NEW.caregiver_id IS DISTINCT FROM OLD.caregiver_id
               OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
               OR NEW.request_sha256 IS DISTINCT FROM OLD.request_sha256
               OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                RAISE EXCEPTION
                    'correction source payload is immutable; submit a new correction instead';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute(f"DROP TRIGGER IF EXISTS {TRIGGER} ON corrections")
    op.execute(f"""
        CREATE TRIGGER {TRIGGER}
        BEFORE UPDATE ON corrections
        FOR EACH ROW EXECUTE FUNCTION {FUNCTION}()
    """)


def downgrade() -> None:
    # Keep original correction wording and attribution protected on downgrade.
    return
