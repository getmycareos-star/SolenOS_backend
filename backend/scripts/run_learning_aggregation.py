"""One-shot aggregation without retention deletion.

This runner never performs retention deletion or feedback-detail scrubbing. Aggregation can update aggregate snapshots, remove below-k aggregates and invalidate dependent proposals when evidence changes.
It requires explicit aggregation enablement and PostgreSQL at the exact current
Alembic heads. It is safe to schedule independently while retention approval is
pending. Overlapping replicas are serialized by the PostgreSQL advisory lock.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.learning_maintenance import (  # noqa: E402
    aggregation_runtime_ready,
    run_maintenance_job,
)


def main() -> int:
    if not aggregation_runtime_ready():
        print(json.dumps({
            "job": "aggregation",
            "status": "blocked_not_ready",
            "reason": "aggregation_disabled_or_database_not_at_repository_migration_heads",
            "counts": {},
        }, sort_keys=True))
        return 2
    result = run_maintenance_job("aggregation", trigger="aggregation_one_shot", enforce_activation=True)
    print(json.dumps(result, sort_keys=True, default=str))
    return 0 if result["status"] in {"succeeded", "skipped_locked"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
