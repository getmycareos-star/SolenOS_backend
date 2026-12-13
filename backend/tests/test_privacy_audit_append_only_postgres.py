"""PostgreSQL must reject direct mutation of append-only privacy/audit history."""

import os
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError


DATABASE_URL = os.getenv("TEST_POSTGRES_URL") or os.getenv("DATABASE_URL") or ""
pytestmark = pytest.mark.skipif(
    not DATABASE_URL.startswith(("postgresql://", "postgresql+psycopg2://", "postgresql+psycopg://")),
    reason="requires the migrated PostgreSQL integration database",
)


def test_postgres_audit_log_rejects_direct_update_and_delete():
    database_url = DATABASE_URL
    if database_url.startswith("postgresql+psycopg://"):
        database_url = database_url.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    engine = create_engine(database_url, pool_pre_ping=True)
    event_id = str(uuid.uuid4())
    original_action = "privacy.test.append_only_probe"

    try:
        with engine.begin() as connection:
            trigger_names = set(connection.execute(text("""
                SELECT trigger.tgname
                FROM pg_trigger AS trigger
                WHERE trigger.tgrelid = 'audit_log_events'::regclass
                  AND NOT trigger.tgisinternal
            """)).scalars())
            assert "trg_audit_log_events_append_only" in trigger_names

            connection.execute(text("""
                INSERT INTO audit_log_events
                    (id, actor_id, action, target_type, target_id, outcome, metadata)
                VALUES
                    (:id, :actor_id, :action, :target_type, :target_id, :outcome, CAST(:metadata AS json))
            """), {
                "id": event_id,
                "actor_id": "quality-engine-ci",
                "action": original_action,
                "target_type": "privacy_request",
                "target_id": "synthetic-privacy-request",
                "outcome": "recorded",
                "metadata": "{}",
            })

            update_blocked = False
            try:
                with connection.begin_nested():
                    connection.execute(text("""
                        UPDATE audit_log_events
                        SET action = 'privacy.test.mutated'
                        WHERE id = :id
                    """), {"id": event_id})
            except DBAPIError:
                update_blocked = True
            assert update_blocked, "direct SQL UPDATE unexpectedly mutated an append-only audit event"

            delete_blocked = False
            try:
                with connection.begin_nested():
                    connection.execute(
                        text("DELETE FROM audit_log_events WHERE id = :id"),
                        {"id": event_id},
                    )
            except DBAPIError:
                delete_blocked = True
            assert delete_blocked, "direct SQL DELETE unexpectedly removed an append-only audit event"

            persisted = connection.execute(text("""
                SELECT action, outcome
                FROM audit_log_events
                WHERE id = :id
            """), {"id": event_id}).one()
            assert persisted.action == original_action
            assert persisted.outcome == "recorded"
    finally:
        engine.dispose()
