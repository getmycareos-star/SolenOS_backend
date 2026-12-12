from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "quality_decision_engine", ROOT / "backend/scripts/quality_decision_engine.py"
)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

SHA = "a" * 40
NODE = "backend/tests/test_quality_decision_engine.py::test_placeholder"


def _inputs(*, test_status="passed", gaps=None, state="verified"):
    registry = {"contracts": [{
        "id": "QG-TEST-DECISION-001",
        "test_nodeids": [NODE],
        "known_gaps": [] if gaps is None else gaps,
        "uncovered_failure_modes": [],
        "verification_state": state,
    }]}
    report = {
        "commit_sha": SHA,
        "workflow_run_id": 99,
        "quality_contract_register_sha256": "b" * 64,
        "expected_nodeids": [NODE],
        "test_results": {NODE: test_status},
        "overall_result": "passed" if test_status == "passed" else "failed",
        "contract_results": [{
            "contract_id": "QG-TEST-DECISION-001",
            "mapped_test_result": "passed" if test_status == "passed" else "failed",
            "test_results": {NODE: test_status},
        }],
    }
    return registry, report


def test_complete_exact_evidence_and_zero_gaps_can_pass():
    registry, report = _inputs()
    result = MODULE.decide_quality_state(registry=registry, test_report=report, commit_sha=SHA, expected_registry_sha256="b" * 64, expected_run_id=99)
    assert result["decision"] == "PASS"


def test_known_gaps_force_partial_even_when_all_mapped_tests_pass():
    registry, report = _inputs(gaps=["concurrent revocation path not covered"])
    result = MODULE.decide_quality_state(registry=registry, test_report=report, commit_sha=SHA, expected_registry_sha256="b" * 64, expected_run_id=99)
    assert result["decision"] == "PARTIAL"


def test_missing_test_outcome_is_blocked_not_passed():
    registry, report = _inputs()
    report["test_results"] = {}
    result = MODULE.decide_quality_state(registry=registry, test_report=report, commit_sha=SHA, expected_registry_sha256="b" * 64, expected_run_id=99)
    assert result["decision"] == "BLOCKED"


def test_failed_mapped_test_is_fail():
    registry, report = _inputs(test_status="failed")
    result = MODULE.decide_quality_state(registry=registry, test_report=report, commit_sha=SHA, expected_registry_sha256="b" * 64, expected_run_id=99)
    assert result["decision"] == "FAIL"


def test_stale_report_sha_is_blocked():
    registry, report = _inputs()
    report["commit_sha"] = "c" * 40
    result = MODULE.decide_quality_state(registry=registry, test_report=report, commit_sha=SHA, expected_registry_sha256="b" * 64, expected_run_id=99)
    assert result["decision"] == "BLOCKED"


def test_missing_required_layer_evidence_is_blocked():
    registry, report = _inputs()
    result = MODULE.decide_quality_state(
        registry=registry, test_report=report, commit_sha=SHA,
        expected_registry_sha256="b" * 64, expected_run_id=99,
        required_layers={"postgres": None},
    )
    assert result["decision"] == "BLOCKED"
    assert result["layer_decisions"]["postgres"]["reason"] == "layer_evidence_missing"


def test_failed_required_layer_fails_system_decision():
    registry, report = _inputs()
    result = MODULE.decide_quality_state(
        registry=registry, test_report=report, commit_sha=SHA,
        expected_registry_sha256="b" * 64, expected_run_id=99,
        required_layers={"postgres": {
            "commit_sha": SHA, "status": "failed", "evidence_ref": "run:123",
        }},
    )
    assert result["decision"] == "FAIL"


def test_layer_evidence_must_match_exact_commit_and_have_reference():
    registry, report = _inputs()
    result = MODULE.decide_quality_state(
        registry=registry, test_report=report, commit_sha=SHA,
        expected_registry_sha256="b" * 64, expected_run_id=99,
        required_layers={"browser": {
            "commit_sha": "d" * 40, "status": "passed", "evidence_ref": "run:456",
        }},
    )
    assert result["decision"] == "BLOCKED"
    assert result["layer_decisions"]["browser"]["reason"] == "layer_commit_sha_mismatch"


def test_registry_digest_mismatch_is_blocked():
    registry, report = _inputs()
    report["quality_contract_register_sha256"] = "c" * 64
    result = MODULE.decide_quality_state(
        registry=registry, test_report=report, commit_sha=SHA,
        expected_registry_sha256="b" * 64, expected_run_id=99,
    )
    assert result["decision"] == "BLOCKED"


def test_workflow_run_mismatch_is_blocked():
    registry, report = _inputs()
    report["workflow_run_id"] = 100
    result = MODULE.decide_quality_state(
        registry=registry, test_report=report, commit_sha=SHA,
        expected_registry_sha256="b" * 64, expected_run_id=99,
    )
    assert result["decision"] == "BLOCKED"


def test_node_inventory_mismatch_is_blocked():
    registry, report = _inputs()
    report["expected_nodeids"] = []
    result = MODULE.decide_quality_state(
        registry=registry, test_report=report, commit_sha=SHA,
        expected_registry_sha256="b" * 64, expected_run_id=99,
    )
    assert result["decision"] == "BLOCKED"


def test_failed_overall_result_cannot_be_overridden_by_passing_node_map():
    registry, report = _inputs()
    report["overall_result"] = "failed"
    result = MODULE.decide_quality_state(
        registry=registry, test_report=report, commit_sha=SHA,
        expected_registry_sha256="b" * 64, expected_run_id=99,
    )
    assert result["decision"] == "BLOCKED"


def test_empty_contract_test_inventory_is_rejected():
    registry, report = _inputs()
    registry["contracts"][0]["test_nodeids"] = []
    try:
        MODULE.decide_quality_state(
            registry=registry, test_report=report, commit_sha=SHA,
            expected_registry_sha256="b" * 64, expected_run_id=99,
        )
    except ValueError as exc:
        assert "malformed test node IDs" in str(exc)
    else:
        raise AssertionError("empty contract test inventory was accepted")


def test_contract_level_outcome_tampering_blocks_decision():
    registry, report = _inputs()
    report["contract_results"][0]["mapped_test_result"] = "failed"
    result = MODULE.decide_quality_state(
        registry=registry, test_report=report, commit_sha=SHA,
        expected_registry_sha256="b" * 64, expected_run_id=99,
    )
    assert result["decision"] == "BLOCKED"
    assert result["report_block_reason"] == "test_report_contract_outcome_mismatch"


def test_non_string_contract_result_id_is_blocked_without_type_error():
    registry, report = _inputs()
    report["contract_results"][0]["contract_id"] = {"unexpected": "object"}
    result = MODULE.decide_quality_state(
        registry=registry, test_report=report, commit_sha=SHA,
        expected_registry_sha256="b" * 64, expected_run_id=99,
    )
    assert result["decision"] == "BLOCKED"
    assert result["report_block_reason"] == "test_report_contract_ids_malformed"


def test_valid_partial_quality_layer_produces_partial_not_blocked():
    registry, report = _inputs()
    result = MODULE.decide_quality_state(
        registry=registry, test_report=report, commit_sha=SHA,
        expected_registry_sha256="b" * 64, expected_run_id=99,
        required_layers={"production_runtime": {
            "commit_sha": SHA, "status": "partial", "evidence_ref": "sha256:" + "c" * 64,
        }},
    )
    assert result["decision"] == "PARTIAL"
    assert result["layer_decisions"]["production_runtime"]["state"] == "PARTIAL"
