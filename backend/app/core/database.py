import os
import re
import logging
import time
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, declarative_base, sessionmaker
from sqlalchemy import text
from fastapi import Request

from app.core.config import get_settings
from app.core.database_config import configure_database_url, is_railway_runtime
from app.db_metrics import (
    configure_pool_metrics,
    record_database_query,
    request_database_metrics,
)

settings = get_settings()
RAILWAY_RUNTIME = is_railway_runtime()
database_url = configure_database_url(settings.database_url, railway_runtime=RAILWAY_RUNTIME)

# SQLite-only connection arguments must not leak into PostgreSQL.
connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
if database_url.startswith(("postgresql://", "postgresql+")):
    # Label sessions so Railway's database audit can distinguish backend
    # connections from unnamed operator/maintenance sessions.
    connect_args = {
        "application_name": os.getenv("DATABASE_APPLICATION_NAME", "SolenOS_backend"),
    }
# The default SQLAlchemy QueuePool (5 connections + 10 overflow) was exhausted
# by real caregiver browser journeys that load several LCR-backed panels at
# once. Keep PostgreSQL concurrency bounded but large enough for normal page
# fan-out and background recovery workers. Operators can tune these per
# deployment without changing code; SQLite retains its own pool defaults.
def _bounded_database_pool_timeout_seconds(raw_value: str | None = None) -> int:
    """Bound PostgreSQL pool checkout so connection contention cannot consume an entire HTTP request budget."""
    try:
        requested = int(raw_value if raw_value is not None else os.getenv("DATABASE_POOL_TIMEOUT", "8"))
    except (TypeError, ValueError):
        requested = 8
    # Companion's shared HTTP budget is 22 seconds. Keep pool acquisition
    # strictly below that ceiling so time remains for the request itself.
    return min(10, max(1, requested))


pool_options = {}
if database_url.startswith(("postgresql://", "postgresql+")):
    pool_options = {
        "pool_size": max(1, int(os.getenv("DATABASE_POOL_SIZE", "10"))),
        "max_overflow": max(0, int(os.getenv("DATABASE_MAX_OVERFLOW", "10"))),
        "pool_timeout": _bounded_database_pool_timeout_seconds(),
        # Recycle idle connections on checkout so long-lived application pools
        # do not retain multi-day PostgreSQL sessions. pre_ping remains enabled
        # as a separate liveness check.
        "pool_recycle": max(60, int(os.getenv("DATABASE_POOL_RECYCLE_SECONDS", "1800"))),
    }
engine = create_engine(
    database_url,
    connect_args=connect_args,
    pool_pre_ping=True,
    **pool_options,
)


def _before_cursor_execute(connection, cursor, statement, parameters, context, executemany):
    context._solenos_query_started_at = time.perf_counter()


def _finish_database_query(connection, context):
    started_at = getattr(context, "_solenos_query_started_at", None)
    if started_at is None:
        return
    context._solenos_query_started_at = None
    record_database_query((time.perf_counter() - started_at) * 1000)


def _after_cursor_execute(connection, cursor, statement, parameters, context, executemany):
    _finish_database_query(connection, context)


def _handle_database_error(exception_context):
    connection = getattr(exception_context, "connection", None)
    context = getattr(exception_context, "execution_context", None)
    if connection is not None and context is not None:
        _finish_database_query(connection, context)


def _finish_pool_checkout(connection_record):
    started_at = connection_record.info.pop("_solenos_checkout_started_at", None)
    request_metrics = connection_record.info.pop("_solenos_request_metrics", None)
    if started_at is not None and request_metrics is not None:
        request_metrics.record_pool_lease((time.perf_counter() - started_at) * 1000)


def _on_pool_checkout(dbapi_connection, connection_record, connection_proxy):
    request_metrics = request_database_metrics.get()
    if request_metrics is not None:
        request_metrics.record_pool_checkout()
    connection_record.info["_solenos_checkout_started_at"] = time.perf_counter()
    connection_record.info["_solenos_request_metrics"] = request_metrics


def _on_pool_checkin(dbapi_connection, connection_record):
    _finish_pool_checkout(connection_record)


def _on_pool_invalidate(dbapi_connection, connection_record, exception):
    _finish_pool_checkout(connection_record)


