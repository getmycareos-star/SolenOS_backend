#!/usr/bin/env python3
"""Read-only PostgreSQL tenant-table RLS and runtime-role posture report."""
from __future__ import annotations
import argparse
import json
import sys
from sqlalchemy import text
from app.core.database import engine


def collect_postgres_security_posture(bind):
    if bind.dialect.name != "postgresql":
        raise RuntimeError("PostgreSQL is required for security posture inspection")
    with bind.connect() as connection:
        identity = dict(connection.execute(text("""
            SELECT current_user AS current_role, session_user AS session_role,
                   current_role_meta.rolsuper AS current_role_is_superuser,
                   current_role_meta.rolbypassrls AS current_role_bypasses_rls,
                   session_role_meta.rolsuper AS session_role_is_superuser,
                   session_role_meta.rolbypassrls AS session_role_bypasses_rls
            FROM pg_roles AS current_role_meta
            JOIN pg_roles AS session_role_meta ON session_role_meta.rolname = session_user
            WHERE current_role_meta.rolname = current_user
        """)).mappings().one())
        tables = [dict(row) for row in connection.execute(text("""
            SELECT ns.nspname AS schema_name, cls.relname AS table_name,
                   owner.rolname AS table_owner, cls.relrowsecurity AS rls_enabled,
                   cls.relforcerowsecurity AS rls_forced
            FROM pg_class cls
            JOIN pg_namespace ns ON ns.oid = cls.relnamespace
            JOIN pg_roles owner ON owner.oid = cls.relowner
            WHERE cls.relkind IN ('r','p')
              AND ns.nspname NOT IN ('pg_catalog','information_schema')
              AND EXISTS (
                SELECT 1 FROM information_schema.columns col
                WHERE col.table_schema=ns.nspname AND col.table_name=cls.relname
                  AND col.column_name='person_id'
              )
            ORDER BY ns.nspname, cls.relname
        """)).mappings().all()]
        policies = [dict(row) for row in connection.execute(text("""
            SELECT schemaname AS schema_name, tablename AS table_name,
                   policyname AS policy_name, permissive, roles, cmd AS command,
                   qual AS using_expression, with_check AS check_expression
            FROM pg_policies
            WHERE schemaname NOT IN ('pg_catalog','information_schema')
            ORDER BY schemaname, tablename, policyname
        """)).mappings().all()]
    by_table = {}
    for policy in policies:
        by_table.setdefault((policy["schema_name"], policy["table_name"]), []).append(policy)
    for table in tables:
        table["policies"] = by_table.get((table["schema_name"], table["table_name"]), [])
        table["has_policy"] = bool(table["policies"])
        table["owner_is_current_role"] = table["table_owner"] == identity["current_role"]
        # Static guard against obviously permissive placeholder policies. This
        # is deliberately only a signal: policy expressions still require
        # human review and adversarial execution tests.
        expected_role = identity["current_role"]
        table["has_tenant_context_policy_signal"] = any(
            expected_role in policy.get("roles", [])
            and policy.get("command") in {"ALL", "SELECT", "INSERT", "UPDATE", "DELETE"}
            and "app.current_person_id" in (
                (policy.get("using_expression") or "") + " "
                + (policy.get("check_expression") or "")
            )
            and (policy.get("using_expression") or "").strip().lower() not in {"true", "(true)"}
            and (policy.get("check_expression") or "").strip().lower() not in {"true", "(true)"}
            for policy in table["policies"]
        )
    unsafe = any(identity[k] for k in (
        "current_role_is_superuser", "current_role_bypasses_rls",
        "session_role_is_superuser", "session_role_bypasses_rls"
    ))
    owned = [t for t in tables if t["owner_is_current_role"]]
    incomplete = [
        t for t in tables
        if not t["rls_enabled"] or not t["rls_forced"]
        or not t["has_policy"] or not t["has_tenant_context_policy_signal"]
    ]
    return {
        "schema_version":"solenos-postgres-security-posture-v1",
        "purpose":"Read-only evidence collection; no schema or role changes are made.",
        "database_dialect":"postgresql", "role":identity,
        "role_is_restricted":not unsafe and not owned,
        "rls_coverage_complete":bool(tables) and not incomplete,
        "tenant_table_count":len(tables),
        "tenant_tables_owned_by_current_role":owned,
        "tenant_tables_missing_forced_rls_or_policy":incomplete,
        "tenant_tables":tables, "rls_policy_count":len(policies), "rls_policies":policies
    }


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output")
    parser.add_argument("--require-restricted-role",action="store_true")
    parser.add_argument("--require-rls-coverage",action="store_true", help="Fail unless every discovered person_id table has forced RLS and a non-trivial policy for the connected role referencing transaction-local person context. This static gate is not semantic proof.")
    args=parser.parse_args()
    report=collect_postgres_security_posture(engine)
    rendered=json.dumps(report,indent=2,sort_keys=True,default=str)+"\n"
    if args.output:
        with open(args.output,"w",encoding="utf-8") as handle: handle.write(rendered)
    else: sys.stdout.write(rendered)
    if args.require_restricted_role and not report["role_is_restricted"]:
        print("POSTGRES_RUNTIME_ROLE_CERTIFICATION=FAIL",file=sys.stderr)
        return 2
    if args.require_restricted_role: print("POSTGRES_RUNTIME_ROLE_CERTIFICATION=PASS")
    if args.require_rls_coverage and not report["rls_coverage_complete"]:
        print("POSTGRES_RLS_COVERAGE_CERTIFICATION=FAIL",file=sys.stderr)
        return 3
    if args.require_rls_coverage: print("POSTGRES_RLS_COVERAGE_CERTIFICATION=PASS")
    return 0

if __name__=="__main__": raise SystemExit(main())
