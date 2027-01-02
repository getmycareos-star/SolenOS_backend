#!/usr/bin/env python3
"""Read-only PostgreSQL tenant-table, role and privilege posture report."""
from __future__ import annotations

import argparse
import json
import re
import sys

from sqlalchemy import text
from app.core.database import engine


def collect_postgres_security_posture(bind):
    if bind.dialect.name != "postgresql":
        raise RuntimeError("PostgreSQL is required for security posture inspection")

    with bind.connect() as connection:
        identity = dict(connection.execute(text("""
            SELECT current_user AS current_role,
                   session_user AS session_role,
                   current_role_meta.rolsuper AS current_role_is_superuser,
                   current_role_meta.rolbypassrls AS current_role_bypasses_rls,
                   current_role_meta.rolcreaterole AS current_role_can_create_roles,
                   current_role_meta.rolcreatedb AS current_role_can_create_databases,
                   current_role_meta.rolreplication AS current_role_can_replicate,
                   current_role_meta.rolinherit AS current_role_inherits_memberships,
                   current_role_meta.rolcanlogin AS current_role_can_login,
                   session_role_meta.rolsuper AS session_role_is_superuser,
                   session_role_meta.rolbypassrls AS session_role_bypasses_rls,
                   session_role_meta.rolcreaterole AS session_role_can_create_roles,
                   session_role_meta.rolcreatedb AS session_role_can_create_databases,
                   session_role_meta.rolreplication AS session_role_can_replicate
            FROM pg_roles AS current_role_meta
            JOIN pg_roles AS session_role_meta ON session_role_meta.rolname = session_user
            WHERE current_role_meta.rolname = current_user
        """)).mappings().one())

        memberships = [dict(row) for row in connection.execute(text("""
            SELECT granted.rolname AS role_name,
                   granted.rolsuper AS is_superuser,
                   granted.rolbypassrls AS bypasses_rls,
                   granted.rolcreaterole AS can_create_roles,
                   granted.rolcreatedb AS can_create_databases,
                   granted.rolreplication AS can_replicate
            FROM pg_roles AS granted
            WHERE granted.rolname NOT IN (current_user, session_user)
              AND (
                pg_has_role(current_user, granted.oid, 'MEMBER')
                OR pg_has_role(session_user, granted.oid, 'MEMBER')
              )
            ORDER BY granted.rolname
        """)).mappings().all()]

        database_privileges = dict(connection.execute(text("""
            SELECT database.datname AS database_name,
                   pg_get_userbyid(database.datdba) AS database_owner,
                   pg_has_database_privilege(current_user, database.oid, 'CONNECT'::text) AS can_connect,
                   pg_has_database_privilege(current_user, database.oid, 'CREATE'::text) AS can_create_schema,
                   pg_has_database_privilege(current_user, database.oid, 'TEMP'::text) AS can_create_temp
            FROM pg_database AS database
            WHERE database.datname = current_database()
        """)).mappings().one())

        schemas = [dict(row) for row in connection.execute(text("""
            SELECT namespace.nspname AS schema_name,
                   pg_get_userbyid(namespace.nspowner) AS schema_owner,
                   has_schema_privilege(current_user, namespace.oid, 'USAGE') AS can_use,
                   has_schema_privilege(current_user, namespace.oid, 'CREATE') AS can_create
            FROM pg_namespace AS namespace
            WHERE namespace.nspname NOT IN ('pg_catalog', 'information_schema')
            ORDER BY namespace.nspname
        """)).mappings().all()]

        tables = [dict(row) for row in connection.execute(text("""
            SELECT ns.nspname AS schema_name,
                   cls.relname AS table_name,
                   owner.rolname AS table_owner,
                   cls.relrowsecurity AS rls_enabled,
                   cls.relforcerowsecurity AS rls_forced,
                   EXISTS (
                       SELECT 1 FROM information_schema.columns col
                       WHERE col.table_schema = ns.nspname
                         AND col.table_name = cls.relname
                         AND col.column_name = 'person_id'
                   ) AS has_person_id,
                   EXISTS (
                       SELECT 1 FROM information_schema.columns col
                       WHERE col.table_schema = ns.nspname
                         AND col.table_name = cls.relname
                         AND col.column_name = 'caregiver_id'
                   ) AS has_caregiver_id,
                   COALESCE((
                       SELECT array_agg(DISTINCT source_column.attname ORDER BY source_column.attname)
                       FROM pg_constraint fk
                       JOIN pg_class referenced_table ON referenced_table.oid = fk.confrelid
                       JOIN pg_namespace referenced_schema ON referenced_schema.oid = referenced_table.relnamespace
                       JOIN LATERAL unnest(fk.conkey) WITH ORDINALITY source_key(attnum, ordinal) ON true
                       JOIN pg_attribute source_column
                         ON source_column.attrelid = fk.conrelid
                        AND source_column.attnum = source_key.attnum
                       WHERE fk.contype = 'f'
                         AND fk.conrelid = cls.oid
                         AND referenced_schema.nspname = 'public'
                         AND referenced_table.relname = 'persons'
                   ), ARRAY[]::name[]) AS person_foreign_key_columns,
                   has_table_privilege(current_user, cls.oid, 'SELECT') AS can_select,
                   has_table_privilege(current_user, cls.oid, 'INSERT') AS can_insert,
                   has_table_privilege(current_user, cls.oid, 'UPDATE') AS can_update,
                   has_table_privilege(current_user, cls.oid, 'DELETE') AS can_delete,
                   has_table_privilege(current_user, cls.oid, 'TRUNCATE') AS can_truncate,
                   has_table_privilege(current_user, cls.oid, 'TRIGGER') AS can_create_triggers,
                   has_table_privilege(current_user, cls.oid, 'REFERENCES') AS can_reference
            FROM pg_class cls
            JOIN pg_namespace ns ON ns.oid = cls.relnamespace
            JOIN pg_roles owner ON owner.oid = cls.relowner
            WHERE cls.relkind IN ('r', 'p')
              AND ns.nspname NOT IN ('pg_catalog', 'information_schema')
            ORDER BY ns.nspname, cls.relname
        """)).mappings().all()]

        scal_ledger_privileges = connection.execute(text("""
            SELECT has_table_privilege(current_user, relation.oid, 'SELECT') AS can_select,
                   has_table_privilege(current_user, relation.oid, 'INSERT') AS can_insert,
                   has_table_privilege(current_user, relation.oid, 'UPDATE') AS can_update,
                   has_table_privilege(current_user, relation.oid, 'DELETE') AS can_delete,
                   has_table_privilege(current_user, relation.oid, 'TRUNCATE') AS can_truncate,
                   has_table_privilege(current_user, relation.oid, 'TRIGGER') AS can_create_triggers,
                   pg_get_userbyid(relation.relowner) AS table_owner
            FROM pg_class relation
            JOIN pg_namespace namespace ON namespace.oid = relation.relnamespace
            WHERE namespace.nspname = 'public'
              AND relation.relname = 'access_policy_decisions'
              AND relation.relkind IN ('r', 'p')
        """)).mappings().first()
        scal_ledger_privileges = dict(scal_ledger_privileges) if scal_ledger_privileges else None

        security_definer_functions = [dict(row) for row in connection.execute(text("""
            SELECT namespace.nspname AS schema_name,
                   p.proname AS function_name,
                   pg_get_userbyid(p.proowner) AS function_owner,
                   p.proconfig AS function_settings,
                   has_function_privilege(current_user, p.oid, 'EXECUTE') AS executable_by_current_role
            FROM pg_proc AS p
            JOIN pg_namespace AS namespace ON namespace.oid = p.pronamespace
            WHERE p.prosecdef
              AND namespace.nspname NOT IN ('pg_catalog', 'information_schema')
            ORDER BY namespace.nspname, p.proname
        """)).mappings().all()]

        policies = [dict(row) for row in connection.execute(text("""
            SELECT schemaname AS schema_name,
                   tablename AS table_name,
                   policyname AS policy_name,
                   permissive,
                   roles,
                   cmd AS command,
                   qual AS using_expression,
                   with_check AS check_expression
            FROM pg_policies
            WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
            ORDER BY schemaname, tablename, policyname
        """)).mappings().all()]

    # Use a conservative superset: person_id columns, caregiver_id columns,
    # and indirect foreign keys to persons. This catches tables that would be
    # omitted by a person_id-only scan. Candidate classification still needs review.
    tenant_tables = [
        table for table in tables
        if table.get("has_person_id")
        or table.get("has_caregiver_id")
        or table.get("person_foreign_key_columns")
    ]
    by_table = {}
    for policy in policies:
        by_table.setdefault((policy["schema_name"], policy["table_name"]), []).append(policy)

    membership_names = {role["role_name"] for role in memberships}
    elevated_memberships = [
        role for role in memberships
        if role["is_superuser"]
        or role["bypasses_rls"]
        or role["can_create_roles"]
        or role["can_create_databases"]
        or role["can_replicate"]
        or role["role_name"] in {
            "pg_read_all_data", "pg_write_all_data", "pg_read_server_files",
            "pg_write_server_files", "pg_execute_server_program", "pg_signal_backend",
            "pg_monitor", "pg_read_all_settings", "pg_read_all_stats",
            "pg_stat_scan_tables", "pg_database_owner",
        }
    ]

    for table in tables:
        table["policies"] = by_table.get((table["schema_name"], table["table_name"]), [])
        table["has_policy"] = bool(table["policies"])
        table["owner_is_current_role"] = table["table_owner"] == identity["current_role"]
        table["owner_is_session_role"] = table["table_owner"] == identity["session_role"]
        table["owner_role_is_member"] = table["table_owner"] in membership_names
        expected_role = identity["current_role"]
        required_context_settings = []
        required_tenant_columns = []
        if table.get("has_person_id"):
            required_context_settings.append("app.current_person_id")
            required_tenant_columns.append(["person_id"])
        elif table.get("person_foreign_key_columns"):
            required_context_settings.append("app.current_person_id")
            required_tenant_columns.append([
                str(column) for column in table.get("person_foreign_key_columns", [])
            ])
        if table.get("has_caregiver_id"):
            required_context_settings.append("app.current_caregiver_id")
            required_tenant_columns.append(["caregiver_id"])
        table["required_tenant_context_settings"] = required_context_settings
        table["required_tenant_column_groups"] = required_tenant_columns

        def policy_applies_to_runtime_role(policy):
            roles = {str(role).lower() for role in (policy.get("roles") or [])}
            return expected_role.lower() in roles or "public" in roles

        applicable_policies = [
            policy for policy in table["policies"]
            if policy_applies_to_runtime_role(policy)
        ]
        permissive_policies = [
            policy for policy in applicable_policies
            if str(policy.get("permissive", "PERMISSIVE")).upper() == "PERMISSIVE"
        ]

        def expression_is_scoped(expression):
            normalized = (expression or "").strip().lower()
            source = normalized
            if not required_context_settings or normalized in {"", "true", "(true)"}:
                return False

            # A tenant equality somewhere inside an OR expression is not
            # sufficient evidence: e.g. "person_id = current_setting(...) OR
            # true" grants every row. The only supported OR shape is the
            # upload-capability exception: tenant-scoped branch OR an exact
            # token-hash equality against the transaction-local capability
            # hash. Unknown OR expressions are deliberately unverified.
            or_parts = re.split(r"\bor\b", source)
            if len(or_parts) > 1:
                if len(or_parts) != 2:
                    return False
                capability_branch = or_parts[1].strip()
                while capability_branch.startswith("(") and capability_branch.endswith(")"):
                    capability_branch = capability_branch[1:-1].strip()
                if not re.fullmatch(
                    r"token_hash\s*=\s*current_setting\(\s*"
                    r"'app\.upload_capability_hash'\s*,\s*true\s*\)",
                    capability_branch,
                ):
                    return False
                source = or_parts[0]

            def direct_tenant_equality(column: str, setting: str) -> bool:
                column_name = re.escape(column.lower())
                setting_name = re.escape(setting)
                # The tenant key must be the operand directly compared with
                # this exact transaction-local setting. Do not accept a
                # constant tenant comparison followed by an unrelated
                # current_setting() predicate elsewhere in the expression.
                left_column = re.search(
                    rf"\b{column_name}\b\s*(?:::\s*[a-z0-9_]+)?\s*=\s*"
                    rf"(?:NULLIF\s*\(\s*)?current_setting\(\s*'{setting_name}'",
                    source,
                )
                right_column = re.search(
                    rf"(?:NULLIF\s*\(\s*)?current_setting\(\s*'{setting_name}'"
                    rf"[^)]*\)(?:\s*,\s*'[^']*'\s*\))?\s*=\s*"
                    rf"(?:[a-z0-9_]+\.)?{column_name}\b",
                    source,
                )
                return bool(left_column or right_column)

            return all(
                any(
                    direct_tenant_equality(column, setting)
                    for column in column_group
                )
                for setting, column_group in zip(
                    required_context_settings, required_tenant_columns
                )
            )

        def permissive_policy_is_scoped(policy):
            command = str(policy.get("command") or "").upper()
            if command not in {"ALL", "SELECT", "INSERT", "UPDATE", "DELETE"}:
                return False
            if command in {"ALL", "SELECT", "UPDATE", "DELETE"}:
                if not expression_is_scoped(policy.get("using_expression")):
                    return False
            if command in {"ALL", "INSERT", "UPDATE"}:
                if not expression_is_scoped(policy.get("check_expression")):
                    return False
            return True

        # PostgreSQL OR-combines permissive policies. One broad permissive
        # policy can defeat a second correctly scoped permissive policy.
        # Require every permissive policy applying to this role to carry the
        # appropriate USING/WITH CHECK scope signal for its command.
        table["applicable_policy_count"] = len(applicable_policies)
        table["permissive_policy_count"] = len(permissive_policies)
        table["has_unscoped_permissive_policy"] = any(
            not permissive_policy_is_scoped(policy)
            for policy in permissive_policies
        )
        table["has_tenant_context_policy_signal"] = (
            bool(permissive_policies)
            and not table["has_unscoped_permissive_policy"]
        )

    unsafe_role_flags = any(identity[key] for key in (
        "current_role_is_superuser",
        "current_role_bypasses_rls",
        "current_role_can_create_roles",
        "current_role_can_create_databases",
        "current_role_can_replicate",
        "session_role_is_superuser",
        "session_role_bypasses_rls",
        "session_role_can_create_roles",
        "session_role_can_create_databases",
        "session_role_can_replicate",
    ))
    owners = [
        table for table in tables
        if table["owner_is_current_role"]
        or table["owner_is_session_role"]
        or table["owner_role_is_member"]
    ]
    schema_ddl = database_privileges["can_create_schema"] or any(
        schema["can_create"] for schema in schemas
    )
    table_ddl = any(table["can_truncate"] or table["can_create_triggers"] for table in tables)
    executable_security_definer_functions = [
        function for function in security_definer_functions
        if function["executable_by_current_role"]
    ]
    scal_ledger_present = scal_ledger_privileges is not None
    scal_mutation = bool(scal_ledger_privileges and any(
        scal_ledger_privileges[key]
        for key in ("can_update", "can_delete", "can_truncate", "can_create_triggers")
    ))
    role_is_restricted = (
        scal_ledger_present
        and not unsafe_role_flags
        and identity["current_role"] == identity["session_role"]
        and not elevated_memberships
        and not owners
        and not schema_ddl
        and not table_ddl
        and not scal_mutation
        and not executable_security_definer_functions
    )

    incomplete = [
        table for table in tenant_tables
        if not table["rls_enabled"]
        or not table["rls_forced"]
        or not table["has_policy"]
        or not table["has_tenant_context_policy_signal"]
    ]

    return {
        "schema_version": "solenos-postgres-security-posture-v2",
        "purpose": "Read-only evidence collection; no schema, data or role changes are made.",
        "database_dialect": "postgresql",
        "role": identity,
        "role_memberships": memberships,
        "elevated_role_memberships": elevated_memberships,
        "database_privileges": database_privileges,
        "schemas": schemas,
        "role_is_restricted": role_is_restricted,
        "role_restriction_failures": {
            "privileged_role_flags": unsafe_role_flags,
            "session_role_differs_from_current_role": identity["current_role"] != identity["session_role"],
            "elevated_role_memberships": elevated_memberships,
            "tenant_tables_owned_or_settable_by_runtime": owners,
            "database_or_schema_create_privilege": schema_ddl,
            "tenant_table_truncate_or_trigger_privilege": table_ddl,
            "scal_ledger_missing": not scal_ledger_present,
            "scal_ledger_mutation_privilege": scal_mutation,
            "executable_security_definer_functions": executable_security_definer_functions,
        },
        "scal_ledger_privileges": scal_ledger_privileges,
        "security_definer_functions": security_definer_functions,
        "rls_coverage_complete": bool(tenant_tables) and not incomplete,
        "database_table_count": len(tables),
        "database_tables": tables,
        "tenant_table_count": len(tenant_tables),
        "tenant_inventory_basis": ["person_id_column", "caregiver_id_column", "foreign_key_to_public.persons"],
        "tenant_inventory_is_conservative_candidate_set": True,
        "rls_coverage_assessment": "static policy-shape signal only; PostgreSQL expression semantics and real-role bypass behavior require integration verification",
        "tenant_tables_owned_by_current_role": [
            table for table in tenant_tables if table["owner_is_current_role"]
        ],
        "tenant_tables_missing_forced_rls_or_policy": incomplete,
        "tenant_tables": tenant_tables,
        "rls_policy_count": len(policies),
        "rls_policies": policies,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output")
    parser.add_argument("--require-restricted-role", action="store_true")
    parser.add_argument(
        "--require-rls-coverage",
        action="store_true",
        help=("Fail unless every conservative tenant candidate (person_id, caregiver_id, "
              "or FK to public.persons) has forced RLS and every applicable permissive "
              "policy carries the required transaction-local tenant context. This is "
              "a static policy-shape gate, not proof of SQL expression semantics."),
    )
    args = parser.parse_args()
    report = collect_postgres_security_posture(engine)
    rendered = json.dumps(report, indent=2, sort_keys=True, default=str) + "\n"
    if args.output:
        with open(args.output, "w", encoding="utf-8") as handle:
            handle.write(rendered)
    else:
        sys.stdout.write(rendered)
    if args.require_restricted_role and not report["role_is_restricted"]:
        print("POSTGRES_RUNTIME_ROLE_CERTIFICATION=FAIL", file=sys.stderr)
        return 2
    if args.require_restricted_role:
        print("POSTGRES_RUNTIME_ROLE_CERTIFICATION=PASS")
    if args.require_rls_coverage and not report["rls_coverage_complete"]:
        print("POSTGRES_RLS_COVERAGE_CERTIFICATION=FAIL", file=sys.stderr)
        return 3
    if args.require_rls_coverage:
        print("POSTGRES_RLS_COVERAGE_CERTIFICATION=PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