def _database_pool_metrics():
    pool = engine.pool
    result = {}
    for output_name, attribute_name in (
        ("size", "size"),
        ("checked_out", "checkedout"),
        ("overflow", "overflow"),
    ):
        value = getattr(pool, attribute_name, None)
        if value is None:
            continue
        try:
            result[output_name] = int(value() if callable(value) else value)
        except Exception:
            continue
    return result


event.listen(engine, "before_cursor_execute", _before_cursor_execute)
event.listen(engine, "after_cursor_execute", _after_cursor_execute)
event.listen(engine, "handle_error", _handle_database_error)
event.listen(engine, "checkout", _on_pool_checkout)
event.listen(engine, "checkin", _on_pool_checkin)
event.listen(engine, "invalidate", _on_pool_invalidate)
configure_pool_metrics(_database_pool_metrics)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _set_session_rls_identity(session, transaction, connection) -> None:
    """Revalidate request identity before restoring transaction-local tenant context."""
    if connection.dialect.name != "postgresql":
        return

    person_id = session.info.get("scal_person_id")
    caregiver_id = session.info.get("scal_caregiver_id")
    if not person_id or not caregiver_id:
        return

    if session.info.get("scal_request_bound"):
        session_id = session.info.get("scal_session_id")

        def clear_request_identity() -> None:
            session.info.pop("scal_person_id", None)
            session.info.pop("scal_caregiver_id", None)
            session.info.pop("scal_session_id", None)
            connection.execute(text(
                "SELECT set_config('app.current_person_id', '', true), "
                "set_config('app.current_caregiver_id', '', true), "
                "set_config('app.current_session_id', '', true), "
                "set_config('app.current_session_token_hash', '', true)"
            ))

        # A request-bound identity must be backed by the same live session and
        # active caregiver grant on every transaction, not merely at request
        # start. The lock order matches membership revocation: grant, then
        # anonymous session. Revocation therefore either precedes this check
        # (and removes the identity) or waits until this transaction finishes.
        if not session_id:
            clear_request_identity()
            return
        grant = connection.execute(text("""
            SELECT id
            FROM caregiver_access_grants
            WHERE person_id = :person_id
              AND caregiver_id = :caregiver_id
              AND status = 'active'
              AND revoked_at IS NULL
            FOR SHARE
        """), {
            "person_id": str(person_id),
            "caregiver_id": str(caregiver_id),
        }).first()
        if grant is None:
            clear_request_identity()
            return
        live_session = connection.execute(text("""
            SELECT id
            FROM anonymous_sessions
            WHERE id = :session_id
              AND person_id = :person_id
              AND caregiver_id = :caregiver_id
              AND revoked_at IS NULL
              AND expires_at > CURRENT_TIMESTAMP
            FOR SHARE
        """), {
            "session_id": str(session_id),
            "person_id": str(person_id),
            "caregiver_id": str(caregiver_id),
        }).first()
        if live_session is None:
            clear_request_identity()
            return
    else:
        # Background workers establish identity through SCAL rather than an
        # HTTP bearer session. Their grant must still be live whenever a new
        # transaction restores tenant context after commit/rollback.
        active_grant = connection.execute(text("""
            SELECT id
            FROM caregiver_access_grants
            WHERE person_id = :person_id
              AND caregiver_id = :caregiver_id
              AND status = 'active'
              AND revoked_at IS NULL
            FOR SHARE
        """), {
            "person_id": str(person_id),
            "caregiver_id": str(caregiver_id),
        }).first()
        if active_grant is None:
            session.info.pop("scal_person_id", None)
            session.info.pop("scal_caregiver_id", None)
            session.info.pop("scal_session_id", None)
            connection.execute(text(
                "SELECT set_config('app.current_person_id', '', true), "
                "set_config('app.current_caregiver_id', '', true), "
                "set_config('app.current_session_id', '', true), "
                "set_config('app.current_session_token_hash', '', true)"
            ))
            return

    connection.execute(
        text(
            "SELECT set_config('app.current_person_id', :person_id, true), "
            "set_config('app.current_caregiver_id', :caregiver_id, true), "
            "set_config('app.current_session_id', :session_id, true), "
            "set_config('app.current_session_token_hash', '', true)"
        ),
        {
            "person_id": str(person_id),
            "caregiver_id": str(caregiver_id),
            "session_id": str(session.info.get("scal_session_id") or ""),
        },
    )


