from contextlib import contextmanager

from scripts.postgres_security_posture import collect_postgres_security_posture


class _Result:
    def __init__(self, *, one=None, rows=None):
        self._one = one
        self._rows = rows or []

    def mappings(self):
        return self

    def one(self):
        return self._one

    def all(self):
        return self._rows


class _Connection:
    def __init__(self, identity, tables, policies):
        self.identity = identity
        self.tables = tables
        self.policies = policies

    def execute(self, statement):
        sql = str(statement)
        if "current_user AS current_role" in sql:
            return _Result(one=self.identity)
        if "information_schema.columns" in sql:
            return _Result(rows=self.tables)
        if "FROM pg_policies" in sql:
            return _Result(rows=self.policies)
        raise AssertionError(f"Unexpected posture query: {sql[:120]}")


class _Bind:
    class _Dialect:
        name = "postgresql"

    dialect = _Dialect()

    def __init__(self, connection):
        self.connection = connection

    @contextmanager
    def connect(self):
        yield self.connection


def test_posture_report_detects_unforced_tenant_tables_and_privileged_role():
    identity = {
        "current_role": "solenos_app",
        "session_role": "solenos_admin",
        "current_role_is_superuser": False,
        "current_role_bypasses_rls": False,
        "session_role_is_superuser": True,
        "session_role_bypasses_rls": True,
    }
    tables = [
        {
            "schema_name": "public",
            "table_name": "care_events",
            "table_owner": "solenos_admin",
            "rls_enabled": True,
            "rls_forced": False,
        },
        {
            "schema_name": "public",
            "table_name": "evidence",
            "table_owner": "solenos_admin",
            "rls_enabled": False,
            "rls_forced": False,
        },
    ]
    policies = [
        {
            "schema_name": "public",
            "table_name": "care_events",
            "policy_name": "care_events_person_scope",
            "permissive": "PERMISSIVE",
            "roles": ["solenos_app"],
            "command": "ALL",
            "using_expression": "person_id = current_setting('app.current_person_id')",
            "check_expression": "person_id = current_setting('app.current_person_id')",
        }
    ]
    report = collect_postgres_security_posture(
        _Bind(_Connection(identity, tables, policies))
    )
    assert report["tenant_table_count"] == 2
    assert report["role_is_restricted"] is False
    assert len(report["tenant_tables_missing_forced_rls_or_policy"]) == 2
    assert report["tenant_tables"][0]["has_policy"] is True
    assert report["tenant_tables"][0]["rls_forced"] is False
    assert report["tenant_tables"][1]["has_policy"] is False


def test_posture_report_does_not_confuse_policy_presence_with_rls_enforcement():
    identity = {
        "current_role": "solenos_app",
        "session_role": "solenos_app",
        "current_role_is_superuser": False,
        "current_role_bypasses_rls": False,
        "session_role_is_superuser": False,
        "session_role_bypasses_rls": False,
    }
    tables = [{
        "schema_name": "public",
        "table_name": "care_events",
        "table_owner": "migration_owner",
        "rls_enabled": True,
        "rls_forced": True,
    }]
    policies = [{
        "schema_name": "public",
        "table_name": "care_events",
        "policy_name": "care_events_person_scope",
        "permissive": "PERMISSIVE",
        "roles": ["solenos_app"],
        "command": "ALL",
        "using_expression": "true",
        "check_expression": "true",
    }]
    report = collect_postgres_security_posture(
        _Bind(_Connection(identity, tables, policies))
    )
    assert report["role_is_restricted"] is True
    assert report["rls_coverage_complete"] is False
    assert report["tenant_tables"][0]["has_tenant_context_policy_signal"] is False
    assert report["tenant_tables_missing_forced_rls_or_policy"][0]["table_name"] == "care_events"


def test_non_postgres_database_is_rejected():
    class SQLiteBind:
        class _Dialect:
            name = "sqlite"
        dialect = _Dialect()

    import pytest
    with pytest.raises(RuntimeError, match="PostgreSQL is required"):
        collect_postgres_security_posture(SQLiteBind())


def test_posture_report_requires_forced_rls_and_policy_for_coverage():
    identity = {
        "current_role": "solenos_app",
        "session_role": "solenos_app",
        "current_role_is_superuser": False,
        "current_role_bypasses_rls": False,
        "session_role_is_superuser": False,
        "session_role_bypasses_rls": False,
    }
    tables = [{
        "schema_name": "public",
        "table_name": "care_events",
        "table_owner": "migration_owner",
        "rls_enabled": True,
        "rls_forced": True,
    }]
    policies = [{
        "schema_name": "public",
        "table_name": "care_events",
        "policy_name": "care_events_person_scope",
        "permissive": "PERMISSIVE",
        "roles": ["solenos_app"],
        "command": "ALL",
        "using_expression": "person_id = current_setting('app.current_person_id', true)",
        "check_expression": "person_id = current_setting('app.current_person_id', true)",
    }]
    report = collect_postgres_security_posture(
        _Bind(_Connection(identity, tables, policies))
    )
    assert report["role_is_restricted"] is True
    assert report["rls_coverage_complete"] is True
    assert report["tenant_tables"][0]["has_tenant_context_policy_signal"] is True
    assert report["tenant_tables_missing_forced_rls_or_policy"] == []


