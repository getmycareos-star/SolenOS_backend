from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = ROOT / "backend" / "scripts" / "build_quality_run_evidence.py"
SPEC = importlib.util.spec_from_file_location("build_quality_run_evidence", MODULE_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

NODE = "backend/tests/test_sample.py::test_quality_contract"


def _jobs(test="success", postgres="success", qwen="success"):
    return {
        "test": {"result": test},
        "postgres-migration": {"result": postgres},
        "qwen-image-build": {"result": qwen},
    }


def _quality_inputs(tmp_path: Path, sha: str, run_id: int):
    registry = {
        "contracts": [{
            "id": "QG-TEST-001",
            "test_nodeids": [NODE],
            "verification_state": "partially_mapped",
            "known_gaps": ["A separate failure mode remains uncovered."],
            "uncovered_failure_modes": ["concurrency"],
        }]
    }
    registry_path = tmp_path / "quality_contracts.json"
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    registry_hash = hashlib.sha256(registry_path.read_bytes()).hexdigest()
    test_report = {
        "schema_version": 1,
        "artifact_type": "solenos_quality_contract_test_results",
        "commit_sha": sha,
        "workflow_run_id": run_id,
        "quality_contract_register_sha256": registry_hash,
        "expected_nodeids": [NODE],
        "test_results": {NODE: "passed"},
        "contract_results": [{
            "contract_id": "QG-TEST-001",
            "mapped_test_result": "passed",
            "test_results": {NODE: "passed"},
        }],
        "overall_result": "passed",
    }
    report_path = tmp_path / "quality-test-results.json"
    report_path.write_text(json.dumps(test_report), encoding="utf-8")
    return registry_path, report_path


def _build(tmp_path: Path, *, sha: str, run_id: int, event: str, jobs: dict, run_attempt: int = 1):
    registry_path, report_path = _quality_inputs(tmp_path, sha, run_id)
    return MODULE.build_report(
        commit_sha=sha,
        run_id=run_id,
        server_url="https://github.com",
        repository="owner/repo",
        workflow="Backend tests",
        event_name=event,
        job_results=jobs,
        registry_path=registry_path,
        run_attempt=run_attempt,
        quality_test_report_path=report_path,
    )


def test_push_gate_requires_backend_postgres_qwen_and_exact_test_evidence(tmp_path: Path):
    report = _build(
        tmp_path, sha="a" * 40, run_id=123, event="push",
        jobs=_jobs(qwen="failure"),
    )
    assert report["gate_result"] == "not_certified"
    assert report["required_jobs"] == ["backend_tests", "postgres_migration", "qwen_image_build"]
    assert report["quality_test_result"] == "passed"
    assert report["scope"]["individual_contracts_verified"] is False
    assert report["quality_decision"]["decision"] == "FAIL"


def test_quality_artifact_preserves_positive_workflow_attempt(tmp_path: Path):
    report = _build(
        tmp_path, sha="1" * 40, run_id=1240, event="push",
        jobs=_jobs(), run_attempt=3,
    )
    assert report["workflow_run_attempt"] == 3


def test_pull_request_gate_does_not_require_unscheduled_qwen_job(tmp_path: Path):
    report = _build(
        tmp_path, sha="b" * 40, run_id=124, event="pull_request",
        jobs=_jobs(qwen="skipped"),
    )
    assert report["gate_result"] == "passed"
    assert report["job_results"]["qwen_image_build"] == "skipped"
    assert report["quality_test_result"] == "passed"
    assert report["scope"]["clinical_validity_established"] is False
    assert report["quality_decision"]["decision"] == "PARTIAL"


def test_gate_fails_closed_when_postgres_job_is_missing(tmp_path: Path):
    report = _build(
        tmp_path, sha="c" * 40, run_id=125, event="push",
        jobs={"test": {"result": "success"}},
    )
    assert report["gate_result"] == "not_certified"
    assert report["job_results"]["postgres_migration"] == "missing"


def test_gate_fails_closed_when_exact_quality_test_report_is_missing(tmp_path: Path):
    registry_path, report_path = _quality_inputs(tmp_path, "d" * 40, 126)
    report_path.unlink()
    report = MODULE.build_report(
        commit_sha="d" * 40,
        run_id=126,
        server_url="https://github.com",
        repository="owner/repo",
        workflow="Backend tests",
        event_name="pull_request",
        job_results=_jobs(qwen="skipped"),
        registry_path=registry_path,
        quality_test_report_path=report_path,
    )
    assert report["quality_test_result"] == "missing"
    assert report["gate_result"] == "not_certified"
    assert report["quality_decision"]["decision"] == "BLOCKED"


def test_gate_rejects_non_exact_commit_sha(tmp_path: Path):
    registry_path, report_path = _quality_inputs(tmp_path, "e" * 40, 127)
    try:
        MODULE.build_report(
            commit_sha="short",
            run_id=127,
            server_url="https://github.com",
            repository="owner/repo",
            workflow="Backend tests",
            event_name="push",
            job_results=_jobs(),
            registry_path=registry_path,
            quality_test_report_path=report_path,
        )
    except ValueError as exc:
        assert "40-character" in str(exc)
    else:
        raise AssertionError("short commit SHA was accepted")


def test_not_ready_accuracy_dataset_is_explicit_and_never_reported_as_a_score(tmp_path: Path):
    sha = "f" * 40
    registry_path, report_path = _quality_inputs(tmp_path, sha, 128)
    report = MODULE.build_report(
        commit_sha=sha,
        run_id=128,
        server_url="https://github.com",
        repository="owner/repo",
        workflow="Backend tests",
        event_name="pull_request",
        job_results=_jobs(qwen="skipped"),
        registry_path=registry_path,
        quality_test_report_path=report_path,
        accuracy_policy_path=ROOT / "backend" / "quality" / "accuracy_evaluation_policy.json",
        accuracy_dataset_path=ROOT / "backend" / "quality" / "accuracy_evaluation_dataset.json",
    )
    assert report["accuracy_evaluation_status"] == "not_ready"
    assert report["accuracy_evaluation_evidence"]["case_count"] == 0
    assert "accuracy_score" not in report
    assert report["gate_result"] == "passed"


def test_scenario_evidence_builder_binds_full_matrix_to_exact_run_and_contract_gaps(tmp_path):
    registry_path = ROOT / "backend/quality/quality_contracts.json"
    matrix_path = ROOT / "backend/quality/quality_scenario_matrix.json"
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    registry_hash = hashlib.sha256(registry_path.read_bytes()).hexdigest()
    nodeids = sorted({
        node for contract in registry["contracts"]
        for node in contract["test_nodeids"]
    })
    plugin_path = ROOT / "backend/scripts/quality_pytest_plugin.py"
    plugin_spec = importlib.util.spec_from_file_location("quality_pytest_plugin_for_scenario_test", plugin_path)
    assert plugin_spec and plugin_spec.loader
    plugin = importlib.util.module_from_spec(plugin_spec)
    plugin_spec.loader.exec_module(plugin)
    report = plugin.build_report(
        registry,
        {node: "passed" for node in nodeids},
        commit_sha="a" * 40,
        workflow_run_id=901,
        registry_sha256=registry_hash,
    )
    report_path = tmp_path / "quality-test-results.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    result = MODULE.build_quality_scenario_evidence(
        matrix_path=matrix_path,
        registry_path=registry_path,
        test_report_path=report_path,
        commit_sha="a" * 40,
        run_id=901,
    )
    assert result["scenario_count"] == 7
    assert result["decision"] == "PARTIAL"
    assert all(item["state"] == "PASS" for item in result["scenario_results"])
    assert result["scope"]["scenario_pass_is_not_full_contract_certification"] is True