# Register on the SQLAlchemy Session base class, not only the default
# SessionLocal factory. Integration workers and request-scoped services create
# their own sessionmaker instances; they must reapply the same transaction-local
# identity after every commit/rollback as well.
event.listen(Session, "after_begin", _set_session_rls_identity)


def _bind_request_rls_identity(db, request: Request) -> None:
    """Resolve the bearer session and active membership before binding tenant RLS identity.

    Anonymous-session and caregiver-grant tables are bootstrap authorities and
    remain queryable before tenant context exists. No care-record identity is
    installed until both the session and its active membership are verified.
    """
    if db.get_bind().dialect.name != "postgresql":
        return

    from app.core.session_cookies import cookie_request_origin_is_valid, request_session_token
    from datetime import datetime, timezone
    from app.models.anonymous_session import AnonymousSession
    from app.models.caregiver_access import CaregiverAccessGrant

    # Even failed authentication attempts are request-bound. A later helper
    # must not substitute caller-supplied IDs when this request had no valid
    # bearer/session/membership.
    db.info["scal_request_bound"] = True

    def clear_untrusted_context() -> None:
        db.info.pop("scal_person_id", None)
        db.info.pop("scal_caregiver_id", None)
        db.info.pop("scal_session_id", None)
        db.execute(text(
            "SELECT set_config('app.current_person_id', '', true), "
            "set_config('app.current_caregiver_id', '', true), "
            "set_config('app.current_session_id', '', true), "
            "set_config('app.current_session_token_hash', '', true)"
        ))

    request_authentication_source = getattr(
        getattr(request, "state", None), "authentication_source", None
    )
    now = datetime.now(timezone.utc)

    if request_authentication_source == "upload_capability":
        person_id = str(getattr(request.state, "scoped_person_id", "") or "")
        caregiver_id = str(getattr(request.state, "scoped_caregiver_id", "") or "")
        session_id = str(getattr(request.state, "anonymous_session_id", "") or "")
        if not person_id or not caregiver_id or not session_id:
            clear_untrusted_context()
            return

        # Validate the parent session and active membership while still
        # unscoped. These two tables are bootstrap authorities; setting tenant
        # identity before these checks would let an invalid capability leave
        # a usable care-record RLS context behind.
        session_query = db.query(AnonymousSession.id).filter(
            AnonymousSession.id == session_id,
            AnonymousSession.person_id == person_id,
            AnonymousSession.caregiver_id == caregiver_id,
            AnonymousSession.revoked_at.is_(None),
            AnonymousSession.expires_at > now,
        )
        if session_query.first() is None:
            clear_untrusted_context()
            return

        # Membership is locked before the session row, matching the
        # membership-revocation transaction's grant -> sessions lock order.
        grant = db.query(CaregiverAccessGrant.id).filter(
            CaregiverAccessGrant.person_id == person_id,
            CaregiverAccessGrant.caregiver_id == caregiver_id,
            CaregiverAccessGrant.status == "active",
            CaregiverAccessGrant.revoked_at.is_(None),
        ).with_for_update(read=True).first()
        if grant is None or session_query.with_for_update(read=True).first() is None:
            clear_untrusted_context()
            return

        db.info["scal_person_id"] = person_id
        db.info["scal_caregiver_id"] = caregiver_id
        db.info["scal_session_id"] = session_id
        db.execute(
            text(
                "SELECT set_config('app.current_person_id', :person_id, true), "
                "set_config('app.current_caregiver_id', :caregiver_id, true), "
                "set_config('app.current_session_id', :session_id, true), "
                "set_config('app.current_session_token_hash', '', true)"
            ),
            {"person_id": person_id, "caregiver_id": caregiver_id, "session_id": session_id},
        )
        return

    raw_token, authentication_source = request_session_token(request)
    if raw_token is None:
        clear_untrusted_context()
        return
    if authentication_source == "cookie" and not cookie_request_origin_is_valid(request):
        clear_untrusted_context()
        return

    import hashlib
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    db.execute(
        text("SELECT set_config('app.current_session_token_hash', :token_hash, true)"),
        {"token_hash": token_hash},
    )
    session_query = db.query(AnonymousSession).filter(
        AnonymousSession.token_hash == token_hash,
        AnonymousSession.revoked_at.is_(None),
        AnonymousSession.expires_at > now,
    )
    session = session_query.first()
    if session is None:
        clear_untrusted_context()
        return

    person_id = str(session.person_id)
    caregiver_id = str(session.caregiver_id)
    # Match membership-revocation's grant -> sessions lock order to avoid
    # deadlocks while still preventing authorization from racing revocation.
    grant = db.query(CaregiverAccessGrant.id).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id == caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).with_for_update(read=True).first()
    if grant is None or session_query.with_for_update(read=True).first() is None:
        clear_untrusted_context()
        return

    db.info["scal_person_id"] = person_id
    db.info["scal_caregiver_id"] = caregiver_id
    db.info["scal_session_id"] = str(session.id)
    db.execute(
        text(
            "SELECT set_config('app.current_person_id', :person_id, true), "
            "set_config('app.current_caregiver_id', :caregiver_id, true), "
            "set_config('app.current_session_id', :session_id, true), "
            "set_config('app.current_session_token_hash', '', true)"
        ),
        {"person_id": person_id, "caregiver_id": caregiver_id, "session_id": str(session.id)},
    )


