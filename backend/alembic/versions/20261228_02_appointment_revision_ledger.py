"""Add database-captured immutable appointment revisions and optimistic versioning.

The current appointment row remains the read projection. Every meaningful INSERT
or UPDATE appends a full before/after snapshot in the same PostgreSQL transaction.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261228_02_appointment_revision_ledger"
down_revision = "20261228_01_correction_delete_immutable"
branch_labels = None
depends_on = None

TABLE = "appointment_revisions"
BEFORE_FUNCTION = "advance_appointment_revision"
AFTER_FUNCTION = "capture_appointment_revision"
IMMUTABLE_FUNCTION = "reject_appointment_revision_mutation"
TRUNCATE_FUNCTION = "reject_appointment_revision_truncate"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Appointment revision history requires PostgreSQL.")

    op.execute("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS revision INTEGER NOT NULL DEFAULT 1")
    op.execute("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS scheduled_date DATE")
    op.execute("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS time_precision VARCHAR(16) NOT NULL DEFAULT 'unknown'")
    op.execute("UPDATE appointments SET revision = 1 WHERE revision IS NULL OR revision < 1")
    op.execute("""
        UPDATE appointments
        SET time_precision = CASE
            WHEN scheduled_at IS NOT NULL THEN 'exact'
            WHEN scheduled_date IS NOT NULL THEN 'date_only'
            ELSE 'unknown'
        END
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS appointment_revisions (
            id VARCHAR(36) PRIMARY KEY,
            appointment_id VARCHAR(36) NOT NULL,
            person_id VARCHAR(36) NOT NULL,
            revision_number INTEGER NOT NULL,
            event_type VARCHAR(40) NOT NULL,
            actor_type VARCHAR(40) NOT NULL DEFAULT 'system_unattributed',
            actor_id VARCHAR(36),
            source_type VARCHAR(40),
            source_id VARCHAR(160),
            session_id VARCHAR(36),
            transaction_id VARCHAR(40),
            reason TEXT,
            changed_fields JSONB NOT NULL DEFAULT '[]'::jsonb,
            before_snapshot JSONB,
            after_snapshot JSONB NOT NULL,
            recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            CONSTRAINT uq_appointment_revision_number UNIQUE (appointment_id, revision_number)
        )
    """)

    op.execute("ALTER TABLE appointment_revisions ADD COLUMN IF NOT EXISTS source_type VARCHAR(40)")
    op.execute("ALTER TABLE appointment_revisions ADD COLUMN IF NOT EXISTS source_id VARCHAR(160)")
    expected = {
        "id", "appointment_id", "person_id", "revision_number", "event_type",
        "actor_type", "actor_id", "source_type", "source_id", "session_id", "transaction_id", "reason",
        "changed_fields", "before_snapshot", "after_snapshot", "recorded_at",
    }
    actual = {column["name"] for column in sa.inspect(bind).get_columns(TABLE)}
    if expected - actual:
        raise RuntimeError(f"Existing appointment_revisions table is incomplete: {sorted(expected - actual)}")

    indexes = {item["name"] for item in sa.inspect(bind).get_indexes(TABLE)}
    if "ix_appointment_revisions_person_recorded" not in indexes:
        op.create_index(
            "ix_appointment_revisions_person_recorded", TABLE,
            ["person_id", "recorded_at"],
        )
    if "ix_appointment_revisions_appointment_recorded" not in indexes:
        op.create_index(
            "ix_appointment_revisions_appointment_recorded", TABLE,
            ["appointment_id", "recorded_at"],
        )

    # Existing appointments receive a truthful baseline snapshot. This does not
    # pretend that changes made before this migration are historically known.
    op.execute("""
        INSERT INTO appointment_revisions (
            id, appointment_id, person_id, revision_number, event_type,
            actor_type, source_type, source_id, changed_fields, before_snapshot, after_snapshot, recorded_at
        )
        SELECT
            md5('appointment-revision-baseline:' || a.id),
            a.id, a.person_id, 1, 'baseline_import',
            'system_unattributed', 'migration_baseline', NULL, '["baseline_import"]'::jsonb, NULL,
            to_jsonb(a), clock_timestamp()
        FROM appointments AS a
        WHERE NOT EXISTS (
            SELECT 1 FROM appointment_revisions AS r
            WHERE r.appointment_id = a.id
        )
    """)

    op.execute(f"""
        CREATE OR REPLACE FUNCTION {BEFORE_FUNCTION}()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            schedule_identity_changed BOOLEAN;
            timezone_identity_changed BOOLEAN;
        BEGIN
            IF NEW.scheduled_at IS NOT NULL AND NEW.scheduled_date IS NOT NULL THEN
                RAISE EXCEPTION 'appointment cannot have both an exact instant and a date-only value';
            END IF;
            IF TG_OP = 'INSERT' THEN
                schedule_identity_changed := NEW.scheduled_at IS NOT NULL;
                timezone_identity_changed := NEW.scheduled_at_timezone IS NOT NULL;
            ELSE
                schedule_identity_changed := NEW.scheduled_at IS NOT NULL AND (
                    NEW.scheduled_at IS DISTINCT FROM OLD.scheduled_at
                    OR NEW.scheduled_at_timezone IS DISTINCT FROM OLD.scheduled_at_timezone
                );
                timezone_identity_changed := NEW.scheduled_at_timezone IS DISTINCT FROM OLD.scheduled_at_timezone;
            END IF;
            IF (timezone_identity_changed OR schedule_identity_changed) AND NEW.scheduled_at_timezone IS NOT NULL THEN
                IF (position('/' in NEW.scheduled_at_timezone) = 0
                    AND NEW.scheduled_at_timezone NOT IN ('UTC', 'Etc/UTC', 'Etc/GMT'))
                   OR NOT EXISTS (
                       SELECT 1 FROM pg_timezone_names
                       WHERE name = NEW.scheduled_at_timezone
                   ) THEN
                    RAISE EXCEPTION 'appointment time zone must be a valid IANA region identifier';
                END IF;
            END IF;
            IF schedule_identity_changed AND NEW.scheduled_at_timezone IS NULL THEN
                RAISE EXCEPTION 'an exact appointment time requires a valid IANA region time zone';
            END IF;
            IF NEW.scheduled_at IS NOT NULL THEN
                NEW.time_precision := 'exact';
            ELSIF NEW.scheduled_date IS NOT NULL THEN
                NEW.time_precision := 'date_only';
            ELSE
                NEW.time_precision := 'unknown';
            END IF;

            IF TG_OP = 'INSERT' THEN
                NEW.revision := 1;
                RETURN NEW;
            END IF;

            IF (to_jsonb(NEW) - 'revision') IS NOT DISTINCT FROM
               (to_jsonb(OLD) - 'revision') THEN
                NEW.revision := OLD.revision;
                RETURN NEW;
            END IF;

            NEW.revision := COALESCE(OLD.revision, 0) + 1;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_appointments_revision_before_write ON appointments")
    op.execute(f"""
        CREATE TRIGGER trg_appointments_revision_before_write
        BEFORE INSERT OR UPDATE ON appointments
        FOR EACH ROW EXECUTE FUNCTION {BEFORE_FUNCTION}()
    """)

    op.execute(f"""
        CREATE OR REPLACE FUNCTION {AFTER_FUNCTION}()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            before_payload JSONB;
            after_payload JSONB;
            changed JSONB;
            actor_id_value TEXT;
            actor_type_value TEXT;
            event_kind TEXT;
        BEGIN
            after_payload := to_jsonb(NEW);
            IF TG_OP = 'INSERT' THEN
                before_payload := NULL;
                changed := '["record_created"]'::jsonb;
                event_kind := 'created';
            ELSE
                before_payload := to_jsonb(OLD);
                IF before_payload IS NOT DISTINCT FROM after_payload THEN
                    RETURN NEW;
                END IF;
                SELECT COALESCE(jsonb_agg(item_keys.key ORDER BY item_keys.key), '[]'::jsonb)
                INTO changed
                FROM jsonb_object_keys(after_payload) AS item_keys(key)
                WHERE item_keys.key <> 'revision'
                  AND before_payload -> item_keys.key IS DISTINCT FROM after_payload -> item_keys.key;

                IF OLD.status IS DISTINCT FROM NEW.status AND NEW.status = 'cancelled' THEN
                    event_kind := 'cancelled';
                ELSIF OLD.status IS DISTINCT FROM NEW.status AND NEW.status = 'completed' THEN
                    event_kind := 'completed_recorded';
                ELSIF OLD.scheduled_at IS DISTINCT FROM NEW.scheduled_at
                   OR OLD.scheduled_date IS DISTINCT FROM NEW.scheduled_date
                   OR OLD.scheduled_at_timezone IS DISTINCT FROM NEW.scheduled_at_timezone THEN
                    event_kind := 'schedule_changed';
                ELSIF OLD.status IS DISTINCT FROM NEW.status THEN
                    event_kind := 'status_changed';
                ELSE
                    event_kind := 'details_updated';
                END IF;
            END IF;

            actor_id_value := NULLIF(current_setting('app.current_caregiver_id', true), '');
            actor_type_value := COALESCE(
                NULLIF(current_setting('app.current_actor_type', true), ''),
                CASE WHEN actor_id_value IS NOT NULL THEN 'caregiver' ELSE 'system_unattributed' END
            );

            INSERT INTO public.appointment_revisions (
                id, appointment_id, person_id, revision_number, event_type,
                actor_type, actor_id, source_type, source_id, session_id, transaction_id, reason,
                changed_fields, before_snapshot, after_snapshot, recorded_at
            ) VALUES (
                gen_random_uuid()::text,
                NEW.id,
                NEW.person_id,
                NEW.revision,
                event_kind,
                actor_type_value,
                actor_id_value,
                NULLIF(current_setting('app.audit_source_type', true), ''),
                NULLIF(current_setting('app.audit_source_id', true), ''),
                NULLIF(current_setting('app.current_session_id', true), ''),
                txid_current()::text,
                NULLIF(current_setting('app.audit_reason', true), ''),
                changed,
                before_payload,
                after_payload,
                clock_timestamp()
            );
            RETURN NEW;
        END;
        $$
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_appointments_revision_after_write ON appointments")
    op.execute(f"""
        CREATE TRIGGER trg_appointments_revision_after_write
        AFTER INSERT OR UPDATE ON appointments
        FOR EACH ROW EXECUTE FUNCTION {AFTER_FUNCTION}()
    """)

    op.execute(f"""
        CREATE OR REPLACE FUNCTION {IMMUTABLE_FUNCTION}()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF TG_OP = 'DELETE'
               AND current_setting('solenos.privacy_erasure', true) = 'on' THEN
                RETURN OLD;
            END IF;
            RAISE EXCEPTION
                'appointment revision history is append-only; append a new revision instead of mutating history';
        END;
        $$
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_appointment_revisions_append_only ON appointment_revisions")
    op.execute(f"""
        CREATE TRIGGER trg_appointment_revisions_append_only
        BEFORE UPDATE OR DELETE ON appointment_revisions
        FOR EACH ROW EXECUTE FUNCTION {IMMUTABLE_FUNCTION}()
    """)
    op.execute(f"""
        CREATE OR REPLACE FUNCTION {TRUNCATE_FUNCTION}()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'appointment revision history cannot be truncated';
        END;
        $$
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_appointment_revisions_no_truncate ON appointment_revisions")
    op.execute(f"""
        CREATE TRIGGER trg_appointment_revisions_no_truncate
        BEFORE TRUNCATE ON appointment_revisions
        FOR EACH STATEMENT EXECUTE FUNCTION {TRUNCATE_FUNCTION}()
    """)

    # Runtime reads are restricted to the request-bound care recipient. The
    # SECURITY DEFINER capture trigger writes history as the migration owner.
    op.execute("ALTER TABLE appointment_revisions ENABLE ROW LEVEL SECURITY")
    op.execute("REVOKE ALL ON TABLE appointment_revisions FROM PUBLIC")
    op.execute("DROP POLICY IF EXISTS appointment_revisions_person_read ON appointment_revisions")
    op.execute("""
        CREATE POLICY appointment_revisions_person_read
        ON appointment_revisions
        FOR SELECT
        USING (
            person_id = NULLIF(current_setting('app.current_person_id', true), '')
        )
    """)
    op.execute("DROP POLICY IF EXISTS appointment_revisions_privacy_erasure ON appointment_revisions")
    op.execute("""
        CREATE POLICY appointment_revisions_privacy_erasure
        ON appointment_revisions
        FOR DELETE
        USING (
            person_id = NULLIF(current_setting('app.current_person_id', true), '')
            AND current_setting('solenos.privacy_erasure', true) = 'on'
        )
    """)

    op.execute("""
        DO $grant$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'solenos_runtime') THEN
                EXECUTE 'GRANT SELECT, DELETE ON TABLE appointment_revisions TO solenos_runtime';
                EXECUTE 'REVOKE INSERT, UPDATE, TRUNCATE ON TABLE appointment_revisions FROM solenos_runtime';
            END IF;
        END
        $grant$;
    """)


def downgrade() -> None:
    # Appointment history and its immutability guard are intentionally forward-only.
    return
