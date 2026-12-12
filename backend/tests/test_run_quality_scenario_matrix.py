from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "run_quality_scenario_matrix", ROOT / "backend/scripts/run_quality_scenario_matrix.py"
)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

SHA = "a" * 40
NODE = "backend/tests/test_run_quality_scenario_matrix.py::test_placeholder"


def _matrix():
    return {
        "schema_version": 1, "matrix_id": "test-matrix", "version": "1",
        "scenarios": [{
            "id": "correction-recovery", "criticality": "critical",
            "purpose": "Correction retry remains durable.",
            "test_nodeids": [NODE], "contract_ids": ["QG-TEST-001"],
        }],
    }


def _registry():
    return {"contracts": [{
        "id": "QG-TEST-001", "test_nodeids": [NODE],
        "known_gaps": [], "uncovered_failure_modes": [],
        "verification_state": "verified",
    }]}


def _report(status="passed"):
    return {
        "commit_sha": SHA, "workflow_run_id": 77,
        "quality_contract_register_sha256": "b" * 64,
        "expected_nodeids": [NODE], "test_results": {NODE: status},
        "overall_result": "passed" if status == "passed" else "failed",
        "contract_results": [{
            "contract_id": "QG-TEST-001",
            "mapped_test_result": "passed" if status == "passed" else "failed",
            "test_results": {NODE: status},
        }],
    }


def test_scenario_matrix_requires_registered_nodes_and_contracts():
    assert MODULE.validate_matrix(_matrix(), _registry()) == []


def test_scenario_matrix_rejects_node_not_mapped_to_declared_contract():
    matrix = _matrix()
    matrix["scenarios"][0]["test_nodeids"] = ["backend/tests/unknown.py::test_missing"]
    errors = MODULE.validate_matrix(matrix, _registry())
    assert any("not registered" in error for error in errors)


def test_exact_passing_scenario_can_pass_when_contract_is_verified():
    result = MODULE.evaluate_scenarios(
        matrix=_matrix(), registry=_registry(), test_report=_report(),
        commit_sha=SHA, registry_sha256="b" * 64, workflow_run_id=77,
    )
    assert result["decision"] == "PASS"
    assert result["scenario_results"][0]["state"] == "PASS"


def test_scenario_failure_is_fail_not_partial():
    result = MODULE.evaluate_scenarios(
        matrix=_matrix(), registry=_registry(), test_report=_report("failed"),
        commit_sha=SHA, registry_sha256="b" * 64, workflow_run_id=77,
    )
    assert result["decision"] == "FAIL"


def test_scenario_skipped_or_missing_node_is_blocked():
    report = _report()
    report["test_results"][NODE] = "skipped"
    report["overall_result"] = "incomplete"
    report["contract_results"][0]["mapped_test_result"] = "incomplete"
    report["contract_results"][0]["test_results"][NODE] = "skipped"
    result = MODULE.evaluate_scenarios(
        matrix=_matrix(), registry=_registry(), test_report=report,
        commit_sha=SHA, registry_sha256="b" * 64, workflow_run_id=77,
    )
    assert result["decision"] == "BLOCKED"


def test_partial_contract_prevents_scenario_matrix_from_claiming_system_pass():
    registry = _registry()
    registry["contracts"][0]["known_gaps"] = ["additional edge cases remain"]
    result = MODULE.evaluate_scenarios(
        matrix=_matrix(), registry=registry, test_report=_report(),
        commit_sha=SHA, registry_sha256="b" * 64, workflow_run_id=77,
    )
    assert result["scenario_results"][0]["state"] == "PASS"
    assert result["decision"] == "PARTIAL"


def test_scenario_matrix_rejects_unknown_contract_reference():
    matrix = _matrix()
    matrix["scenarios"][0]["contract_ids"] = ["QG-DOES-NOT-EXIST"]
    errors = MODULE.validate_matrix(matrix, _registry())
    assert any("unknown contract" in error for error in errors)


def test_stale_workflow_run_evidence_blocks_scenario_matrix():
    report = _report()
    report["workflow_run_id"] = 78
    try:
        MODULE.evaluate_scenarios(
            matrix=_matrix(), registry=_registry(), test_report=report,
            commit_sha=SHA, registry_sha256="b" * 64, workflow_run_id=77,
        )
    except ValueError as exc:
        assert "workflow run mismatch" in str(exc)
    else:
        raise AssertionError("stale workflow run evidence was accepted")