Base = declarative_base()

# Register all ORM models before local schema creation or Alembic autogeneration.
import app.models.care  # noqa: E402, F401
import app.models.anonymous_session  # noqa: E402, F401
import app.models.session_upload_capability  # noqa: E402, F401
import app.models.caregiver_account  # noqa: E402, F401
import app.models.identity_security  # noqa: E402, F401
import app.models.interaction_session  # noqa: E402, F401
import app.models.memory  # noqa: E402, F401
import app.models.time_location  # noqa: E402, F401
import app.models.temporal  # noqa: E402, F401
import app.models.uncertainty  # noqa: E402, F401
import app.models.change  # noqa: E402, F401
import app.models.observation_coverage  # noqa: E402, F401
import app.models.significance  # noqa: E402, F401
import app.models.action  # noqa: E402, F401
import app.models.caregiver_intelligence  # noqa: E402, F401
import app.models.caregiver_adaptation  # noqa: E402, F401
import app.models.causal  # noqa: E402, F401
import app.models.collaboration  # noqa: E402, F401
import app.models.notifications  # noqa: E402, F401
import app.models.care_continuity  # noqa: E402, F401
import app.models.safety  # noqa: E402, F401
import app.models.reminder  # noqa: E402, F401
import app.models.capture_analysis  # noqa: E402, F401
import app.models.privacy_delivery  # noqa: E402, F401
import app.models.privacy_request  # noqa: E402, F401
import app.models.privacy_export  # noqa: E402, F401
import app.models.dementia_knowledge  # noqa: E402, F401
import app.models.access_policy_decision  # noqa: E402, F401
import app.models.learning_system  # noqa: E402, F401
import app.models.learning_decision  # noqa: E402, F401
import app.models.self_assessment  # noqa: E402, F401


def get_db(request: Request = None):
    db = SessionLocal()
    try:
        if request is not None:
            _bind_request_rls_identity(db, request)
        yield db
    finally:
        # Companion's distributed turn leases are committed independently of
        # the request transaction so inference does not pin a PostgreSQL
        # connection. Release only leases owned by this request; if cleanup
        # cannot reach PostgreSQL, the bounded expiry is the crash-recovery path.
        request_state = getattr(request, "state", None)
        leases = getattr(request_state, "companion_turn_leases", [])
        owner_token = getattr(request_state, "companion_turn_lease_owner", None)
        new_session_id = getattr(request_state, "companion_new_session_id", None)
        if db.get_bind().dialect.name == "postgresql" and (
            new_session_id or (leases and owner_token)
        ):
            try:
                db.rollback()
                if new_session_id:
                    # A conversation shell created by a failed first turn has
                    # no user-visible history. Remove it only when no committed
                    # message pair exists; successful or concurrent writes win.
                    db.execute(
                        text(
                            "DELETE FROM conversation_sessions "
                            "WHERE id = :session_id "
                            "AND NOT EXISTS ("
                            "SELECT 1 FROM conversation_messages "
                            "WHERE conversation_messages.session_id = conversation_sessions.id"
                            ")"
                        ),
                        {"session_id": new_session_id},
                    )
                if leases and owner_token:
                    for lock_key in reversed(leases):
                        db.execute(
                            text(
                                "DELETE FROM companion_turn_leases "
                                "WHERE lock_key = :lock_key AND owner_token = :owner_token"
                            ),
                            {"lock_key": lock_key, "owner_token": owner_token},
                        )
                db.commit()
            except Exception:
                db.rollback()
                logging.getLogger(__name__).exception(
                    "Companion request cleanup failed; expiring leases will recover locks"
                )
        db.close()


