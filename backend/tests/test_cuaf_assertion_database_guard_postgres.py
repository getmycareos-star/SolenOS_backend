"""PostgreSQL enforcement tests for CUAF's raw-SQL assertion boundary."""
import os
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

DATABASE_URL = os.getenv("DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL.startswith(("postgresql://", "postgresql+psycopg2://", "postgresql+psycopg://")),
    reason="requires a migrated disposable PostgreSQL database",
)


def test_raw_sql_cannot_insert_care_assertion_without_cuaf_authorization():
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    assertion_id = str(uuid.uuid4())
    try:
        with engine.begin() as connection:
            connection.execute(
                text("""
                    SELECT
                      set_config('app.current_person_id', :person_id, true),
                      set_config('app.current_caregiver_id', :caregiver_id, true)
                """),
                {"person_id": person_id, "caregiver_id": caregiver_id},
            )
            savepoint = connection.begin_nested()
            try:
                connection.execute(
                    text("""
                        INSERT INTO care_assertions (
                            id, person_id, subject_type, subject_id, field,
                            assertion_kind, asserted_value, source_label,
                            source_text, evidence_ids, assertion_status,
                            epistemic_state, cuaf_authorization_id,
                            created_by_caregiver_id, recorded_at
                        ) VALUES (
                            :id, :person_id, 'person', :person_id, 'appetite',
                            'time_bound_observation', 'eating less', 'raw SQL test',
                            'synthetic test source', CAST('[]' AS json), 'reported',
                            'reported', NULL, :caregiver_id, now()
                        )
                    """),
                    {
                        "id": assertion_id,
                        "person_id": person_id,
                        "caregiver_id": caregiver_id,
                    },
                )
            except DBAPIError as exc:
                savepoint.rollback()
                assert "CUAF authorization is required" in str(exc)
            else:
                savepoint.rollback()
                pytest.fail("Raw SQL inserted a care assertion without a CUAF authorization.")

        with engine.connect() as connection:
            count = connection.execute(
                text("SELECT count(*) FROM care_assertions WHERE id = :id"),
                {"id": assertion_id},
            ).scalar_one()
            assert count == 0
    finally:
        engine.dispose()


def test_postgres_cannot_truncate_care_assertions_or_authorization_write_receipts():
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    try:
        for table, expected_message in (
            ("care_assertions", "Care assertions cannot be truncated"),
            ("cuaf_assertion_write_receipts", "CUAF assertion write receipts are append-only"),
        ):
            with engine.begin() as connection:
                savepoint = connection.begin_nested()
                try:
                    connection.execute(text(f"TRUNCATE TABLE {table} CASCADE"))
                except DBAPIError as exc:
                    savepoint.rollback()
                    assert expected_message in str(exc)
                else:
                    savepoint.rollback()
                    pytest.fail(f"TRUNCATE unexpectedly succeeded for {table}.")
    finally:
        engine.dispose()


def test_unscoped_raw_sql_cannot_mutate_care_assertions():
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    person_id = str(uuid.uuid4())
    assertion_id = str(uuid.uuid4())
    try:
        with engine.begin() as connection:
            savepoint = connection.begin_nested()
            try:
                connection.execute(
                    text("""
                        INSERT INTO care_assertions (
                            id, person_id, subject_type, subject_id, field,
                            assertion_kind, asserted_value, source_label,
                            source_text, evidence_ids, assertion_status,
                            epistemic_state, cuaf_authorization_id, recorded_at
                        ) VALUES (
                            :id, :person_id, 'person', :person_id, 'appetite',
                            'time_bound_observation', 'eating less', 'unscoped SQL test',
                            'synthetic test source', CAST('[]' AS json), 'reported',
                            'reported', NULL, now()
                        )
                    """),
                    {"id": assertion_id, "person_id": person_id},
                )
            except DBAPIError as exc:
                savepoint.rollback()
                assert "A scoped caregiver identity is required" in str(exc)
            else:
                savepoint.rollback()
                pytest.fail("An unscoped SQL session inserted a care assertion.")
    finally:
        engine.dispose()



def test_cuaf_assertion_trigger_uses_authoritative_public_schema():
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    try:
        with engine.connect() as connection:
            config = connection.execute(text("""
                SELECT proconfig
                FROM pg_proc
                WHERE oid = 'enforce_cuaf_care_assertion_mutation()'::regprocedure
            """)).scalar_one()
        assert "search_path=pg_catalog, public" in (config or [])
    finally:
        engine.dispose()
