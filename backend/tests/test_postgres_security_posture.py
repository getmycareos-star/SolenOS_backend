from contextlib import contextmanager

from scripts.postgres_security_posture import collect_postgres_security_posture


def _identity(**overrides):
    values = {
        "current_role": "solenos_app",
        "session_role": "solenos_app",
        "current_role_is_superuser": False,
        "current_role_bypasses_rls": False,
        "current_role_can_create_roles": False,
        "current_role_can_create_databases": False,
        "current_role_can_replicate": False,
        "current_role_inherits_memberships": True,
        "current_role_can_login": True,
        "session_role_is_superuser": False,
        "session_role_bypasses_rls": False,
        "session_role_can_create_roles": False,
        "session_role_can_create_databases": False,
        "session_role_can_replicate": False,
    }
    values.update(overrides)
    return values


class _Result:
    def __init__(self, *, one=None, rows=None, first=None):
        self._one = one
        self._rows = rows or []
        self._first = first

    def mappings(self):
        return self

    def one(self):
        return self._one

    def all(self):
        return self._rows

    def first(self):
        return self._first


class _Connection:
    def __init__(
        self, identity, tables, policies, memberships=None,
        database_privileges=None, schemas=None, scal_privileges=None,
        security_definer_functions=None,
    ):
        self.identity = identity
        self.tables = tables
        self.policies = policies
        self.memberships = memberships or []
        self.database_privileges = database_privileges or {
            "database_name": "solenos_test",
            "database_owner": "migration_owner",
            "can_connect": True,
            "can_create_schema": False,
            "can_create_temp": True,
        }
        self.schemas = schemas or [{
            "schema_name": "public",
            "schema_owner": "migration_owner",
            "can_use": True,
            "can_create": False,
        }]
        self.scal_privileges = scal_privileges or {
            "can_select": True,
            "can_insert": True,
            "can_update": False,
            "can_delete": False,
            "can_truncate": False,
            "can_create_triggers": False,
            "table_owner": "migration_owner",
        }
        self.security_definer_functions = security_definer_functions or []

    def execute(self, statement):
        sql = str(statement)
        if "current_user AS current_role" in sql:
            return _Result(one=self.identity)
        if "FROM pg_roles AS granted" in sql:
            return _Result(rows=self.memberships)
        if "FROM pg_database AS database" in sql:
            return _Result(one=self.database_privileges)
        if "FROM pg_namespace AS namespace" in sql:
            return _Result(rows=self.schemas)
        if "information_schema.columns" in sql:
            return _Result(rows=self.tables)
        if "relation.relname = 'access_policy_decisions'" in sql:
            return _Result(first=self.scal_privileges)
        if "FROM pg_proc AS p" in sql:
            return _Result(rows=self.security_definer_functions)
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
    identity = _identity(
        current_role="solenos_app",
        session_role="solenos_admin",
        session_role_is_superuser=True,
        session_role_bypasses_rls=True,
    )
    tables = [
        {
            "schema_name": "public",
            "table_name": "care_events",
            "has_person_id": True,
            "table_owner": "solenos_admin",
            "rls_enabled": True,
            "rls_forced": False,
            "can_truncate": False,
            "can_create_triggers": False,
        },
        {
            "schema_name": "public",
            "table_name": "evidence",
            "has_person_id": True,
            "table_owner": "solenos_admin",
            "rls_enabled": False,
            "rls_forced": False,
            "can_truncate": False,
            "can_create_triggers": False,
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
    assert report["role_restriction_failures"]["session_role_differs_from_current_role"] is True


def test_posture_report_does_not_confuse_policy_presence_with_rls_enforcement():
    identity = _identity()
    tables = [{
        "schema_name": "public",
        "table_name": "care_events",
        "has_person_id": True,
        "table_owner": "migration_owner",
        "rls_enabled": True,
        "rls_forced": True,
        "can_truncate": False,
        "can_create_triggers": False,
    }]
    policies = [{
        "schema_name": "public",
        "table_name": "care_events",
            "has_person_id": True,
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


def test_posture_report_rejects_privileged_membership_and_scal_mutation_grants():
    identity = _identity()
    memberships = [{
        "role_name": "pg_write_all_data",
        "is_superuser": False,
        "bypasses_rls": False,
        "can_create_roles": False,
        "can_create_databases": False,
        "can_replicate": False,
    }]
    scal_privileges = {
        "can_select": True,
        "can_insert": True,
        "can_update": False,
        "can_delete": True,
        "can_truncate": False,
        "can_create_triggers": False,
        "table_owner": "migration_owner",
    }
    report = collect_postgres_security_posture(
        _Bind(_Connection(
            identity, [], [], memberships=memberships,
            scal_privileges=scal_privileges,
        ))
    )
    assert report["role_is_restricted"] is False
    assert report["elevated_role_memberships"][0]["role_name"] == "pg_write_all_data"
    assert report["role_restriction_failures"]["scal_ledger_mutation_privilege"] is True


def test_posture_report_rejects_runtime_schema_and_table_ddl_privileges():
    identity = _identity()
    database_privileges = {
        "database_name": "solenos_test",
        "database_owner": "migration_owner",
        "can_connect": True,
        "can_create_schema": False,
        "can_create_temp": True,
    }
    schemas = [{
        "schema_name": "public",
        "schema_owner": "migration_owner",
        "can_use": True,
        "can_create": True,
    }]
    tables = [{
        "schema_name": "public",
        "table_name": "care_events",
        "has_person_id": True,
        "table_owner": "migration_owner",
        "rls_enabled": False,
        "rls_forced": False,
        "can_truncate": True,
        "can_create_triggers": False,
    }]
    report = collect_postgres_security_posture(
        _Bind(_Connection(
            identity, tables, [],
            database_privileges=database_privileges,
            schemas=schemas,
        ))
    )
    assert report["role_is_restricted"] is False
    assert report["role_restriction_failures"]["database_or_schema_create_privilege"] is True
    assert report["role_restriction_failures"]["tenant_table_truncate_or_trigger_privilege"] is True


def test_non_postgres_database_is_rejected():
    class SQLiteBind:
        class _Dialect:
            name = "sqlite"
        dialect = _Dialect()

    import pytest
    with pytest.raises(RuntimeError, match="PostgreSQL is required"):
        collect_postgres_security_posture(SQLiteBind())


def test_posture_report_requires_forced_rls_and_policy_for_coverage():
    identity = _identity()
    tables = [{
        "schema_name": "public",
        "table_name": "care_events",
        "has_person_id": True,
        "table_owner": "migration_owner",
        "rls_enabled": True,
        "rls_forced": True,
        "can_truncate": False,
        "can_create_triggers": False,
    }]
    policies = [{
        "schema_name": "public",
        "table_name": "care_events",
            "has_person_id": True,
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

def test_posture_report_blocks_executable_security_definer_functions_until_reviewed():
    identity = _identity()
    security_definer_functions = [{
        "schema_name": "public",
        "function_name": "unsafe_definer_candidate",
        "function_owner": "migration_owner",
        "function_settings": None,
        "executable_by_current_role": True,
    }]
    report = collect_postgres_security_posture(
        _Bind(_Connection(
            identity, [], [],
            security_definer_functions=security_definer_functions,
        ))
    )
    assert report["role_is_restricted"] is False
    assert report["role_restriction_failures"]["executable_security_definer_functions"] == security_definer_functions




def test_tenant_inventory_includes_caregiver_columns_and_indirect_person_foreign_keys():
    identity = _identity()
    tables = [
        {
            "schema_name": "public",
            "table_name": "caregiver_only_rows",
            "has_person_id": False,
            "has_caregiver_id": True,
            "person_foreign_key_columns": [],
            "table_owner": "migration_owner",
            "rls_enabled": False,
            "rls_forced": False,
            "can_truncate": False,
            "can_create_triggers": False,
        },
        {
            "schema_name": "public",
            "table_name": "person_linked_rows",
            "has_person_id": False,
            "has_caregiver_id": False,
            "person_foreign_key_columns": ["recipient_ref"],
            "table_owner": "migration_owner",
            "rls_enabled": True,
            "rls_forced": True,
            "can_truncate": False,
            "can_create_triggers": False,
        },
    ]
    policies = [{
        "schema_name": "public",
        "table_name": "person_linked_rows",
        "policy_name": "person_linked_rows_scope",
        "permissive": "PERMISSIVE",
        "roles": ["solenos_app"],
        "command": "ALL",
        "using_expression": "recipient_ref = current_setting('app.current_person_id', true)",
        "check_expression": "recipient_ref IS NOT NULL AND current_setting('app.current_person_id', true) <> ''",
    }]
    report = collect_postgres_security_posture(
        _Bind(_Connection(identity, tables, policies))
    )
    by_name = {row["table_name"]: row for row in report["tenant_tables"]}
    assert set(by_name) == {"caregiver_only_rows", "person_linked_rows"}
    assert by_name["caregiver_only_rows"]["required_tenant_context_settings"] == [
        "app.current_caregiver_id"
    ]
    assert by_name["person_linked_rows"]["required_tenant_context_settings"] == [
        "app.current_person_id"
    ]
    assert by_name["person_linked_rows"]["has_tenant_context_policy_signal"] is True
    assert report["tenant_inventory_is_conservative_candidate_set"] is True
    assert report["rls_coverage_complete"] is False


def test_caregiver_keyed_table_requires_caregiver_context_in_policy():
    identity = _identity()
    tables = [{
        "schema_name": "public",
        "table_name": "caregiver_private_rows",
        "has_person_id": False,
        "has_caregiver_id": True,
        "person_foreign_key_columns": [],
        "table_owner": "migration_owner",
        "rls_enabled": True,
        "rls_forced": True,
        "can_truncate": False,
        "can_create_triggers": False,
    }]
    policies = [{
        "schema_name": "public",
        "table_name": "caregiver_private_rows",
        "policy_name": "caregiver_private_rows_scope",
        "permissive": "PERMISSIVE",
        "roles": ["solenos_app"],
        "command": "ALL",
        "using_expression": "true",
        "check_expression": "true",
    }]
    report = collect_postgres_security_posture(
        _Bind(_Connection(identity, tables, policies))
    )
    row = report["tenant_tables"][0]
    assert row["has_policy"] is True
    assert row["has_tenant_context_policy_signal"] is False
    assert report["rls_coverage_complete"] is False



def test_rls_posture_rejects_a_broad_permissive_policy_even_when_another_policy_is_scoped():
    identity = _identity()
    tables = [{
        "schema_name": "public",
        "table_name": "care_events",
        "has_person_id": True,
        "has_caregiver_id": True,
        "person_foreign_key_columns": [],
        "table_owner": "migration_owner",
        "rls_enabled": True,
        "rls_forced": True,
        "can_truncate": False,
        "can_create_triggers": False,
    }]
    policies = [
        {
            "schema_name": "public",
            "table_name": "care_events",
            "policy_name": "care_events_scoped",
            "permissive": "PERMISSIVE",
            "roles": ["solenos_app"],
            "command": "ALL",
            "using_expression": "person_id = current_setting('app.current_person_id', true) AND caregiver_id = current_setting('app.current_caregiver_id', true)",
            "check_expression": "person_id = current_setting('app.current_person_id', true) AND caregiver_id = current_setting('app.current_caregiver_id', true)",
        },
        {
            "schema_name": "public",
            "table_name": "care_events_legacy_open",
            "permissive": "PERMISSIVE",
            "roles": ["solenos_app"],
            "command": "SELECT",
            "using_expression": "true",
            "check_expression": None,
        },
    ]
    report = collect_postgres_security_posture(
        _Bind(_Connection(identity, tables, policies))
    )
    row = report["tenant_tables"][0]
    assert row["permissive_policy_count"] == 2
    assert row["has_unscoped_permissive_policy"] is True
    assert row["has_tenant_context_policy_signal"] is False
    assert report["rls_coverage_complete"] is False


def test_rls_posture_does_not_treat_restrictive_policy_alone_as_a_granting_policy():
    identity = _identity()
    tables = [{
        "schema_name": "public",
        "table_name": "care_events",
        "has_person_id": True,
        "has_caregiver_id": False,
        "person_foreign_key_columns": [],
        "table_owner": "migration_owner",
        "rls_enabled": True,
        "rls_forced": True,
        "can_truncate": False,
        "can_create_triggers": False,
    }]
    policies = [{
        "schema_name": "public",
        "table_name": "care_events",
        "policy_name": "care_events_restrictive_only",
        "permissive": "RESTRICTIVE",
        "roles": ["solenos_app"],
        "command": "ALL",
        "using_expression": "person_id = current_setting('app.current_person_id', true)",
        "check_expression": "person_id = current_setting('app.current_person_id', true)",
    }]
    report = collect_postgres_security_posture(
        _Bind(_Connection(identity, tables, policies))
    )
    row = report["tenant_tables"][0]
    assert row["applicable_policy_count"] == 1
    assert row["permissive_policy_count"] == 0
    assert row["has_tenant_context_policy_signal"] is False
    assert report["rls_coverage_complete"] is False



def test_upload_capability_ledger_requires_forced_tenant_rls_and_narrow_token_lookup():
    identity = _identity()
    tables = [{
        "schema_name": "public",
        "table_name": "session_upload_capabilities",
        "has_person_id": True,
        "has_caregiver_id": True,
        "has_indirect_person_fk": True,
        "table_owner": "migration_owner",
        "rls_enabled": True,
        "rls_forced": True,
        "can_truncate": False,
        "can_create_triggers": False,
    }]
    policies = [{
        "schema_name": "public",
        "table_name": "session_upload_capabilities",
        "policy_name": "session_upload_capabilities_tenant_scope",
        "permissive": "PERMISSIVE",
        "roles": ["solenos_app"],
        "command": "ALL",
        "using_expression": (
            "(person_id = current_setting('app.current_person_id', true) "
            "AND caregiver_id = current_setting('app.current_caregiver_id', true)) "
            "OR token_hash = current_setting('app.upload_capability_hash', true)"
        ),
        "check_expression": (
            "person_id = current_setting('app.current_person_id', true) "
            "AND caregiver_id = current_setting('app.current_caregiver_id', true)"
        ),
    }]
    report = collect_postgres_security_posture(
        _Bind(_Connection(identity, tables, policies))
    )
    assert report["rls_coverage_complete"] is True
    ledger = next(
        table for table in report["tenant_tables"]
        if table["table_name"] == "session_upload_capabilities"
    )
    assert ledger["rls_enabled"] is True
    assert ledger["rls_forced"] is True
    assert ledger["has_tenant_context_policy_signal"] is True
    assert report["tenant_tables_missing_forced_rls_or_policy"] == []


def test_rls_posture_rejects_scoped_equality_with_unbounded_or_branch():
    identity = _identity()
    tables = [{
        "schema_name": "public",
        "table_name": "care_events",
        "has_person_id": True,
        "has_caregiver_id": False,
        "person_foreign_key_columns": [],
        "table_owner": "migration_owner",
        "rls_enabled": True,
        "rls_forced": True,
        "can_truncate": False,
        "can_create_triggers": False,
    }]
    policies = [{
        "schema_name": "public",
        "table_name": "care_events",
        "policy_name": "care_events_scope_with_bypass",
        "permissive": "PERMISSIVE",
        "roles": ["solenos_app"],
        "command": "ALL",
        "using_expression": (
            "person_id = current_setting('app.current_person_id', true) "
            "OR person_id IS NOT NULL"
        ),
        "check_expression": (
            "person_id = current_setting('app.current_person_id', true) OR true"
        ),
    }]
    report = collect_postgres_security_posture(
        _Bind(_Connection(identity, tables, policies))
    )
    row = report["tenant_tables"][0]
    assert row["has_unscoped_permissive_policy"] is True
    assert row["has_tenant_context_policy_signal"] is False
    assert report["rls_coverage_complete"] is False


def test_rls_posture_allows_only_the_narrow_upload_capability_or_exception():
    identity = _identity()
    tables = [{
        "schema_name": "public",
        "table_name": "session_upload_capabilities",
        "has_person_id": True,
        "has_caregiver_id": True,
        "person_foreign_key_columns": [],
        "table_owner": "migration_owner",
        "rls_enabled": True,
        "rls_forced": True,
        "can_truncate": False,
        "can_create_triggers": False,
    }]
    policies = [{
        "schema_name": "public",
        "table_name": "session_upload_capabilities",
        "policy_name": "session_upload_capabilities_tenant_scope",
        "permissive": "PERMISSIVE",
        "roles": ["solenos_app"],
        "command": "ALL",
        "using_expression": (
            "(person_id = current_setting('app.current_person_id', true) "
            "AND caregiver_id = current_setting('app.current_caregiver_id', true)) "
            "OR (token_hash = current_setting('app.upload_capability_hash', true))"
        ),
        "check_expression": (
            "person_id = current_setting('app.current_person_id', true) "
            "AND caregiver_id = current_setting('app.current_caregiver_id', true)"
        ),
    }]
    report = collect_postgres_security_posture(
        _Bind(_Connection(identity, tables, policies))
    )
    assert report["tenant_tables"][0]["has_tenant_context_policy_signal"] is True
    assert report["rls_coverage_complete"] is True


def test_rls_posture_rejects_constant_tenant_comparison_with_unrelated_context_check():
    identity = _identity()
    tables = [{
        "schema_name": "public",
        "table_name": "care_events",
        "has_person_id": True,
        "has_caregiver_id": False,
        "person_foreign_key_columns": [],
        "table_owner": "migration_owner",
        "rls_enabled": True,
        "rls_forced": True,
        "can_truncate": False,
        "can_create_triggers": False,
    }]
    policies = [{
        "schema_name": "public",
        "table_name": "care_events",
        "policy_name": "care_events_constant_tenant_bypass",
        "permissive": "PERMISSIVE",
        "roles": ["solenos_app"],
        "command": "ALL",
        "using_expression": (
            "person_id = 'person-a' AND "
            "current_setting('app.current_person_id', true) <> ''"
        ),
        "check_expression": (
            "person_id = 'person-a' AND "
            "current_setting('app.current_person_id', true) <> ''"
        ),
    }]
    report = collect_postgres_security_posture(
        _Bind(_Connection(identity, tables, policies))
    )
    assert report["tenant_tables"][0]["has_unscoped_permissive_policy"] is True
    assert report["tenant_tables"][0]["has_tenant_context_policy_signal"] is False
    assert report["rls_coverage_complete"] is False


def test_rls_posture_accepts_direct_nullif_tenant_equality():
    identity = _identity()
    tables = [{
        "schema_name": "public",
        "table_name": "care_events",
        "has_person_id": True,
        "has_caregiver_id": False,
        "person_foreign_key_columns": [],
        "table_owner": "migration_owner",
        "rls_enabled": True,
        "rls_forced": True,
        "can_truncate": False,
        "can_create_triggers": False,
    }]
    policies = [{
        "schema_name": "public",
        "table_name": "care_events",
        "policy_name": "care_events_person_scope",
        "permissive": "PERMISSIVE",
        "roles": ["solenos_app"],
        "command": "ALL",
        "using_expression": "person_id = NULLIF(current_setting('app.current_person_id', true), '')",
        "check_expression": "person_id = NULLIF(current_setting('app.current_person_id', true), '')",
    }]
    report = collect_postgres_security_posture(
        _Bind(_Connection(identity, tables, policies))
    )
    assert report["tenant_tables"][0]["has_tenant_context_policy_signal"] is True
    assert report["rls_coverage_complete"] is True
