"""Use PostgreSQL JSONB semantics in the immutable CUAF payload trigger.

The original CUAF foundation migration may already be applied in deployed
environments. This forward migration updates the existing trigger function
without changing or rewriting approved action records.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261212_05_cuaf_jsonb_guard"
down_revision = "20261212_04_self_assessment_snapshots"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("CUAF payload immutability requires PostgreSQL.")
    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION protect_cuaf_action_payload()
        RETURNS trigger AS $cuaf$
        BEGIN
            IF NEW.person_id IS DISTINCT FROM OLD.person_id
               OR NEW.caregiver_id IS DISTINCT FROM OLD.caregiver_id
               OR NEW.interaction_id IS DISTINCT FROM OLD.interaction_id
               OR NEW.operation IS DISTINCT FROM OLD.operation
               OR NEW.payload::jsonb IS DISTINCT FROM OLD.payload::jsonb
               OR NEW.payload_sha256 IS DISTINCT FROM OLD.payload_sha256
               OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
               OR NEW.policy_version IS DISTINCT FROM OLD.policy_version THEN
                RAISE EXCEPTION 'CUAF approved action payload is immutable';
            END IF;
            RETURN NEW;
        END;
        $cuaf$ LANGUAGE plpgsql
    """))
    bind.execute(sa.text(
        "DROP TRIGGER IF EXISTS trg_cuaf_action_payload_immutable ON cuaf_action_proposals"
    ))
    bind.execute(sa.text("""
        CREATE TRIGGER trg_cuaf_action_payload_immutable
        BEFORE UPDATE ON cuaf_action_proposals
        FOR EACH ROW EXECUTE FUNCTION protect_cuaf_action_payload()
    """))


def downgrade():
    # Keep the corrected guard in place. Reverting to JSON equality would make
    # ordinary PostgreSQL updates fail with "operator does not exist: json = json".
    pass
