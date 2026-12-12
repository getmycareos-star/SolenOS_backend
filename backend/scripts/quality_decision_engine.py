"""Four-state Quality Engine decision model.

PASS requires complete, exact-revision evidence for every required layer and no
known gaps. PARTIAL means valid evidence exists but coverage remains incomplete.
BLOCKED means evidence needed to decide is absent, stale or malformed.
FAIL means a valid, exact-run required check failed. No model judgement enters.
"""
from __future__ import annotations

import re
from typing import Any

SHA = re.compile(r"^[0-9a-f]{40}$")
DIGEST = re.compile(r"^[0-9a-f]{64}$")
STATES = {"PASS", "PARTIAL", "BLOCKED", "FAIL"}


def _layer_state(value: Any, expected_sha: str) -> tuple[str, str | None]:
    if not isinstance(value, dict):
        return "BLOCKED", "layer_evidence_missing"
    candidate_sha = value.get("commit_sha")
    if not isinstance(candidate_sha, str) or not SHA.fullmatch(candidate_sha) or candidate_sha != expected_sha:
        return "BLOCKED", "layer_commit_sha_mismatch"
    if value.get("status") == "failed":
        return "FAIL", "required_layer_failed"
    if value.get("status") == "partial":
        if not isinstance(value.get("evidence_ref"), str) or not value["evidence_ref"].strip():
            return "BLOCKED", "layer_evidence_reference_missing"
        return "PARTIAL", "required_layer_partial"
    if value.get("status") != "passed":
        return "BLOCKED", "required_layer_not_passed"
    if not isinstance(value.get("evidence_ref"), str) or not value["evidence_ref"].strip():
        return "BLOCKED", "layer_evidence_reference_missing"
    return "PASS", None