def _sqlite_column_type(col, dialect):
    try:
        return str(col.type.compile(dialect=dialect))
    except Exception:
        return "TEXT"


def ensure_database_schema(bind=None):
    """Add compatible missing columns to local SQLite only; never mutate production PostgreSQL."""
    from sqlalchemy import inspect, text

    target = bind or engine
    if target.dialect.name != "sqlite":
        return

    inspector = inspect(target)
    for table_name, table in Base.metadata.tables.items():
        if not inspector.has_table(table_name):
            continue
        existing = {column["name"] for column in inspector.get_columns(table_name)}
        for col in table.columns:
            if col.name in existing:
                continue
            col_type = _sqlite_column_type(col, target.dialect) or "TEXT"
            default = ""
            if col.server_default is not None:
                default = f" DEFAULT {col.server_default.arg}"
            elif col.default is not None and not callable(col.default):
                value = col.default
                if isinstance(value, bool):
                    default = f" DEFAULT {1 if value else 0}"
                elif isinstance(value, (int, float)):
                    default = f" DEFAULT {value}"
                elif isinstance(value, str):
                    default = " DEFAULT '" + value.replace("'", "''") + "'"
            nullable = "" if col.nullable else " NOT NULL"
            statement = text(
                f'ALTER TABLE "{table_name}" ADD COLUMN "{col.name}" '
                f"{col_type}{default}{nullable}"
            )
            try:
                with target.begin() as connection:
                    connection.execute(statement)
            except Exception:
                # Concurrent initializers are acceptable only if the column now exists.
                refreshed = {
                    column["name"] for column in inspect(target).get_columns(table_name)
                }
                if col.name not in refreshed:
                    raise RuntimeError(
                        f"Local SQLite schema update failed for {table_name}.{col.name}"
                    )


def _schema_column_types_compatible(expected, actual, dialect_name: str) -> bool:
    """Compare ORM storage contracts with reflected database types."""
    expected_enum = getattr(expected, "enums", None)
    actual_enum = getattr(actual, "enums", None)
    expected_affinity = getattr(expected, "_type_affinity", type(expected))
    actual_affinity = getattr(actual, "_type_affinity", type(actual))

    if expected_enum is not None:
        # PostgreSQL's reflected ENUM has NamedType affinity, unlike String.
        # Compare native labels exactly; legacy VARCHAR-backed enums remain valid.
        if actual_enum is not None:
            return set(expected_enum) == set(actual_enum)
        return actual_affinity.__name__ == "String"

    from sqlalchemy import Float, Numeric

    # PostgreSQL NUMERIC and FLOAT are both valid numeric storage for an
    # ORM Float. When the ORM explicitly declares Numeric precision/scale,
    # require the reflected database contract to match exactly.
    if isinstance(expected, (Float, Numeric)) and isinstance(actual, (Float, Numeric)):
        if isinstance(expected, Numeric) and expected.precision is not None:
            return (
                isinstance(actual, Numeric)
                and expected.precision == actual.precision
                and expected.scale == actual.scale
            )
        return True

    # JSONList explicitly accepts native PostgreSQL JSON values on read.
    if (
        dialect_name == "postgresql"
        and type(expected).__name__ == "JSONList"
        and type(actual).__name__ in {"JSON", "JSONB"}
    ):
        return True

    # TEXT and wider VARCHAR columns can safely store values allowed by a
    # bounded ORM String. A narrower reflected VARCHAR remains a real mismatch.
    if expected_affinity.__name__ == "String" and actual_affinity.__name__ == "String":
        expected_length = getattr(expected, "length", None)
        actual_length = getattr(actual, "length", None)
        if expected_length is not None and (actual_length is None or actual_length >= expected_length):
            return True

    if expected_affinity != actual_affinity:
        return False
    for attribute in ("length", "precision", "scale"):
        expected_value = getattr(expected, attribute, None)
        actual_value = getattr(actual, attribute, None)
        if expected_value is not None and expected_value != actual_value:
            return False
    expected_timezone = getattr(expected, "timezone", None)
    actual_timezone = getattr(actual, "timezone", None)
    if dialect_name in {"postgresql", "oracle"} and expected_timezone is not None and expected_timezone != actual_timezone:
        return False
    return True

