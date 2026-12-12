"""Four-state Quality Engine decision model.

PASS requires complete, exact-revision evidence for every required layer and no
known gaps. PARTIAL means valid evidence exists but coverage remains incomplete.
BLOCKED means evidence needed to make a decision is absent, stale or malformed.
FAIL means a verified required check failed. No model-generated judgement enters.
"""
from __future__ import annotations

import re
from typing import Any

SHA = re.compile(r"^[0-9a-f]{40}$")
STATES = {"PASS", "PARTIAL", "BLOCKED", "FAIL"}


def _layer_state(value: Any, expected_sha: str) -> tuple[str, str | None]:
    if not isinstance(value, dict):
        return "BLOCKED", "layer_evidence_missing"
    if value.get("commit_sha") != expected_sha or not SHA.fullmatch(str(value.get("commit_sha", ""))):
        return "BLOCKED", "layer_commit_sha_mismatch"
    status = value.get("status")
    if status == "failed":
        return "FAIL", "required_layer_failed"
    if status != "passed":
        return "BLOCKED", "required_layer_not_passed"
    if not isinstance(value.get("evidence_ref"), str) or not value["evidence_ref"].strip():
        return "BLOCKED", "layer_evidence_reference_missing"
    return "PASS", None


def decide_quality_state(
    *, registry: dict[str, Any], test_report: dict[str, Any],
    commit_sha: str, expected_registry_sha256: str, expected_run_id: int,
    required_layers: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Derive per-contract and system states without hiding unknown coverage."""
    if not SHA.fullmatch(commit_sha):
        raise ValueError("decision requires a full exact commit SHA")
    contracts = registry.get("contracts")
    if not isinstance(contracts, list) or not contracts:
        raise ValueError("quality contract register must contain contracts")
    if not isinstance(test_report, dict):
        raise ValueError("quality test report must be an object")

    report_sha = test_report.get("commit_sha")
    registry_sha = test_report.get("quality_contract_register_sha256")
    expected_nodes = sorted({
        nodeid for contract in contracts if isinstance(contract, dict)
        for nodeid in (contract.get("test_nodeids") or [])
        if isinstance(nodeid, str)
    })
    results = test_report.get("test_results")
    if not isinstance(results, dict):
        results = {}
    if report_sha != commit_sha:
        report_integrity, report_reason = "BLOCKED", "test_report_commit_sha_mismatch"
    elif registry_sha != expected_registry_sha256 or not re.fullmatch(r"[0-9a-f]{64}", str(registry_sha)):
        report_integrity, report_reason = "BLOCKED", "test_report_registry_digest_mismatch"
    elif test_report.get("workflow_run_id") != expected_run_id:
        report_integrity, report_reason = "BLOCKED", "test_report_workflow_run_mismatch"
    elif test_report.get("expected_nodeids") != expected_nodes:
        report_integrity, report_reason = "BLOCKED", "test_report_node_inventory_mismatch"
    elif test_report.get("overall_result") != (
        "failed" if any(results.get(nodeid) == "failed" for nodeid in expected_nodes)
        else "passed" if all(results.get(nodeid) == "passed" for nodeid in expected_nodes)
        else "incomplete"
    ):
        report_integrity, report_reason = "BLOCKED", "test_report_overall_result_inconsistent"
    else:
        expected_contract_ids = [
            item.get("id") for item in contracts if isinstance(item, dict)
        ]
        contract_results = test_report.get("contract_results")
        if not isinstance(contract_results, list) or any(not isinstance(item, dict) for item in contract_results):
            report_integrity, report_reason = "BLOCKED", "test_report_contract_results_malformed"
        else:
            observed_contract_ids = [item.get("contract_id") for item in contract_results]
            by_contract = {
                item.get("contract_id"): item for item in contract_results
                if isinstance(item.get("contract_id"), str)
            }
            if (
                len(observed_contract_ids) != len(set(observed_contract_ids))
                or set(observed_contract_ids) != set(expected_contract_ids)
            ):
                report_integrity, report_reason = "BLOCKED", "test_report_contract_inventory_mismatch"
            else:
                report_integrity, report_reason = "PASS", None
                for contract in contracts:
                    contract_id = contract["id"]
                    expected_contract_nodes = set(contract.get("test_nodeids") or [])
                    item = by_contract[contract_id]
                    mapped_results = item.get("test_results")
                    expected_mapped_result = (
                        "passed" if expected_contract_nodes and all(results.get(n) == "passed" for n in expected_contract_nodes)
                        else "failed" if any(results.get(n) == "failed" for n in expected_contract_nodes)
                        else "incomplete"
                    )
                    if (
                        not isinstance(mapped_results, dict)
                        or set(mapped_results) != expected_contract_nodes
                        or any(mapped_results.get(n) != results.get(n) for n in expected_contract_nodes)
                        or item.get("mapped_test_result") != expected_mapped_result
                    ):
                        report_integrity, report_reason = "BLOCKED", "test_report_contract_outcome_mismatch"
                        break
    elif test_report.get("overall_result") != (
        "failed" if any(results.get(nodeid) == "failed" for nodeid in expected_nodes)
        else "passed" if all(results.get(nodeid) == "passed" for nodeid in expected_nodes)
        else "incomplete"
    ):
        report_integrity, report_reason = "BLOCKED", "test_report_overall_result_inconsistent"
    elif any(not isinstance(results.get(nodeid), str) or results.get(nodeid) not in {"passed", "failed", "skipped", "not_collected"} for nodeid in expected_nodes):
        report_integrity, report_reason = "BLOCKED", "test_report_contains_unknown_outcome"
    else:
        report_integrity, report_reason = "PASS", None
    layer_inputs = required_layers or {}
    layer_decisions = {
        name: _layer_state(value, commit_sha)
        for name, value in layer_inputs.items()
    }
    failed_layer = any(state == "FAIL" for state, _ in layer_decisions.values())
    blocked_layer = any(state == "BLOCKED" for state, _ in layer_decisions.values())

    per_contract: dict[str, Any] = {}
    for contract in contracts:
        if not isinstance(contract, dict) or not isinstance(contract.get("id"), str):
            raise ValueError("contract register contains malformed contract")
        contract_id = contract["id"]
        nodeids = contract.get("test_nodeids")
        if not isinstance(nodeids, list) or not nodeids:
            per_contract[contract_id] = {
                "state": "BLOCKED", "reasons": ["contract_test_inventory_missing"],
                "passed_node_count": 0, "required_node_count": 0,
                "known_gap_count": len(contract.get("known_gaps") or []),
                "uncovered_failure_mode_count": len(contract.get("uncovered_failure_modes") or []),
            }
            continue
        statuses = [results.get(nodeid) for nodeid in nodeids]
        passed = sum(status == "passed" for status in statuses)
        failed = sum(status == "failed" for status in statuses)
        reasons: list[str] = []
        if report_integrity != "PASS":
            state = "BLOCKED"
            reasons.append(report_reason or "test_report_integrity_blocked")
        elif failed:
            state = "FAIL"
            reasons.append("one_or_more_mapped_tests_failed")
        elif passed != len(nodeids):
            state = "BLOCKED"
            reasons.append("mapped_test_evidence_incomplete")
        elif failed_layer:
            state = "FAIL"
            reasons.append("required_quality_layer_failed")
        elif blocked_layer:
            state = "BLOCKED"
            reasons.append("required_quality_layer_evidence_incomplete")
        elif contract.get("known_gaps") or contract.get("uncovered_failure_modes"):
            state = "PARTIAL"
            reasons.append("known_coverage_gaps_remain")
        elif contract.get("verification_state") != "verified":
            state = "PARTIAL"
            reasons.append("contract_not_independently_verified")
        else:
            state = "PASS"
        per_contract[contract_id] = {
            "state": state,
            "reasons": reasons,
            "passed_node_count": passed,
            "required_node_count": len(nodeids),
            "known_gap_count": len(contract.get("known_gaps") or []),
            "uncovered_failure_mode_count": len(contract.get("uncovered_failure_modes") or []),
        }

    states = [item["state"] for item in per_contract.values()]
    if "FAIL" in states:
        overall = "FAIL"
    elif "BLOCKED" in states:
        overall = "BLOCKED"
    elif "PARTIAL" in states:
        overall = "PARTIAL"
    else:
        overall = "PASS"
    return {
        "schema_version": 1,
        "artifact_type": "solenos_quality_decision",
        "commit_sha": commit_sha,
        "decision": overall,
        "contract_decisions": per_contract,
        "layer_decisions": {
            name: {"state": state, "reason": reason}
            for name, (state, reason) in layer_decisions.items()
        },
        "counts": {state.lower(): states.count(state) for state in sorted(STATES)},
        "decision_policy": {
            "precedence": ["FAIL", "BLOCKED", "PARTIAL", "PASS"],
            "pass_requires_zero_known_gaps": True,
            "missing_evidence_is_not_pass": True,
            "aggregate_clinical_accuracy_score": False,
        },
    }