def decide_quality_state(
    *,
    registry: dict[str, Any],
    test_report: dict[str, Any],
    commit_sha: str,
    expected_registry_sha256: str,
    expected_run_id: int,
    required_layers: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Derive contract and system decisions from exact, internally consistent evidence."""
    if not isinstance(commit_sha, str) or not SHA.fullmatch(commit_sha):
        raise ValueError("decision requires a full exact commit SHA")
    if not isinstance(expected_registry_sha256, str) or not DIGEST.fullmatch(expected_registry_sha256):
        raise ValueError("decision requires the exact quality register SHA-256")
    if not isinstance(expected_run_id, int) or isinstance(expected_run_id, bool) or expected_run_id <= 0:
        raise ValueError("decision requires a positive workflow run ID")
    if not isinstance(registry, dict) or not isinstance(test_report, dict):
        raise ValueError("registry and test report must be objects")

    contracts = registry.get("contracts")
    if not isinstance(contracts, list) or not contracts:
        raise ValueError("quality contract register must contain contracts")
    if any(not isinstance(item, dict) or not isinstance(item.get("id"), str) for item in contracts):
        raise ValueError("quality contract register contains malformed contracts")
    contract_ids = [item["id"] for item in contracts]
    if len(contract_ids) != len(set(contract_ids)):
        raise ValueError("quality contract register contains duplicate contract IDs")

    expected_nodes: set[str] = set()
    contract_nodeids: dict[str, list[str]] = {}
    for contract in contracts:
        nodes = contract.get("test_nodeids")
        if not isinstance(nodes, list) or not nodes or any(not isinstance(node, str) or not node.strip() for node in nodes):
            raise ValueError(f"{contract['id']} has malformed test node IDs")
        if len(nodes) != len(set(nodes)):
            raise ValueError(f"{contract['id']} has duplicate test node IDs")
        contract_nodeids[contract["id"]] = nodes
        expected_nodes.update(nodes)
    expected_nodes_sorted = sorted(expected_nodes)

    report_reason: str | None = None
    results = test_report.get("test_results")
    if not isinstance(results, dict):
        results = {}
        report_reason = "test_report_outcomes_malformed"
    if report_reason is None and test_report.get("commit_sha") != commit_sha:
        report_reason = "test_report_commit_sha_mismatch"
    if report_reason is None and test_report.get("quality_contract_register_sha256") != expected_registry_sha256:
        report_reason = "test_report_registry_digest_mismatch"
    if report_reason is None and test_report.get("workflow_run_id") != expected_run_id:
        report_reason = "test_report_workflow_run_mismatch"
    if report_reason is None and test_report.get("expected_nodeids") != expected_nodes_sorted:
        report_reason = "test_report_node_inventory_mismatch"
    if report_reason is None and set(results) != expected_nodes:
        report_reason = "test_report_outcome_inventory_mismatch"
    if report_reason is None and any(
        not isinstance(results.get(node), str)
        or results.get(node) not in {"passed", "failed", "skipped", "not_collected"}
        for node in expected_nodes
    ):
        report_reason = "test_report_contains_unknown_outcome"

    expected_overall = (
        "failed" if any(results.get(node) == "failed" for node in expected_nodes)
        else "passed" if expected_nodes and all(results.get(node) == "passed" for node in expected_nodes)
        else "incomplete"
    )
    if report_reason is None and test_report.get("overall_result") != expected_overall:
        report_reason = "test_report_overall_result_inconsistent"

    if report_reason is None:
        contract_results = test_report.get("contract_results")
        if not isinstance(contract_results, list) or any(not isinstance(item, dict) for item in contract_results):
            report_reason = "test_report_contract_results_malformed"
        else:
            observed_ids = [item.get("contract_id") for item in contract_results]
            if any(not isinstance(value, str) or not value for value in observed_ids):
                report_reason = "test_report_contract_ids_malformed"
            elif len(observed_ids) != len(set(observed_ids)) or set(observed_ids) != set(contract_ids):
                report_reason = "test_report_contract_inventory_mismatch"
            else:
                by_id = {item["contract_id"]: item for item in contract_results}
                for contract_id, nodes in contract_nodeids.items():
                    item = by_id[contract_id]
                    mapped = item.get("test_results")
                    expected_mapped = (
                        "passed" if nodes and all(results.get(node) == "passed" for node in nodes)
                        else "failed" if any(results.get(node) == "failed" for node in nodes)
                        else "incomplete"
                    )
                    if (
                        not isinstance(mapped, dict)
                        or set(mapped) != set(nodes)
                        or any(mapped.get(node) != results.get(node) for node in nodes)
                        or item.get("mapped_test_result") != expected_mapped
                    ):
                        report_reason = "test_report_contract_outcome_mismatch"
                        break

    report_integrity = "PASS" if report_reason is None else "BLOCKED"
    if required_layers is not None and not isinstance(required_layers, dict):
        raise ValueError("required_layers must be an object")
    layer_inputs = required_layers or {}
    layer_decisions = {
        name: _layer_state(value, commit_sha)
        for name, value in layer_inputs.items()
    }
    failed_layer = any(state == "FAIL" for state, _ in layer_decisions.values())
    blocked_layer = any(state == "BLOCKED" for state, _ in layer_decisions.values())
    partial_layer = any(state == "PARTIAL" for state, _ in layer_decisions.values())

    per_contract: dict[str, Any] = {}
    for contract in contracts:
        contract_id = contract["id"]
        nodes = contract_nodeids[contract_id]
        passed = sum(results.get(node) == "passed" for node in nodes)
        failed = sum(results.get(node) == "failed" for node in nodes)
        known_gaps = contract.get("known_gaps")
        uncovered = contract.get("uncovered_failure_modes")
        reasons: list[str] = []
        if report_integrity != "PASS":
            state = "BLOCKED"
            reasons.append(report_reason or "test_report_integrity_blocked")
        elif failed:
            state = "FAIL"
            reasons.append("one_or_more_mapped_tests_failed")
        elif passed != len(nodes):
            state = "BLOCKED"
            reasons.append("mapped_test_evidence_incomplete")
        elif failed_layer:
            state = "FAIL"
            reasons.append("required_quality_layer_failed")
        elif blocked_layer:
            state = "BLOCKED"
            reasons.append("required_quality_layer_evidence_incomplete")
        elif partial_layer:
            state = "PARTIAL"
            reasons.append("required_quality_layer_partial")
        elif known_gaps or uncovered:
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
            "failed_node_count": failed,
            "required_node_count": len(nodes),
            "known_gap_count": len(known_gaps or []),
            "uncovered_failure_mode_count": len(uncovered or []),
        }

    states = [item["state"] for item in per_contract.values()]
    overall = (
        "FAIL" if "FAIL" in states
        else "BLOCKED" if "BLOCKED" in states
        else "PARTIAL" if "PARTIAL" in states
        else "PASS"
    )
    return {
        "schema_version": 1,
        "artifact_type": "solenos_quality_decision",
        "commit_sha": commit_sha,
        "workflow_run_id": expected_run_id,
        "decision": overall,
        "report_integrity": report_integrity,
        "report_block_reason": report_reason,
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