def database_schema_differences(bind=None):
    """Compare ORM-owned tables, columns, indexes, unique constraints and foreign keys."""
    from sqlalchemy import inspect, text
    from sqlalchemy.engine import Engine

    target = bind or engine
    inspector = inspect(target)
    existing_tables = set(inspector.get_table_names())
    valid_postgres_index_names = None
    if target.dialect.name == "postgresql":
        # Catalog presence alone is insufficient: PostgreSQL can retain an
        # invalid/not-ready index after an interrupted concurrent build.
        index_status_query = text("""
            SELECT index_class.relname
            FROM pg_index AS index_data
            JOIN pg_class AS index_class ON index_class.oid = index_data.indexrelid
            JOIN pg_class AS table_class ON table_class.oid = index_data.indrelid
            JOIN pg_namespace AS table_schema ON table_schema.oid = table_class.relnamespace
            WHERE table_schema.nspname = current_schema()
              AND index_data.indisvalid
              AND index_data.indisready
              AND index_data.indislive
        """)
        if isinstance(target, Engine):
            with target.connect() as connection:
                valid_postgres_index_names = set(
                    connection.execute(index_status_query).scalars()
                )
        else:
            valid_postgres_index_names = set(
                target.execute(index_status_query).scalars()
            )
    differences = []

    for table_name, table in Base.metadata.tables.items():
        if table_name not in existing_tables:
            differences.append(f"{table_name} (table missing)")
            continue

        reflected_columns = {
            column["name"]: column for column in inspector.get_columns(table_name)
        }
        missing_columns = sorted(
            column.name for column in table.columns if column.name not in reflected_columns
        )
        if missing_columns:
            differences.append(f"{table_name}: missing columns {', '.join(missing_columns)}")

        def describe_schema_type(value):
            affinity = getattr(value, "_type_affinity", type(value))
            return {
                "class": type(value).__name__,
                "affinity": getattr(affinity, "__name__", str(affinity)),
                "enum_labels": getattr(value, "enums", None),
                "length": getattr(value, "length", None),
                "precision": getattr(value, "precision", None),
                "scale": getattr(value, "scale", None),
            }

        type_mismatch_details = sorted(
            (
                column.name,
                describe_schema_type(column.type),
                describe_schema_type(reflected_columns[column.name]["type"]),
            )
            for column in table.columns
            if column.name in reflected_columns
            and not _schema_column_types_compatible(
                column.type, reflected_columns[column.name]["type"], target.dialect.name
            )
        )
        if type_mismatch_details:
            names = ", ".join(name for name, _, _ in type_mismatch_details)
            details = "; ".join(
                f"{name}: expected {expected}; actual {actual}"
                for name, expected, actual in type_mismatch_details
            )
            differences.append(
                f"{table_name}: data types differ for {names}; details: {details}"
            )

        expected_primary_key = tuple(column.name for column in table.primary_key.columns)
        actual_primary_key = tuple(inspector.get_pk_constraint(table_name).get("constrained_columns") or [])
        if expected_primary_key != actual_primary_key:
            differences.append(
                f"{table_name}: primary key differs (expected {expected_primary_key}, actual {actual_primary_key})"
            )

        # Nullability is part of the persisted data contract. Do not silently
        # accept a nullable production column where the ORM requires a value.
        nullability_mismatches = sorted(
            column.name
            for column in table.columns
            if column.name in reflected_columns
            and bool(reflected_columns[column.name].get("nullable", True)) != bool(column.nullable)
        )
        if nullability_mismatches:
            differences.append(
                f"{table_name}: nullability differs for {', '.join(nullability_mismatches)}"
            )

        def normalize_fk_action(value):
            normalized = str(value or "").strip().upper().replace("_", " ")
            # PostgreSQL reports the default NO ACTION explicitly while
            # SQLAlchemy metadata commonly leaves the equivalent action unset.
            return None if normalized in {"", "NO ACTION"} else normalized

        expected_foreign_keys = set()
        for constraint in table.foreign_key_constraints:
            local_columns = tuple(element.parent.name for element in constraint.elements)
            referred_table = next(iter(constraint.elements)).column.table.name
            referred_columns = tuple(element.column.name for element in constraint.elements)
            ondelete = normalize_fk_action(next(iter(constraint.elements)).ondelete)
            onupdate = normalize_fk_action(next(iter(constraint.elements)).onupdate)
            expected_foreign_keys.add(
                (local_columns, referred_table, referred_columns, ondelete, onupdate)
            )
        actual_foreign_keys = {
            (
                tuple(item.get("constrained_columns") or []),
                item.get("referred_table"),
                tuple(item.get("referred_columns") or []),
                normalize_fk_action((item.get("options") or {}).get("ondelete")),
                normalize_fk_action((item.get("options") or {}).get("onupdate")),
            )
            for item in inspector.get_foreign_keys(table_name)
        }
        missing_foreign_keys = expected_foreign_keys - actual_foreign_keys
        if missing_foreign_keys:
            differences.append(
                f"{table_name}: missing foreign keys or foreign-key actions "
                + "; ".join(
                    f"{local} -> {remote_table}({remote}) "
                    f"[ondelete={ondelete or 'NO ACTION'}, onupdate={onupdate or 'NO ACTION'}]"
                    for local, remote_table, remote, ondelete, onupdate in sorted(
                        missing_foreign_keys,
                        key=lambda item: tuple(str(value) for value in item),
                    )
                )
            )

        expected_unique_constraints = {
            tuple(sorted(column.name for column in constraint.columns))
            for constraint in table.constraints
            if constraint.__class__.__name__ == "UniqueConstraint"
        }
        actual_unique_constraints = {
            tuple(sorted(item.get("column_names") or []))
            for item in inspector.get_unique_constraints(table_name)
        }
        # PostgreSQL may expose a UNIQUE constraint through its backing unique
        # index, and migrations may create an equivalent standalone unique
        # index. Both enforce the same relational invariant; readiness should
        # not report drift when the required uniqueness is already enforced.
        actual_unique_constraints.update(
            tuple(sorted(item.get("column_names") or []))
            for item in inspector.get_indexes(table_name)
            if (
                item.get("unique")
                and item.get("column_names")
                # A partial unique index only constrains rows satisfying its
                # predicate; it cannot replace a full UNIQUE constraint.
                and (item.get("dialect_options") or {}).get(
                    f"{target.dialect.name}_where"
                ) is None
                and item.get("filter_definition") is None
                and (
                    valid_postgres_index_names is None
                    or str(item.get("name") or "") in valid_postgres_index_names
                )
            )
        )
        missing_unique_constraints = expected_unique_constraints - actual_unique_constraints
        if missing_unique_constraints:
            differences.append(
                f"{table_name}: missing unique constraints "
                + "; ".join(", ".join(columns) for columns in sorted(missing_unique_constraints))
            )

        def strip_outer_predicate_parentheses(value):
            value = value.strip()
            while value.startswith("(") and value.endswith(")"):
                depth = 0
                in_string = False
                encloses_all = True
                position = 0
                while position < len(value):
                    character = value[position]
                    if character == "'":
                        if in_string and position + 1 < len(value) and value[position + 1] == "'":
                            position += 2
                            continue
                        in_string = not in_string
                    elif not in_string and character == "(":
                        depth += 1
                    elif not in_string and character == ")":
                        depth -= 1
                        if depth == 0 and position != len(value) - 1:
                            encloses_all = False
                            break
                    position += 1
                if not encloses_all or depth != 0 or in_string:
                    break
                value = value[1:-1].strip()
            return value

        def split_top_level_and(value):
            clauses = []
            depth = 0
            in_string = False
            start_position = 0
            position = 0
            while position < len(value):
                character = value[position]
                if character == "'":
                    if in_string and position + 1 < len(value) and value[position + 1] == "'":
                        position += 2
                        continue
                    in_string = not in_string
                elif not in_string and character == "(":
                    depth += 1
                elif not in_string and character == ")":
                    depth -= 1
                elif not in_string and depth == 0 and value[position:position + 5] == " and ":
                    clauses.append(value[start_position:position].strip())
                    position += 5
                    start_position = position
                    continue
                position += 1
            clauses.append(value[start_position:].strip())
            return [clause for clause in clauses if clause]

        def normalize_index_predicate(value):
            if value is None:
                return None
            literal_values = {}

            def preserve_literal(match):
                literal = match.group(0)
                token = "__literal_" + literal.encode("utf-8").hex() + "__"
                literal_values[token] = literal
                return token

            expression = re.sub(r"'(?:''|[^'])*'", preserve_literal, str(value).strip())
            expression = " ".join(expression.split()).casefold().replace('"', "")
            expression = re.sub(
                r"::(?:character varying|double precision|timestamp with time zone|timestamp without time zone|[a-z_][a-z0-9_]*)(?:\[\])?",
                "",
                expression,
            )
            expression = strip_outer_predicate_parentheses(expression)
            clauses = []
            for clause in split_top_level_and(expression):
                clause = strip_outer_predicate_parentheses(clause)
                clause = re.sub(
                    r"=\s*any\s*\(\s*\(*\s*array\s*\[(.*?)\]\s*\)*\s*\)",
                    lambda match: "in (" + match.group(1) + ")",
                    clause,
                )
                clause = re.sub(r"\(\s*([a-z_][a-z0-9_]*)\s*\)", r"\1", clause)
                clause = re.sub(r"\s*=\s*", " = ", clause)
                clause = re.sub(r"\s*,\s*", ", ", clause)
                clauses.append(" ".join(clause.split()))
            normalized = " AND ".join(sorted(clauses))
            for token, literal_value in literal_values.items():
                normalized = normalized.replace(token, literal_value)
            return normalized or None

        def expected_index_predicate(index):
            dialect_options = index.dialect_options.get(target.dialect.name, {})
            return normalize_index_predicate(dialect_options.get("where"))

        expected_indexes = set()
        for index in table.indexes:
            # B-tree column order is part of the query contract: an index on
            # (person_id, created_at) does not replace one on (created_at, person_id).
            # Preserve declared order instead of treating composite indexes as sets.
            columns = tuple(
                expression.name for expression in index.expressions if hasattr(expression, "name")
            )
            if columns and len(columns) == len(index.expressions):
                expected_indexes.add(
                    (columns, bool(index.unique), expected_index_predicate(index))
                )
        actual_indexes = set()
        for item in inspector.get_indexes(table_name):
            columns = item.get("column_names") or []
            if not columns:
                continue
            dialect_options = item.get("dialect_options") or {}
            predicate = dialect_options.get(f"{target.dialect.name}_where")
            if predicate is None:
                predicate = item.get("filter_definition")
            if (
                valid_postgres_index_names is not None
                and str(item.get("name") or "") not in valid_postgres_index_names
            ):
                continue
            actual_indexes.add((
                tuple(columns),
                bool(item.get("unique", False)),
                normalize_index_predicate(predicate),
            ))
        missing_indexes = expected_indexes - actual_indexes
        if missing_indexes:
            differences.append(
                f"{table_name}: missing indexes or index predicates "
                + "; ".join(
                    f"{columns} (unique={unique}, predicate={predicate or 'none'})"
                    for columns, unique, predicate in sorted(
                        missing_indexes,
                        key=lambda item: (item[0], item[1], item[2] or ""),
                    )
                )
            )

    return differences


