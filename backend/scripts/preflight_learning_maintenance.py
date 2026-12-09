"""Read-only release preflight for learning maintenance.

This script never applies migrations, changes environment variables or deletes rows.
Run against the exact target database before enabling the worker.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from alembic.config import Config  # noqa: E402
from alembic.script import ScriptDirectory  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.core.database import engine  # noqa: E402
from app.services.learning_maintenance import (  # noqa: E402
    RetentionPolicy,
    maintenance_enabled,
    aggregation_enabled,
    maintenance_database_name_confirmation,
    retention_policy_approval,
)


def main() -> int:
    report = {"checks": {}, "database": {}, "ready": False}
    if engine.dialect.name != "postgresql":
        report["checks"]["postgresql"] = "failed"
        report["error"] = "Learning maintenance release requires PostgreSQL."
        print(json.dumps(report, indent=2, sort_keys=True))
        return 1
    report["checks"]["postgresql"] = "passed"

    with engine.connect() as connection:
        identity = connection.execute(text(
            "SELECT current_database() AS database_name, current_user AS database_role"
        )).mappings().one()
        report["database"] = dict(identity)
        database_confirmed, _, expected_database_name = maintenance_database_name_confirmation()
        report["database"]["expected_database_name"] = expected_database_name
        report["checks"]["database_identity"] = "passed" if database_confirmed else "failed"
        try:
            applied = sorted(row[0] for row in connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).all())
        except Exception as exc:
            report["checks"]["migration_head"] = "failed"
            report["migration_error"] = type(exc).__name__
            applied = []

    alembic_ini = Path(__file__).resolve().parents[1] / "alembic.ini"
    expected = sorted(ScriptDirectory.from_config(Config(str(alembic_ini))).get_heads())
    report["migration"] = {"applied_heads": applied, "repository_heads": expected}
    report["checks"]["migration_head"] = "passed" if applied == expected else "failed"

    try:
        RetentionPolicy.from_env().validate()
        report["checks"]["retention_policy_values"] = "passed"
    except (TypeError, ValueError) as exc:
        report["checks"]["retention_policy_values"] = "failed"
        report["retention_policy_error"] = str(exc)

    approved, reason = retention_policy_approval()
    report["checks"]["retention_policy_signoff"] = "passed" if approved else "failed"
    report["retention_policy_signoff"] = reason
    retention_enabled = maintenance_enabled()
    report["checks"]["retention_activation"] = "passed" if retention_enabled else "failed"
    report["retention_activation"] = retention_enabled

    aggregation_opt_in = aggregation_enabled()
    report["checks"]["aggregation_activation"] = "passed" if aggregation_opt_in else "failed"
    report["aggregation_activation"] = aggregation_opt_in

    schema_ready = (
        report["checks"].get("postgresql") == "passed"
        and report["checks"].get("database_identity") == "passed"
        and report["checks"].get("migration_head") == "passed"
    )
    retention_ready = (
        schema_ready
        and report["checks"].get("retention_policy_values") == "passed"
        and retention_enabled and approved
    )
    report["retention_ready"] = retention_ready
    report["aggregation_ready"] = schema_ready and aggregation_opt_in
    report["ready"] = report["retention_ready"] or report["aggregation_ready"]
    report["ready_mode"] = (
        "retention_and_aggregation" if report["retention_ready"]
        else "aggregation_only" if report["aggregation_ready"]
        else "not_ready"
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
