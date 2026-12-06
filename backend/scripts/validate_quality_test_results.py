#!/usr/bin/env python3
"""Fail the backend quality gate unless every registered test node ran and passed."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / "backend" / "quality" / "quality_contracts.json"
SHA = re.compile(r"^[0-9a-f]{40}$")


def validate_report(
    report: dict[str, Any],
    registry: dict[str, Any],
    *,
    registry_sha256: str,
    expected_commit_sha: str | None = None,
    expected_run_id: int | None = None,
) -> list[str]:
    errors: list[str] = []
    if report.get("schema_version") != 1 or report.get("artifact_type") != "solenos_quality_contract_test_results":
        errors.append("unsupported quality test report schema")
    if report.get("quality_contract_register_sha256") != registry_sha256:
        errors.append("quality test report was produced from a different quality contract register")

    commit_sha = report.get("commit_sha")
    if expected_commit_sha:
        if not SHA.fullmatch(expected_commit_sha) or commit_sha != expected_commit_sha:
            errors.append("quality test report commit SHA does not match the exact CI candidate")
    if expected_run_id is not None and report.get("workflow_run_id") != expected_run_id:
        errors.append("quality test report workflow run ID does not match the current CI run")

    expected_nodes = sorted({
        nodeid
        for contract in registry.get("contracts", [])
        for nodeid in contract.get("test_nodeids", [])
    })
    if report.get("expected_nodeids") != expected_nodes:
        errors.append("quality test report node ID inventory does not match the current register")

    results = report.get("test_results")
    if not isinstance(results, dict) or set(results) != set(expected_nodes):
        errors.append("quality test report does not contain exactly one result for every registered node ID")
        results = {}
    failed = sorted(nodeid for nodeid in expected_nodes if results.get(nodeid) != "passed")
    if failed:
        errors.append(
            "registered quality tests did not all pass: "
            + ", ".join(f"{nodeid}={results.get(nodeid, 'missing')}" for nodeid in failed)
        )
    if report.get("overall_result") != "passed":
        errors.append(f"quality test report overall_result is {report.get('overall_result')!r}, not 'passed'")

    contract_results = report.get("contract_results")
    if not isinstance(contract_results, list):
        errors.append("quality test report contract_results must be an array")
        contract_results = []

    expected_contract_ids = [
        item.get("id") for item in registry.get("contracts", [])
        if isinstance(item, dict)
    ]
    if len(expected_contract_ids) != len(set(expected_contract_ids)):
        errors.append("quality contract register contains duplicate contract IDs")

    observed_ids = [
        item.get("contract_id") for item in contract_results
        if isinstance(item, dict)
    ]
    if len(observed_ids) != len(contract_results):
        errors.append("quality test report contains a non-object contract result")
    if len(observed_ids) != len(set(observed_ids)):
        errors.append("quality test report contains duplicate contract result IDs")

    by_id = {
        item.get("contract_id"): item
        for item in contract_results
        if isinstance(item, dict) and isinstance(item.get("contract_id"), str)
    }
    for contract in registry.get("contracts", []):
        if not isinstance(contract, dict):
            errors.append("quality contract register contains a non-object contract")
            continue
        contract_id = contract.get("id")
        item = by_id.get(contract_id)
        if item is None:
            errors.append(f"quality test report is missing contract {contract_id}")
            continue
        expected_contract_nodes = set(contract.get("test_nodeids", []))
        actual_contract_nodes = item.get("test_results", {})
        if not isinstance(actual_contract_nodes, dict) or set(actual_contract_nodes) != expected_contract_nodes:
            errors.append(f"quality test report node IDs differ for contract {contract_id}")
        elif any(actual_contract_nodes.get(nodeid) != "passed" for nodeid in expected_contract_nodes):
            errors.append(f"mapped tests did not all pass for contract {contract_id}")
        if item.get("mapped_test_result") != "passed":
            errors.append(f"mapped_test_result is not passed for contract {contract_id}")
    if set(by_id) != set(expected_contract_ids):
        errors.append("quality test report contains missing or unexpected contract IDs")
    return errors


def main() -> int:
    report_path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "reports" / "quality-test-results.json"
    try:
        registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"QUALITY TEST EVIDENCE INVALID: {exc}", file=sys.stderr)
        return 1

    raw_run_id = os.environ.get("GITHUB_RUN_ID")
    expected_run_id = int(raw_run_id) if raw_run_id and raw_run_id.isdigit() else None
    registry_hash = hashlib.sha256(REGISTRY.read_bytes()).hexdigest()
    errors = validate_report(
        report,
        registry,
        registry_sha256=registry_hash,
        expected_commit_sha=os.environ.get("GITHUB_SHA"),
        expected_run_id=expected_run_id,
    )
    if errors:
        for error in errors:
            print(f"QUALITY TEST EVIDENCE INVALID: {error}", file=sys.stderr)
        return 1

    print(
        f"PASS: {len(report['expected_nodeids'])} exact quality test node IDs passed "
        f"across {len(report['contract_results'])} contracts. "
        "Contracts with known coverage gaps remain partially mapped."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
