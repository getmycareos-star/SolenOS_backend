"""PostgreSQL-only verification of the appointment revision ledger.

The test writes only synthetic rows inside one rolled-back transaction. It refuses
remote database hosts so it cannot accidentally mutate a deployed care database.
"""
import os
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

DATABASE_URL = os.environ.get("DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL.startswith(("postgresql://", "postgresql+psycopg2://", "postgresql+psycopg://")),
    reason="requires the disposable PostgreSQL migration-validation database",
)


def test_postgres_appointment_revisions_are_atomic_versioned_and_append_only():
    if make_url(DATABASE_URL).host not in {"localhost", "127.0.0.1", "::1"}:
        pytest.fail("appointment revision integration test refuses non-local PostgreSQL hosts")

    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    appointment_id = str(uuid.uuid4())
    probe_role = "appointment_revision_probe_" + uuid.uuid4().hex[:12]

    try:
        # Role DDL is performed outside the rollback-only data transaction.
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as admin:
            admin.exec_driver_sql(f'CREATE ROLE "{probe_role}" NOLOGIN')
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                connection.execute(text("""
                    SELECT
                        set_config('app.current_person_id', :person_id, true),
                        set_config('app.current_caregiver_id', :caregiver_id, true),
                        set_config('app.current_session_id', :session_id, true),
                        set_config('app.audit_reason', 'synthetic appointment creation', true)
                """), {
                    "person_id": person_id,
                    "caregiver_id": caregiver_id,
                    "session_id": session_id,
                })
                connection.execute(text(
                    "INSERT INTO persons (id, name) VALUES (:id, 'Synthetic revision test person')"
                ), {"id": person_id})
                connection.execute(text("""
                    INSERT INTO caregivers (id, name, relationship, person_id, timezone)
                    VALUES (:id, 'Synthetic revision test caregiver', 'family', :person_id, 'UTC')
                """), {"id": caregiver_id, "person_id": person_id})
                connection.execute(text("""
                    INSERT INTO appointments (id, person_id, title, status, created_by_caregiver_id)
                    VALUES (:id, :person_id, 'Synthetic neurology visit', 'date_unknown', :caregiver_id)
                """), {
                    "id": appointment_id,
                    "person_id": person_id,
                    "caregiver_id": caregiver_id,
                })

                created = connection.execute(text("""
                    SELECT a.revision, r.revision_number, r.event_type, r.actor_type,
                           r.actor_id, r.session_id, r.reason, r.after_snapshot
                    FROM appointments a
                    JOIN appointment_revisions r ON r.appointment_id = a.id
                    WHERE a.id = :appointment_id
                """), {"appointment_id": appointment_id}).mappings().one()
                assert created["revision"] == 1
                assert created["revision_number"] == 1
                assert created["event_type"] == "created"
                assert created["actor_type"] == "caregiver"
                assert created["actor_id"] == caregiver_id
                assert created["session_id"] == session_id
                assert created["reason"] == "synthetic appointment creation"
                assert created["after_snapshot"]["status"] == "date_unknown"

                connection.execute(text(
                    "SELECT set_config('app.audit_reason', 'caregiver confirmed a new time', true)"
                ))
                connection.execute(text("""
                    UPDATE appointments
                    SET status = 'rescheduled',
                        scheduled_at = '2027-02-10T15:00:00Z',
                        scheduled_at_timezone = 'America/New_York'
                    WHERE id = :appointment_id AND revision = 1
                """), {"appointment_id": appointment_id})

                revisions = connection.execute(text("""
                    SELECT revision_number, event_type, reason, changed_fields,
                           before_snapshot, after_snapshot
                    FROM appointment_revisions
                    WHERE appointment_id = :appointment_id
                    ORDER BY revision_number
                """), {"appointment_id": appointment_id}).mappings().all()
                assert [row["revision_number"] for row in revisions] == [1, 2]
                assert revisions[1]["event_type"] == "schedule_changed"
                assert revisions[1]["reason"] == "caregiver confirmed a new time"
                assert "scheduled_at" in revisions[1]["changed_fields"]
                assert revisions[1]["before_snapshot"]["status"] == "date_unknown"
                assert revisions[1]["after_snapshot"]["status"] == "rescheduled"
                current = connection.execute(text(
                    "SELECT revision FROM appointments WHERE id = :appointment_id"
                ), {"appointment_id": appointment_id}).scalar_one()
                assert current == 2
                assert connection.execute(text(
                    "SELECT updated_at FROM appointments WHERE id = :appointment_id"
                ), {"appointment_id": appointment_id}).scalar_one() > original_updated_at

                connection.execute(text("""
                    UPDATE appointments
                    SET scheduled_at = NULL,
                        scheduled_date = '2027-02-11',
                        scheduled_at_timezone = NULL
                    WHERE id = :appointment_id AND revision = 2
                """), {"appointment_id": appointment_id})
                date_only_revision = connection.execute(text("""
                    SELECT revision_number, event_type, before_snapshot, after_snapshot
                    FROM appointment_revisions
                    WHERE appointment_id = :appointment_id AND revision_number = 3
                """), {"appointment_id": appointment_id}).mappings().one()
                assert date_only_revision["event_type"] == "schedule_changed"
                assert date_only_revision["after_snapshot"]["scheduled_at"] is None
                assert date_only_revision["after_snapshot"]["scheduled_date"] == "2027-02-11"
                assert date_only_revision["after_snapshot"]["time_precision"] == "date_only"
                assert date_only_revision["before_snapshot"]["time_precision"] == "exact"

                # Database-level validation also rejects exact instants with
                # missing or ambiguous time zones, even if an adapter bypasses Pydantic.
                with pytest.raises(DBAPIError):
                    with connection.begin_nested():
                        connection.execute(text("""
                            UPDATE appointments
                            SET scheduled_at = '2027-02-12T15:00:00Z',
                                scheduled_at_timezone = NULL
                            WHERE id = :appointment_id AND revision = 3
                        """), {"appointment_id": appointment_id})
                with pytest.raises(DBAPIError):
                    with connection.begin_nested():
                        connection.execute(text("""
                            UPDATE appointments
                            SET scheduled_at = '2027-02-12T15:00:00Z',
                                scheduled_at_timezone = 'EST'
                            WHERE id = :appointment_id AND revision = 3
                        """), {"appointment_id": appointment_id})

                # A stale compare-and-set cannot overwrite the newer revision.
                stale = connection.execute(text("""
                    UPDATE appointments SET title = 'stale overwrite'
                    WHERE id = :appointment_id AND revision = 1
                """), {"appointment_id": appointment_id})
                assert stale.rowcount == 0

                # History is immutable even for a database owner; only the
                # explicit privacy-erasure delete context is an exception.
                with pytest.raises(DBAPIError):
                    with connection.begin_nested():
                        connection.execute(text("""
                            UPDATE appointment_revisions
                            SET reason = 'tampered'
                            WHERE appointment_id = :appointment_id AND revision_number = 1
                        """), {"appointment_id": appointment_id})
                with pytest.raises(DBAPIError):
                    with connection.begin_nested():
                        connection.execute(text("""
                            DELETE FROM appointment_revisions
                            WHERE appointment_id = :appointment_id
                        """), {"appointment_id": appointment_id})
                with pytest.raises(DBAPIError):
                    with connection.begin_nested():
                        connection.execute(text("TRUNCATE appointment_revisions"))

                # The current row and its audit event commit or roll back together.
                savepoint = connection.begin_nested()
                connection.execute(text("""
                    UPDATE appointments SET title = 'rolled back title'
                    WHERE id = :appointment_id AND revision = 3
                """), {"appointment_id": appointment_id})
                savepoint.rollback()
                assert connection.execute(text(
                    "SELECT revision FROM appointments WHERE id = :appointment_id"
                ), {"appointment_id": appointment_id}).scalar_one() == 3
                assert connection.execute(text(
                    "SELECT count(*) FROM appointment_revisions WHERE appointment_id = :appointment_id"
                ), {"appointment_id": appointment_id}).scalar_one() == 3

                # Exercise the read/erasure policies as a non-owner runtime role.
                connection.exec_driver_sql(
                    f'GRANT SELECT, DELETE ON TABLE public.appointment_revisions TO "{probe_role}"'
                )
                connection.exec_driver_sql(f'SET LOCAL ROLE "{probe_role}"')
                scoped_count = connection.execute(text(
                    "SELECT count(*) FROM appointment_revisions WHERE appointment_id = :appointment_id"
                ), {"appointment_id": appointment_id}).scalar_one()
                assert scoped_count == 3
                connection.execute(text(
                    "SELECT set_config('app.current_person_id', :other_person, true)"
                ), {"other_person": str(uuid.uuid4())})
                assert connection.execute(text(
                    "SELECT count(*) FROM appointment_revisions WHERE appointment_id = :appointment_id"
                ), {"appointment_id": appointment_id}).scalar_one() == 0
                connection.execute(text(
                    "SELECT set_config('app.current_person_id', :person_id, true)"
                ), {"person_id": person_id})
                # DELETE is filtered to zero rows unless the reviewed erasure
                # capability is active, even though this role has DELETE grant.
                denied_by_policy = connection.execute(text(
                    "DELETE FROM appointment_revisions WHERE appointment_id = :appointment_id"
                ), {"appointment_id": appointment_id})
                assert denied_by_policy.rowcount == 0
                connection.execute(text("SELECT set_config('solenos.privacy_erasure', 'on', true)"))
                erased = connection.execute(text(
                    "DELETE FROM appointment_revisions WHERE appointment_id = :appointment_id"
                ), {"appointment_id": appointment_id})
                assert erased.rowcount == 3
                connection.exec_driver_sql("RESET ROLE")


            finally:
                transaction.rollback()
    finally:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as admin:
            admin.exec_driver_sql(f'DROP ROLE IF EXISTS "{probe_role}"')
        engine.dispose()
