"""One-shot product-learning maintenance (retention then aggregation).

Safe to run from any scheduler (cron, Railway cron service, manual shell). It
takes PostgreSQL advisory locks, so overlapping invocations skip. It connects to
whatever DATABASE_URL is set; never point it at production unless that is the
intended operational action. Exit code is non-zero if any job failed.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.learning_maintenance import run_all_maintenance  # noqa: E402


def main() -> int:
    results = run_all_maintenance(trigger="one_shot", enforce_activation=True)
    print(json.dumps(results, sort_keys=True, default=str))
    return 1 if any(r["status"] != "succeeded" for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
