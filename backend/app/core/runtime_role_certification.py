"""Cheap read-only runtime-role certification for PostgreSQL readiness.

This intentionally reports booleans only. It does not expose role names,
grants, SQL text or credentials through the public readiness endpoint.
"""
from __future__ import annotations

from sqlalchemy import text


_QUERY = text("""
    SELECT
        current_user = session_user AS identity_matches,
        NOT (
            current_role_meta.rolsuper
            OR current_role_meta.rolbypassrls
            OR current_role_meta.rolcreaterole
            OR current_role_meta.rolcreatedb
            OR current_role_meta.rolreplication
            OR session_role_meta.rolsuper
            OR session_role_meta.rolbypassrls
            OR session_role_meta.rolcreaterole
            OR session_role_meta.rolcreatedb
            OR session_role_meta.rolreplication
        ) AS role_flags_restricted,
        NOT EXISTS (
            SELECT 1
            FROM pg_roles AS granted
            WHERE (
                pg_has_role(current_user, granted.oid, 'MEMBER'::text)
                OR pg_has_role(session_user, granted.oid, 'MEMBER'::text)
            )
              AND (
                granted.rolsuper
                OR granted.rolbypassrls
                OR granted.rolcreaterole
                OR granted.rolcreatedb
                OR granted.rolreplication
                OR granted.rolname IN (
                    'pg_read_all_data', 'pg_write_all_data',
                    'pg_read_server_files', 'pg_write_server_files',
                    'pg_execute_server_program', 'pg_signal_backend',
                    'pg_monitor', 'pg_read_all_settings', 'pg_read_all_stats',
                    'pg_stat_scan_tables', 'pg_database_owner'
                )
              )
        ) AS no_elevated_memberships,
        NOT EXISTS (
            SELECT 1
            FROM pg_class AS relation
            JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
            JOIN pg_roles AS owner ON owner.oid = relation.relowner
            WHERE relation.relkind IN ('r', 'p')
              AND namespace.nspname NOT IN ('pg_catalog', 'information_schema')
              AND (
                pg_has_role(current_user, owner.oid, 'MEMBER'::text)
                OR pg_has_role(session_user, owner.oid, 'MEMBER'::text)
              )
        ) AS no_application_table_ownership,
        NOT (
            pg_has_database_privilege(
                current_user,
                (SELECT database.oid FROM pg_database AS database WHERE database.datname = current_database()),
                'CREATE'::text,
            )
            OR EXISTS (
                SELECT 1
                FROM pg_namespace AS namespace
                WHERE namespace.nspname NOT IN ('pg_catalog', 'information_schema')
                  AND has_schema_privilege(current_user, namespace.oid, 'CREATE'::text)
            )
        ) AS no_database_or_schema_ddl,
        NOT EXISTS (
            SELECT 1
            FROM pg_class AS relation
            JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
            WHERE relation.relkind IN ('r', 'p')
              AND namespace.nspname NOT IN ('pg_catalog', 'information_schema')
              AND (
                has_table_privilege(current_user, relation.oid, 'TRUNCATE'::text)
                OR has_table_privilege(current_user, relation.oid, 'TRIGGER'::text)
              )
        ) AS no_application_table_ddl,
        EXISTS (
            SELECT 1
            FROM pg_class AS relation
            JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
            WHERE namespace.nspname = 'public'
              AND relation.relname = 'access_policy_decisions'
              AND relation.relkind IN ('r', 'p')
        ) AS scal_ledger_present,
        NOT EXISTS (
            SELECT 1
            FROM pg_class AS relation
            JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
            WHERE namespace.nspname = 'public'
              AND relation.relname = 'access_policy_decisions'
              AND relation.relkind IN ('r', 'p')
              AND (
                has_table_privilege(current_user, relation.oid, 'UPDATE'::text)
                OR has_table_privilege(current_user, relation.oid, 'DELETE'::text)
                OR has_table_privilege(current_user, relation.oid, 'TRUNCATE'::text)
                OR has_table_privilege(current_user, relation.oid, 'TRIGGER'::text)
              )
        ) AS no_scal_ledger_mutation_privilege,
        NOT EXISTS (
            SELECT 1
            FROM pg_proc AS p
            JOIN pg_namespace AS namespace ON namespace.oid = p.pronamespace
            WHERE p.prosecdef
              AND namespace.nspname NOT IN ('pg_catalog', 'information_schema')
              AND has_function_privilege(current_user, p.oid, 'EXECUTE'::text)
        ) AS no_executable_security_definer_functions
    FROM pg_roles AS current_role_meta
    JOIN pg_roles AS session_role_meta ON session_role_meta.rolname = session_user
    WHERE current_role_meta.rolname = current_user
""")


def collect_runtime_role_certification(connection) -> dict:
    """Return a conservative restricted-role decision for the live connection."""
    if connection.dialect.name != "postgresql":
        return {
            "status": "not_applicable",
            "restricted": False,
            "checks": {},
        }
    checks = dict(connection.execute(_QUERY).mappings().one())
    required = (
        "identity_matches",
        "role_flags_restricted",
        "no_elevated_memberships",
        "no_application_table_ownership",
        "no_database_or_schema_ddl",
        "no_application_table_ddl",
        "scal_ledger_present",
        "no_scal_ledger_mutation_privilege",
        "no_executable_security_definer_functions",
    )
    restricted = all(bool(checks.get(name)) for name in required)
    return {
        "status": "restricted" if restricted else "blocked",
        "restricted": restricted,
        "checks": checks,
    }
