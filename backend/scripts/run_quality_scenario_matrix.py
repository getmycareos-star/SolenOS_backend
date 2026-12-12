#!/usr/bin/env python3
"""Evaluate integrated SolenOS quality scenarios from exact pytest evidence."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

SHA = re.compile(r"^[0-9a-f]{40}$")
DIGEST = re.compile(r"^[0-9a-f]{64}$")


def validate_matrix(matrix: dict[str, Any], registry: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not isinstance(matrix, dict) or matrix.get("schema_version") != 1:
        return ["scenario matrix must be an object with schema_version=1"]
    if not isinstance(registry, dict):
        return ["quality contract register must be an object"]
    scenarios = matrix.get("scenarios")
    if not isinstance(scenarios, list) or not scenarios:
        return ["scenario matrix must contain a non-empty scenarios array"]
    contracts = {
        item.get("id"): item for item in registry.get("contracts", [])
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    seen: set[str] = set()
    for index, scenario in enumerate(scenarios):
        prefix = f"scenarios[{index}]"
        if not isinstance(scenario, dict):
            errors.append(f"{prefix} must be an object")
            continue
        scenario_id = scenario.get("id")
        if not isinstance(scenario_id, str) or not scenario_id.strip() or scenario_id in seen:
            errors.append(f"{prefix}.id must be unique non-empty text")
        else:
            seen.add(scenario_id)
        if scenario.get("criticality") not in {"critical", "high", "medium"}:
            errors.append(f"{prefix}.criticality is invalid")
        if not isinstance(scenario.get("purpose"), str) or not scenario["purpose"].strip():
            errors.append(f"{prefix}.purpose is required")
        nodes = scenario.get("test_nodeids")
        if not isinstance(nodes, list) or not nodes or any(not isinstance(node, str) or "::" not in node for node in nodes):
            errors.append(f"{prefix}.test_nodeids must contain exact pytest node IDs")
            nodes = []
        elif len(nodes) != len(set(nodes)):
            errors.append(f"{prefix}.test_nodeids contains duplicates")
        contract_ids = scenario.get("contract_ids")
        if not isinstance(contract_ids, list) or not contract_ids or any(not isinstance(value, str) for value in contract_ids):
            errors.append(f"{prefix}.contract_ids must be non-empty strings")
            contract_ids = []
        elif len(contract_ids) != len(set(contract_ids)):
            errors.append(f"{prefix}.contract_ids contains duplicates")
        for contract_id in contract_ids:
            contract = contracts.get(contract_id)
            if contract is None:
                errors.append(f"{prefix} references unknown contract {contract_id!r}")
                continue
            contract_nodes = contract.get("test_nodeids")
            if not isinstance(contract_nodes, list) or any(not isinstance(node, str) for node in contract_nodes):
                errors.append(f"{prefix} references contract {contract_id} with malformed test node IDs")
                continue
            registered = set(contract_nodes)
            if not set(nodes).intersection(registered):
                errors.append(f"{prefix} has no mapped test nodes in contract {contract_id}")
        registered_nodes = {
            node for contract_id in contract_ids
            for node in (contracts.get(contract_id, {}).get("test_nodeids") or [])
        }
        for node in nodes:
            if node not in registered_nodes:
                errors.append(f"{prefix} scenario node is not registered by its declared contracts: {node}")
    return errors


def evaluate_scenarios(
    *,
    matrix: dict[str, Any],
    registry: dict[str, Any],
    test_report: dict[str, Any],
    commit_sha: str,
    registry_sha256: str,
    workflow_run_id: int,
) -> dict[str, Any]:
    errors = validate_matrix(matrix, registry)
    if errors:
        raise ValueError("invalid scenario matrix: " + "; ".join(errors))
    if not SHA.fullmatch(commit_sha) or not DIGEST.fullmatch(registry_sha256) or workflow_run_id <= 0:
        raise ValueError("exact commit, registry digest and workflow run ID are required")

    validator_path = Path(__file__).resolve().parent / "quality_decision_engine.py"
    spec = importlib.util.spec_from_file_location("solenos_quality_decision_engine", validator_path)
    if spec is None or spec.loader is None:
        raise ValueError("quality decision engine could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    decision = module.decide_quality_state(
        registry=registry,
        test_report=test_report,
        commit_sha=commit_sha,
        expected_registry_sha256=registry_sha256,
        expected_run_id=workflow_run_id,
    )
    report_integrity = decision["report_integrity"]
    outcomes = test_report.get("test_results", {})
    if not isinstance(outcomes, dict):
        outcomes = {}
    results = []
    for scenario in matrix["scenarios"]:
        statuses = {node: outcomes.get(node) for node in scenario["test_nodeids"]}
        failed = [node for node, status in statuses.items() if status == "failed"]
        missing = [node for node, status in statuses.items() if status != "passed" and status != "failed"]
        if report_integrity != "PASS":
            state = "BLOCKED"
            reasons = [decision.get("report_block_reason") or "test_report_integrity_blocked"]
        elif failed:
            state = "FAIL"
            reasons = ["scenario_test_failed"]
        elif missing:
            state = "BLOCKED"
            reasons = ["scenario_test_missing_skipped_or_uncollected"]
        else:
            state = "PASS"
            reasons = []
        results.append({
            "scenario_id": scenario["id"],
            "criticality": scenario["criticality"],
            "state": state,
            "test_node_count": len(statuses),
            "passed_node_count": sum(value == "passed" for value in statuses.values()),
            "failed_node_ids": failed,
            "incomplete_node_ids": missing,
            "contract_ids": scenario["contract_ids"],
            "reasons": reasons,
        })

    states = [item["state"] for item in results]
    overall = (
        "FAIL" if "FAIL" in states
        else "BLOCKED" if "BLOCKED" in states
        else "PARTIAL" if decision["decision"] != "PASS"
        else "PASS"
    )
    return {
        "schema_version": 1,
        "artifact_type": "solenos_quality_scenario_matrix_evidence",
        "matrix_id": matrix.get("matrix_id"),
        "matrix_version": matrix.get("version"),
        "commit_sha": commit_sha,
        "workflow_run_id": workflow_run_id,
        "registry_sha256": registry_sha256,
        "decision": overall,
        "scenario_count": len(results),
        "scenario_results": results,
        "contract_decision": decision["decision"],
        "scope": {
            "exact_registered_test_outcomes": True,
            "scenario_pass_is_not_full_contract_certification": True,
            "clinical_validity_established": False,
            "production_runtime_verified": False,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", type=Path, default=Path("backend/quality/quality_scenario_matrix.json"))
    parser.add_argument("--registry", type=Path, default=Path("backend/quality/quality_contracts.json"))
    parser.add_argument("--test-report", type=Path, default=Path("reports/quality-test-results.json"))
    parser.add_argument("--commit", required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        matrix = json.loads(args.matrix.read_text(encoding="utf-8"))
        registry = json.loads(args.registry.read_text(encoding="utf-8"))
        report = json.loads(args.test_report.read_text(encoding="utf-8"))
        evidence = evaluate_scenarios(
            matrix=matrix,
            registry=registry,
            test_report=report,
            commit_sha=args.commit,
            registry_sha256=hashlib.sha256(args.registry.read_bytes()).hexdigest(),
            workflow_run_id=args.run_id,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
        print(f"QUALITY_SCENARIOS={evidence['decision']} count={evidence['scenario_count']}")
        return 0 if evidence["decision"] in {"PASS", "PARTIAL"} else 1
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"QUALITY SCENARIO EVIDENCE BLOCKED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