# Local development keeps its low-friction SQLite bootstrap. Railway production
# must run reviewed Alembic migrations before ASGI startup; create_all() cannot
# alter existing PostgreSQL tables and must not silently mutate production schema.
import app.models.qwen_background_job  # register Qwen jobs before local create_all
import app.models.improvement_training_example  # register consent-gated improvement examples
import app.models.privacy_delivery  # register privacy and handoff lifecycle tables
import app.models.appointment_workspace  # register durable appointment workflow records before local schema bootstrap
import app.models.open_loop  # register persistent open-loop tables without importing API routes
import app.models.workspace_activity  # register durable caregiver-specific Today visit history
import app.models.ai_output_governance  # register shared AI proposal and decision records
import app.models.caregiver_access  # register caregiver membership, invitation and transfer tables before local bootstrap
import app.models.operational_worker_heartbeat  # register durable worker health table before local schema bootstrap
import app.models.care  # register core care-record tables for schema verification and local bootstrap
import app.models.cuaf  # register CUAF authorization provenance before local metadata bootstrap


# Metadata bootstrap is strictly a local SQLite convenience. Running Alembic
# against PostgreSQL imports this module to load model metadata; create_all()
# there would pre-create new tables before their reviewed migrations execute.
if engine.dialect.name == "sqlite" and not RAILWAY_RUNTIME:
    Base.metadata.create_all(bind=engine)
    ensure_database_schema()