def _build_with_optional_layer(tmp_path: Path, *, sha: str, run_id: int, runtime_path=None, accuracy_path=None):
    registry_path, report_path = _quality_inputs(tmp_path, sha, run_id)
    return MODULE.build_report(
        commit_sha=sha,
        run_id=run_id,
        server_url="https://github.com",
        repository="owner/repo",
        workflow="Backend tests",
        event_name="pull_request",
        job_results=_jobs(qwen="skipped"),
        registry_path=registry_path,
        quality_test_report_path=report_path,
        runtime_quality_report_path=runtime_path,
        accuracy_evaluation_report_path=accuracy_path,
    )


def test_approved_runtime_failure_propagates_to_quality_decision_and_gate(tmp_path):
    sha = "1" * 40
    runtime = tmp_path / "runtime.json"
    runtime.write_text(json.dumps({
        "schema_version": 1,
        "artifact_type": "solenos_runtime_quality_window",
        "deployment_commit_sha": sha,
        "status": "FAIL",
        "policy_status": "approved",
        "approval": {"reviewer_id": "ops-reviewer-1", "approved_at": "2026-12-12T09:00:00+00:00", "change_reference": "OPS-123"},
        "log_sha256": "a" * 64,
        "policy_sha256": "b" * 64,
        "request_count": 40,
        "window": {"start": "2026-12-12T10:00:00+00:00", "end": "2026-12-12T11:00:00+00:00"},
    }), encoding="utf-8")
    report = _build_with_optional_layer(tmp_path, sha=sha, run_id=301, runtime_path=runtime)
    assert report["runtime_quality_evidence"]["status"] == "FAIL"
    assert report["quality_decision"]["decision"] == "FAIL"
    assert report["gate_result"] == "not_certified"


def test_provisional_runtime_measurement_remains_partial_without_failing_software_ci(tmp_path):
    sha = "2" * 40
    runtime = tmp_path / "runtime.json"
    runtime.write_text(json.dumps({
        "schema_version": 1,
        "artifact_type": "solenos_runtime_quality_window",
        "deployment_commit_sha": sha,
        "status": "PARTIAL",
        "policy_status": "draft",
        "log_sha256": "a" * 64,
        "policy_sha256": "b" * 64,
        "request_count": 40,
        "window": {"start": "2026-12-12T10:00:00+00:00", "end": "2026-12-12T11:00:00+00:00"},
    }), encoding="utf-8")
    report = _build_with_optional_layer(tmp_path, sha=sha, run_id=302, runtime_path=runtime)
    assert report["quality_decision"]["decision"] == "PARTIAL"
    assert report["gate_result"] == "passed"


