"""Deployment-safe database URL handling."""
import os

from sqlalchemy.engine import make_url


def is_railway_runtime(environ=None) -> bool:
    env = os.environ if environ is None else environ
    return any(
        str(env.get(name, "")).strip()
        for name in ("RAILWAY_PROJECT_ID", "RAILWAY_ENVIRONMENT", "RAILWAY_ENVIRONMENT_NAME")
    )


def normalize_database_url(url: str) -> str:
    value = (url or "").strip()
    if value.startswith("postgres://"):
        return "postgresql+psycopg2://" + value[len("postgres://"):]
    if value.startswith("postgresql://"):
        return "postgresql+psycopg2://" + value[len("postgresql://"):]
    return value


def resolve_migration_database_url(runtime_database_url: str, environ=None) -> str:
    """Prefer a separately provisioned migration identity; never change runtime credentials."""
    env = os.environ if environ is None else environ
    migration_url = str(env.get("SOLENOS_MIGRATION_DATABASE_URL") or "").strip()
    return migration_url or str(runtime_database_url or "").strip()


def migration_database_identity_is_separate(runtime_database_url: str, migration_database_url: str) -> bool:
    """Require distinct login roles pointed at the same PostgreSQL database endpoint."""
    if not runtime_database_url or not migration_database_url:
        return False
    try:
        runtime = make_url(normalize_database_url(runtime_database_url))
        migration = make_url(normalize_database_url(migration_database_url))
    except Exception:
        return False
    return bool(
        runtime.username
        and migration.username
        and runtime.username != migration.username
        and runtime.host == migration.host
        and (runtime.port or 5432) == (migration.port or 5432)
        and runtime.database == migration.database
    )


def configure_database_url(url: str, *, railway_runtime: bool) -> str:
    normalized = normalize_database_url(url)
    if not railway_runtime:
        return normalized
    if not normalized.startswith("postgresql+psycopg2://"):
        raise RuntimeError(
            "Railway requires DATABASE_URL to point to managed PostgreSQL. "
            "SQLite on an application container is not durable production storage."
        )
    parsed = make_url(normalized)
    if parsed.query.get("sslmode") not in {"require", "verify-ca", "verify-full"}:
        parsed = parsed.update_query_dict({"sslmode": "require"})
    return parsed.render_as_string(hide_password=False)


def validate_migration_database_identity(
    runtime_database_url: str,
    migration_database_url: str,
    *,
    required: bool,
) -> None:
    """Prevent production schema changes from running with application credentials."""
    if required and not migration_database_identity_is_separate(
        runtime_database_url, migration_database_url
    ):
        raise RuntimeError(
            "Production/Railway migrations require SOLENOS_MIGRATION_DATABASE_URL "
            "to use a distinct PostgreSQL login on the same database endpoint."
        )


def database_security_posture_blockers(
    runtime_database_url: str,
    migration_database_url: str,
    runtime_role_certification: dict,
    *,
    required: bool,
) -> tuple[str, ...]:
    """Return stable, non-secret blocker codes for the production readiness gate."""
    if not required:
        return ()
    blockers = []
    if not migration_database_identity_is_separate(
        runtime_database_url, migration_database_url
    ):
        blockers.append("migration_identity_not_separate")
    if (
        runtime_role_certification.get("status") != "restricted"
        or runtime_role_certification.get("restricted") is not True
    ):
        blockers.append("runtime_role_not_restricted")
    return tuple(blockers)
