#!/usr/bin/env python3
"""Build a truthful, exact-commit quality-gate evidence artifact from GitHub Actions.

The artifact records workflow/job outcomes and exact mapped test outcomes. It is
not a clinical accuracy certificate and never promotes partial contracts to verified.
"""
from __future__ import annotations

import hashlib
import importlib.util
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


def inspect_quality_test_report(
    report_path: Path,
    registry_path: Path,
    *,
    commit_sha: str,
    run_id: int,
) -> tuple[str, dict[str, Any]]:
    if not report_path.is_file() or not registry_path.is_file():
        return "missing", {"available": False, "mapped_node_count": 0, "contract_count": 0}
    try:
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        test_report = json.loads(report_path.read_text(encoding="utf-8"))
        validator_path = Path(__file__).resolve().parent / "validate_quality_test_results.py"
        spec = importlib.util.spec_from_file_location("solenos_quality_test_validator", validator_path)
        if spec is None or spec.loader is None:
            return "invalid", {"available": True, "errors": ["validator could not be loaded"]}
        validator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(validator)
        registry_hash = hashlib.sha256(registry_path.read_bytes()).hexdigest()
        errors = validator.validate_report(
            test_report,
            registry,
            registry_sha256=registry_hash,
            expected_commit_sha=commit_sha,
            expected_run_id=run_id,
        )
        result = "passed" if not errors else "failed"
        summary = {
            "available": True,
            "result": result,
            "mapped_node_count": len(test_report.get("expected_nodeids", [])),
            "contract_count": len(test_report.get("contract_results", [])),
            "report_sha256": hashlib.sha256(report_path.read_bytes()).hexdigest(),
            "errors": errors,
        }
        return result, summary
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        return "invalid", {"available": True, "errors": [str(exc)]}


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
    quality_test_report_path: Path | None = None,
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

    quality_test_result, quality_test_evidence = (
        inspect_quality_test_report(
            quality_test_report_path,
            registry_path,
            commit_sha=commit_sha,
            run_id=run_id,
        )
        if quality_test_report_path is not None
        else ("not_provided", {"available": False, "mapped_node_count": 0, "contract_count": 0})
    )
    passed = all(normalized[name] == "success" for name in required)
    passed = passed and quality_test_result == "passed"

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
        "quality_test_evidence": quality_test_evidence,
        "quality_test_result": quality_test_result,
        "gate_result": "passed" if passed else "not_certified",
        "scope": {
            "workflow_level_only": True,
            "individual_contracts_verified": False,
            "clinical_validity_established": False,
            "production_runtime_verified": False,
            "note": (
                "A workflow-level result does not certify each mapped policy contract. "
                "All declared test nodes must pass, but known coverage gaps still prevent "
                "individual contract verification."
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
            quality_test_report_path=ROOT / "reports" / "quality-test-results.json",
        )
        OUTPUT.parent.mkdir(parents=True, exist_ok=True)
        OUTPUT.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"QUALITY_ENGINE_GATE={report['gate_result']}")
        print(f"QUALITY_TEST_EVIDENCE={report['quality_test_result']}")
        print(f"QUALITY_ENGINE_EVIDENCE={OUTPUT.relative_to(ROOT)}")
        output_path = os.environ.get("GITHUB_OUTPUT")
        if output_path:
            with Path(output_path).open("a", encoding="utf-8") as output:
                output.write(f"quality_test_result={report['quality_test_result']}\n")
        return 0
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        print(f"QUALITY ENGINE EVIDENCE ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