def test_heldout_accuracy_report_is_exact_commit_bound_and_never_promoted_to_pass(tmp_path):
    sha = "3" * 40
    accuracy = tmp_path / "accuracy.json"
    accuracy.write_text(json.dumps({
        "schema_version": 1,
        "artifact_type": "solenos_heldout_accuracy_evaluation",
        "evaluator_version": "solenos-heldout-evaluator.v1",
        "split": "held_out",
        "model_version": "qwen-test",
        "prompt_version": "prompt-1",
        "runtime_version": "runtime-1",
        "evaluated_commit_sha": sha,
        "dataset_sha256": "a" * 64,
        "policy_sha256": "b" * 64,
        "model_outputs_sha256": "c" * 64,
        "domain_results": {
            "change_detection": {
                "status": "measured",
                "metrics": {"change_precision": {"status": "measured", "sample_size": 20}},
            }
        },
        "scope": {
            "aggregate_accuracy_score": False,
            "model_self_grading": False,
            "clinical_validity_established": False,
            "production_care_data_used": False,
            "human_ground_truth_required": True,
        },
    }), encoding="utf-8")
    report = _build_with_optional_layer(tmp_path, sha=sha, run_id=303, accuracy_path=accuracy)
    assert report["accuracy_model_evaluation_evidence"]["status"] == "PARTIAL"
    assert report["quality_decision"]["decision"] == "PARTIAL"
    assert report["gate_result"] == "passed"


def test_heldout_accuracy_report_from_another_commit_blocks_decision(tmp_path):
    sha = "4" * 40
    accuracy = tmp_path / "accuracy.json"
    accuracy.write_text(json.dumps({
        "schema_version": 1,
        "artifact_type": "solenos_heldout_accuracy_evaluation",
        "evaluator_version": "solenos-heldout-evaluator.v1",
        "split": "held_out",
        "model_version": "qwen-test",
        "prompt_version": "prompt-1",
        "runtime_version": "runtime-1",
        "evaluated_commit_sha": "5" * 40,
        "dataset_sha256": "a" * 64,
        "policy_sha256": "b" * 64,
        "model_outputs_sha256": "c" * 64,
        "domain_results": {},
        "scope": {
            "aggregate_accuracy_score": False,
            "model_self_grading": False,
            "clinical_validity_established": False,
            "production_care_data_used": False,
            "human_ground_truth_required": True,
        },
    }), encoding="utf-8")
    report = _build_with_optional_layer(tmp_path, sha=sha, run_id=304, accuracy_path=accuracy)
    assert report["accuracy_model_evaluation_evidence"]["status"] == "BLOCKED"
    assert report["quality_decision"]["decision"] == "BLOCKED"
    assert report["gate_result"] == "not_certified"


def test_runtime_pass_claim_with_draft_threshold_policy_is_blocked(tmp_path):
    sha = "6" * 40
    runtime = tmp_path / "runtime.json"
    runtime.write_text(json.dumps({
        "schema_version": 1,
        "artifact_type": "solenos_runtime_quality_window",
        "deployment_commit_sha": sha,
        "status": "PASS",
        "policy_status": "draft",
        "log_sha256": "a" * 64,
        "policy_sha256": "b" * 64,
        "request_count": 40,
        "window": {"start": "2026-12-12T10:00:00+00:00", "end": "2026-12-12T11:00:00+00:00"},
    }), encoding="utf-8")
    report = _build_with_optional_layer(tmp_path, sha=sha, run_id=305, runtime_path=runtime)
    assert report["runtime_quality_evidence"]["status"] == "BLOCKED"
    assert report["quality_decision"]["decision"] == "BLOCKED"
    assert report["gate_result"] == "not_certified"


def test_approved_runtime_claim_without_reviewer_provenance_is_blocked(tmp_path):
    sha = "7" * 40
    runtime = tmp_path / "runtime.json"
    runtime.write_text(json.dumps({
        "schema_version": 1,
        "artifact_type": "solenos_runtime_quality_window",
        "deployment_commit_sha": sha,
        "status": "PASS",
        "policy_status": "approved",
        "log_sha256": "a" * 64,
        "policy_sha256": "b" * 64,
        "request_count": 40,
        "window": {"start": "2026-12-12T10:00:00+00:00", "end": "2026-12-12T11:00:00+00:00"},
    }), encoding="utf-8")
    report = _build_with_optional_layer(tmp_path, sha=sha, run_id=306, runtime_path=runtime)
    assert report["runtime_quality_evidence"]["status"] == "BLOCKED"
    assert report["quality_decision"]["decision"] == "BLOCKED"
