from app.core.runtime_role_certification import collect_runtime_role_certification


class _Result:
    def __init__(self, row):
        self.row = row

    def mappings(self):
        return self

    def one(self):
        return self.row


class _Connection:
    class _Dialect:
        name = "postgresql"

    dialect = _Dialect()

    def __init__(self, checks):
        self.checks = checks
        self.executed = False

    def execute(self, statement):
        self.executed = True
        sql = str(statement).lower()
        assert "pg_has_role" in sql
        assert "access_policy_decisions" in sql
        assert "has_table_privilege" in sql
        assert "pg_has_database_privilege(current_user, current_database(), 'create'::text)" in sql
        assert "pg_has_role(current_user, granted.oid, 'member'::text)" in sql
        assert "has_schema_privilege(current_user, namespace.oid, 'create'::text)" in sql
        assert "has_table_privilege(current_user, relation.oid, 'truncate'::text)" in sql
        return _Result(self.checks)


def test_runtime_role_certification_accepts_only_complete_restricted_posture():
    checks = {
        "identity_matches": True,
        "role_flags_restricted": True,
        "no_elevated_memberships": True,
        "no_application_table_ownership": True,
        "no_database_or_schema_ddl": True,
        "no_application_table_ddl": True,
        "scal_ledger_present": True,
        "no_scal_ledger_mutation_privilege": True,
        "no_executable_security_definer_functions": True,
    }
    connection = _Connection(checks)
    report = collect_runtime_role_certification(connection)
    assert connection.executed is True
    assert report == {
        "status": "restricted",
        "restricted": True,
        "checks": checks,
    }


def test_runtime_role_certification_fails_closed_for_privileged_database_role():
    checks = {
        "identity_matches": True,
        "role_flags_restricted": False,
        "no_elevated_memberships": True,
        "no_application_table_ownership": False,
        "no_database_or_schema_ddl": False,
        "no_application_table_ddl": False,
        "scal_ledger_present": True,
        "no_scal_ledger_mutation_privilege": False,
        "no_executable_security_definer_functions": True,
    }
    report = collect_runtime_role_certification(_Connection(checks))
    assert report["status"] == "blocked"
    assert report["restricted"] is False
    assert report["checks"] == checks


def test_runtime_role_certification_fails_closed_when_scal_ledger_is_missing():
    checks = {
        "identity_matches": True,
        "role_flags_restricted": True,
        "no_elevated_memberships": True,
        "no_application_table_ownership": True,
        "no_database_or_schema_ddl": True,
        "no_application_table_ddl": True,
        "scal_ledger_present": False,
        "no_scal_ledger_mutation_privilege": True,
        "no_executable_security_definer_functions": True,
    }
    report = collect_runtime_role_certification(_Connection(checks))
    assert report["status"] == "blocked"
    assert report["restricted"] is False


def test_runtime_role_certification_is_not_applicable_outside_postgresql():
    class SQLiteConnection:
        class _Dialect:
            name = "sqlite"
        dialect = _Dialect()

        def execute(self, statement):
            raise AssertionError("non-PostgreSQL connections must not execute role SQL")

    report = collect_runtime_role_certification(SQLiteConnection())
    assert report == {"status": "not_applicable", "restricted": False, "checks": {}}

def test_runtime_role_certification_blocks_executable_security_definer_functions():
    checks = {
        "identity_matches": True,
        "role_flags_restricted": True,
        "no_elevated_memberships": True,
        "no_application_table_ownership": True,
        "no_database_or_schema_ddl": True,
        "no_application_table_ddl": True,
        "scal_ledger_present": True,
        "no_scal_ledger_mutation_privilege": True,
        "no_executable_security_definer_functions": False,
    }
    report = collect_runtime_role_certification(_Connection(checks))
    assert report["status"] == "blocked"
    assert report["restricted"] is False

def test_runtime_role_certification_executes_against_real_postgresql():
    import os

    import pytest
    from sqlalchemy import create_engine

    from app.core.runtime_role_certification import collect_runtime_role_certification

    database_url = os.getenv("TEST_POSTGRES_URL") or os.getenv("DATABASE_URL") or ""
    if not database_url.startswith(("postgresql://", "postgresql+psycopg2://", "postgresql+psycopg://")):
        pytest.skip("A real PostgreSQL connection is required for runtime-role SQL verification.")
    if database_url.startswith("postgresql+psycopg://"):
        database_url = database_url.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)

    engine = create_engine(database_url, pool_pre_ping=True)
    try:
        with engine.connect() as connection:
            report = collect_runtime_role_certification(connection)
        assert report["status"] in {"restricted", "blocked"}
        assert isinstance(report["restricted"], bool)
        assert report["checks"]
        assert set(report["checks"]) == {
            "identity_matches",
            "role_flags_restricted",
            "no_elevated_memberships",
            "no_application_table_ownership",
            "no_database_or_schema_ddl",
            "no_application_table_ddl",
            "scal_ledger_present",
            "no_scal_ledger_mutation_privilege",
            "no_executable_security_definer_functions",
        }
    finally:
        engine.dispose()

