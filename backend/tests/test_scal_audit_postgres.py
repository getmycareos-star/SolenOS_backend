"""PostgreSQL enforcement tests for the SCAL append-only authorization ledger.

These tests intentionally leave their uniquely identified rows in the disposable
CI database. The ledger's row triggers reject DELETE outside the reviewed
privacy-erasure transaction, and its statement trigger rejects TRUNCATE.
"""
from __future__ import annotations

import os
import uuid
from urllib.parse import urlparse

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

DATABASE_URL = os.getenv("DATABASE_URL")
DATABASE_NAME = urlparse(DATABASE_URL).path.rsplit("/", 1)[-1].lower() if DATABASE_URL else ""
pytestmark = pytest.mark.skipif(
    not DATABASE_URL
    or not DATABASE_NAME
    or not any(marker in DATABASE_NAME for marker in ("test", "benchmark", "recovery")),
    reason="requires a disposable PostgreSQL database; production databases are forbidden",
)


def test_scal_ledger_has_one_enabled_statement_truncate_trigger():
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    try:
        with engine.connect() as connection:
            dialect = connection.dialect.name
            assert dialect == "postgresql", "SCAL trigger verification requires PostgreSQL"
            rows = connection.execute(text("""
                SELECT t.tgname, p.proname, t.tgtype,
                       t.tgenabled
                FROM pg_trigger AS t
                JOIN pg_class AS relation ON relation.oid = t.tgrelid
                JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
                JOIN pg_proc AS p ON p.oid = t.tgfoid
                WHERE namespace.nspname = current_schema()
                  AND relation.relname = 'access_policy_decisions'
                  AND NOT t.tgisinternal
                  AND t.tgname = 'trg_access_policy_decisions_no_truncate'
            """)).mappings().all()
            assert len(rows) == 1, f"expected exactly one SCAL TRUNCATE trigger, got {rows}"
            trigger = rows[0]
            # PostgreSQL tgtype: BEFORE=2, TRUNCATE=32, ROW=1.
            assert trigger["proname"] == "reject_access_policy_decision_truncate", trigger
            assert trigger["tgtype"] & 2, f"trigger must execute BEFORE TRUNCATE: {trigger}"
            assert trigger["tgtype"] & 32, f"trigger must include TRUNCATE: {trigger}"
            assert not trigger["tgtype"] & 1, f"TRUNCATE guard must be statement-level: {trigger}"
            assert trigger["tgenabled"] == "O", f"trigger must be enabled for origin sessions: {trigger}"

            row_trigger = connection.execute(text("""
                SELECT t.tgname, p.proname, t.tgtype, t.tgenabled
                FROM pg_trigger AS t
                JOIN pg_class AS relation ON relation.oid = t.tgrelid
                JOIN pg_proc AS p ON p.oid = t.tgfoid
                WHERE relation.relname = 'access_policy_decisions'
                  AND NOT t.tgisinternal
                  AND t.tgname = 'trg_access_policy_decisions_append_only'
            """)).mappings().all()
            assert len(row_trigger) == 1, f"expected exactly one row-mutation trigger, got {row_trigger}"
            assert row_trigger[0]["proname"] == "reject_access_policy_decision_mutation"
            assert row_trigger[0]["tgtype"] & 1, "UPDATE/DELETE guard must be row-level"
            assert row_trigger[0]["tgtype"] & 16, "row guard must cover UPDATE"
            assert row_trigger[0]["tgtype"] & 8, "row guard must cover DELETE"
            assert row_trigger[0]["tgenabled"] == "O"
    finally:
        engine.dispose()


def test_scal_ledger_rejects_update_delete_and_truncate_without_losing_rows():
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    record_id = str(uuid.uuid4())
    try:
        with engine.begin() as connection:
            connection.execute(text("""
                INSERT INTO access_policy_decisions
                    (id, person_id, actor_caregiver_id, permission_key,
                     resource_type, decision, reason_code, policy_version, request_id)
                VALUES
                    (:id, :person_id, :actor_id, 'view_lcr', 'care_record',
                     'deny', 'postgres_trigger_regression', 'scal-test-v1', :request_id)
            """), {
                "id": record_id,
                "person_id": "scal-trigger-test-person-" + record_id,
                "actor_id": "scal-trigger-test-caregiver-" + record_id,
                "request_id": "scal-trigger-test-" + record_id,
            })

        forbidden_statements = (
            (
                "UPDATE",
                text("UPDATE access_policy_decisions SET reason_code = 'tampered' WHERE id = :id"),
            ),
            (
                "DELETE",
                text("DELETE FROM access_policy_decisions WHERE id = :id"),
            ),
            (
                "TRUNCATE",
                text("TRUNCATE TABLE access_policy_decisions"),
            ),
        )
        for operation, statement in forbidden_statements:
            rejected = False
            try:
                with engine.begin() as connection:
                    if operation == "TRUNCATE":
                        # The privacy-erasure transaction flag must never
                        # weaken the statement-level TRUNCATE prohibition.
                        connection.execute(text("SET LOCAL solenos.privacy_erasure = 'on'"))
                    connection.execute(statement, {"id": record_id} if operation != "TRUNCATE" else {})
            except DBAPIError as exc:
                rejected = True
                message = str(exc.orig).lower()
                assert "scal authorization decision" in message, (
                    f"{operation} failed for an unrelated reason rather than the SCAL trigger: {exc}"
                )
            assert rejected, f"SCAL ledger unexpectedly allowed {operation}"

        with engine.connect() as connection:
            persisted = connection.execute(text("""
                SELECT id, reason_code
                FROM access_policy_decisions
                WHERE id = :id
            """), {"id": record_id}).mappings().one()
            assert persisted["reason_code"] == "postgres_trigger_regression"
    finally:
        engine.dispose()
