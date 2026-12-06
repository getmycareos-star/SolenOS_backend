#!/usr/bin/env python3
"""Build a truthful, exact-commit quality-gate evidence artifact from GitHub Actions.

The artifact records workflow/job outcomes. It is not a per-policy or clinical
accuracy certificate and never promotes individual contracts to verified.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / "reports" / "quality-engine-run-evidence.json"
SHA = re.compile(r"^[0-9a-f]{40}$")


def build_report(
    *,
    commit_sha: str,
    run_id: int,
    server_url: str,
    repository: str,
    workflow: str,
    event_name: str,
    job_results: dict[str, Any],
    registry_path: Path,
) -> dict[str, Any]:
    if not SHA.fullmatch(commit_sha):
        raise ValueError("GITHUB_SHA must be a full 40-character commit SHA")
    if run_id <= 0:
        raise ValueError("GITHUB_RUN_ID must be a positive integer")
    if not server_url.startswith("https://") or not repository or not workflow:
        raise ValueError("GitHub server URL, repository and workflow are required")

    normalized = {
        "backend_tests": job_results.get("test", {}).get("result", "missing"),
        "postgres_migration": job_results.get("postgres-migration", {}).get("result", "missing"),
        "qwen_image_build": job_results.get("qwen-image-build", {}).get("result", "not_scheduled"),
    }
    required = ["backend_tests", "postgres_migration"]
    if event_name in {"push", "workflow_dispatch"}:
        required.append("qwen_image_build")
    passed = all(normalized[name] == "success" for name in required)

    registry_hash = None
    if registry_path.is_file():
        registry_hash = hashlib.sha256(registry_path.read_bytes()).hexdigest()

    return {
        "schema_version": 1,
        "artifact_type": "solenos_quality_engine_workflow_evidence",
        "commit_sha": commit_sha,
        "repository": repository,
        "workflow": workflow,
        "workflow_event": event_name,
        "workflow_run_id": run_id,
        "workflow_run_url": f"{server_url.rstrip('/')}/{repository}/actions/runs/{run_id}",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "quality_contract_register_sha256": registry_hash,
        "job_results": normalized,
        "required_jobs": required,
        "gate_result": "passed" if passed else "not_certified",
        "scope": {
            "workflow_level_only": True,
            "individual_contracts_verified": False,
            "clinical_validity_established": False,
            "production_runtime_verified": False,
            "note": (
                "A workflow-level result does not certify each mapped policy contract. "
                "Individual contract verification requires exact test-node evidence and "
                "review of the corresponding enforcement boundary."
            ),
        },
    }


def main() -> int:
    try:
        jobs = json.loads(os.environ["QUALITY_JOB_RESULTS"])
        if not isinstance(jobs, dict):
            raise ValueError("QUALITY_JOB_RESULTS must decode to an object")
        report = build_report(
            commit_sha=os.environ["GITHUB_SHA"],
            run_id=int(os.environ["GITHUB_RUN_ID"]),
            server_url=os.environ.get("GITHUB_SERVER_URL", "https://github.com"),
            repository=os.environ["GITHUB_REPOSITORY"],
            workflow=os.environ["GITHUB_WORKFLOW"],
            event_name=os.environ["GITHUB_EVENT_NAME"],
            job_results=jobs,
            registry_path=ROOT / "backend" / "quality" / "quality_contracts.json",
        )
        OUTPUT.parent.mkdir(parents=True, exist_ok=True)
        OUTPUT.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"QUALITY_ENGINE_GATE={report['gate_result']}")
        print(f"QUALITY_ENGINE_EVIDENCE={OUTPUT.relative_to(ROOT)}")
        return 0
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        print(f"QUALITY ENGINE EVIDENCE ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
