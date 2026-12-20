import pytest

from app.core.database_config import (
    configure_database_url,
    is_railway_runtime,
    normalize_database_url,
    resolve_migration_database_url,
    migration_database_identity_is_separate,
    validate_migration_database_identity,
    database_security_posture_blockers,
)


def test_railway_runtime_detection():
    assert is_railway_runtime({"RAILWAY_PROJECT_ID": "project"})
    assert not is_railway_runtime({})


@pytest.mark.parametrize("url", [
    "postgres://user:pass@db.example:5432/solenos",
    "postgresql://user:pass@db.example:5432/solenos",
])
def test_postgres_urls_normalize_to_installed_driver(url):
    assert normalize_database_url(url).startswith("postgresql+psycopg2://")


def test_railway_rejects_sqlite_as_non_durable_production_storage():
    with pytest.raises(RuntimeError, match="requires DATABASE_URL|requires DATABASE_URL|Railway requires DATABASE_URL"):
        configure_database_url("sqlite:///./solenos.db", railway_runtime=True)


def test_railway_postgres_requires_tls():
    configured = configure_database_url(
        "postgresql://user:secret@db.example:5432/solenos",
        railway_runtime=True,
    )
    assert configured.startswith("postgresql+psycopg2://")
    assert "sslmode=require" in configured


def test_stronger_tls_mode_is_preserved():
    configured = configure_database_url(
        "postgresql://user:secret@db.example:5432/solenos?sslmode=verify-full",
        railway_runtime=True,
    )
    assert "sslmode=verify-full" in configured


def test_local_sqlite_remains_available_for_development():
    assert configure_database_url("sqlite:///./solenos.db", railway_runtime=False) == (
        "sqlite:///./solenos.db"
    )

def test_migration_database_url_prefers_separate_migration_identity():
    runtime_url = "postgresql://runtime:secret@db.example:5432/solenos"
    migration_url = "postgresql://migrator:secret@db.example:5432/solenos"
    assert resolve_migration_database_url(
        runtime_url,
        {"SOLENOS_MIGRATION_DATABASE_URL": migration_url},
    ) == migration_url


def test_migration_database_url_falls_back_to_runtime_url_when_not_provisioned():
    runtime_url = "postgresql://runtime:secret@db.example:5432/solenos"
    assert resolve_migration_database_url(runtime_url, {}) == runtime_url

def test_blank_migration_database_url_falls_back_to_runtime_url():
    runtime_url = "postgresql://runtime:secret@db.example:5432/solenos"
    assert resolve_migration_database_url(
        runtime_url,
        {"SOLENOS_MIGRATION_DATABASE_URL": "   "},
    ) == runtime_url

def test_migration_identity_must_use_a_distinct_login_on_the_same_database():
    runtime = "postgresql://solenos_runtime:runtime-secret@db.example:5432/solenos"
    migration = "postgresql://solenos_migrator:migration-secret@db.example:5432/solenos"
    assert migration_database_identity_is_separate(runtime, migration)


@pytest.mark.parametrize("migration", [
    "postgresql://solenos_runtime:other-secret@db.example:5432/solenos",
    "postgresql://solenos_migrator:secret@other.example:5432/solenos",
    "postgresql://solenos_migrator:secret@db.example:5432/other_database",
    "",
])
def test_migration_identity_rejects_same_role_or_different_database_target(migration):
    runtime = "postgresql://solenos_runtime:runtime-secret@db.example:5432/solenos"
    assert not migration_database_identity_is_separate(runtime, migration)



def test_production_migrations_require_a_distinct_database_login():
    runtime = "postgresql://solenos_runtime:runtime-secret@db.example:5432/solenos"
    migration = "postgresql://solenos_migrator:migration-secret@db.example:5432/solenos"
    validate_migration_database_identity(runtime, migration, required=True)


def test_production_migrations_reject_runtime_credentials_fallback():
    runtime = "postgresql://solenos_runtime:runtime-secret@db.example:5432/solenos"
    with pytest.raises(RuntimeError, match="SOLENOS_MIGRATION_DATABASE_URL"):
        validate_migration_database_identity(runtime, runtime, required=True)


def test_nonproduction_migrations_keep_local_and_ci_fallback():
    runtime = "postgresql://postgres:postgres@localhost:5432/solenos_test"
    validate_migration_database_identity(runtime, runtime, required=False)


def test_production_readiness_blocks_missing_migration_identity_and_unrestricted_role():
    runtime = "postgresql://solenos_runtime:runtime-secret@db.example:5432/solenos"
    blockers = database_security_posture_blockers(
        runtime,
        "",
        {"status": "blocked", "restricted": False},
        required=True,
    )
    assert blockers == ("migration_identity_not_separate", "runtime_role_not_restricted")


def test_production_readiness_accepts_separate_migration_identity_and_restricted_role():
    runtime = "postgresql://solenos_runtime:runtime-secret@db.example:5432/solenos"
    migration = "postgresql://solenos_migrator:migration-secret@db.example:5432/solenos"
    assert database_security_posture_blockers(
        runtime,
        migration,
        {"status": "restricted", "restricted": True},
        required=True,
    ) == ()


def test_nonproduction_readiness_does_not_require_production_role_certification():
    assert database_security_posture_blockers(
        "sqlite:///./solenos.db",
        "",
        {"status": "not_applicable", "restricted": False},
        required=False,
    ) == ()
