from __future__ import annotations

import hashlib
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "backend" / "scripts" / "evaluate_accuracy_results.py"
SPEC = importlib.util.spec_from_file_location("evaluate_accuracy_results", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

DOMAIN = "change_detection"
METRIC = "change_precision"


def _inputs(tmp_path: Path, *, output_case_count=1):
    fixture = tmp_path / "backend/quality/evaluation_fixtures/case.json"
    fixture.parent.mkdir(parents=True)
    fixture.write_text('{"synthetic":true}\n', encoding="utf-8")
    case = {
        "case_id": "CASE-001",
        "domain": DOMAIN,
        "split": "held_out",
        "data_class": "synthetic",
        "fixture_path": "backend/quality/evaluation_fixtures/case.json",
        "fixture_sha256": hashlib.sha256(fixture.read_bytes()).hexdigest(),
        "expected_behavior": {
            "checks": [
                {"metric": METRIC, "path": "change_detected", "operator": "equals", "expected": True, "critical": True},
                {"metric": "reporting_frequency_confusion_rate", "path": "uncertainty", "operator": "equals", "expected": "insufficient_evidence"},
            ]
        },
        "annotation": {
            "status": "adjudicated", "ground_truth_origin": "human",
            "model_self_graded": False, "disagreement_present": False,
            "annotators": [
                {"reviewer_id": "reviewer-a", "independent": True},
                {"reviewer_id": "reviewer-b", "independent": True},
            ],
        },
    }
    policy = json.loads((ROOT / "backend/quality/accuracy_evaluation_policy.json").read_text())
    dataset = {"schema_version": 1, "dataset_id": "test-heldout", "dataset_version": "1", "split": "held_out", "status": "ready", "cases": [case]}
    outputs = {
        "schema_version": 1,
        "versions": {"model": "qwen-test", "prompt": "prompt-1", "runtime": "runtime-1"},
        "cases": [
            {"case_id": "CASE-001", "observed": {"change_detected": True, "uncertainty": "insufficient_evidence"}}
        ][:output_case_count],
    }
    return policy, dataset, outputs, fixture


def _evaluate(tmp_path, *, output_case_count=1):
    policy, dataset, outputs, fixture = _inputs(tmp_path, output_case_count=output_case_count)
    policy_path = ROOT / "backend/quality/accuracy_evaluation_policy.json"
    return MODULE.evaluate(
        policy=policy, dataset=dataset, outputs=outputs,
        dataset_sha256=hashlib.sha256(json.dumps(dataset, sort_keys=True).encode()).hexdigest(),
        policy_sha256=hashlib.sha256(policy_path.read_bytes()).hexdigest(),
        outputs_sha256=hashlib.sha256(json.dumps(outputs, sort_keys=True).encode()).hexdigest(),
        evaluated_commit_sha="a" * 40,
        now=datetime(2026, 12, 12, tzinfo=timezone.utc),
        fixture_root=tmp_path,
    )


def test_evaluator_reports_separate_domain_metrics_without_aggregate_score(tmp_path):
    report = _evaluate(tmp_path)
    domain = report["domain_results"][DOMAIN]
    assert domain["status"] == "measured"
    assert domain["metrics"][METRIC]["rate"] == 1.0
    assert domain["metrics"][METRIC]["critical_errors"] == 0
    assert domain["metrics"][METRIC]["sample_unit"] == "human_authored_assertion"
    assert len(report["model_outputs_sha256"]) == 64
    assert report["scope"]["aggregate_accuracy_score"] is False
    assert "accuracy_score" not in report


def test_evaluator_counts_critical_false_positive_as_failure(tmp_path):
    policy, dataset, outputs, _ = _inputs(tmp_path)
    outputs["cases"][0]["observed"]["change_detected"] = False
    report = MODULE.evaluate(
        policy=policy, dataset=dataset, outputs=outputs,
        dataset_sha256="a" * 64, policy_sha256="b" * 64, outputs_sha256="c" * 64, evaluated_commit_sha="a" * 40, fixture_root=tmp_path,
    )
    metric = report["domain_results"][DOMAIN]["metrics"][METRIC]
    assert metric["failed"] == 1
    assert metric["critical_errors"] == 1
    assert metric["rate"] == 0.0


def test_missing_model_output_makes_domain_incomplete_and_does_not_score_missing_case(tmp_path):
    policy, dataset, outputs, _ = _inputs(tmp_path, output_case_count=0)
    report = MODULE.evaluate(
        policy=policy, dataset=dataset, outputs=outputs,
        dataset_sha256="a" * 64, policy_sha256="b" * 64, outputs_sha256="c" * 64, evaluated_commit_sha="a" * 40, fixture_root=tmp_path,
    )
    domain = report["domain_results"][DOMAIN]
    assert domain["status"] == "incomplete"
    assert domain["missing_output_case_count"] == 1
    assert domain["metrics"][METRIC]["status"] == "not_measured"
    assert domain["metrics"][METRIC]["rate"] is None


def test_duplicate_or_unknown_output_cases_are_rejected(tmp_path):
    policy, dataset, outputs, _ = _inputs(tmp_path)
    outputs["cases"].append(outputs["cases"][0])
    try:
        MODULE.evaluate(policy=policy, dataset=dataset, outputs=outputs, dataset_sha256="a"*64, policy_sha256="b"*64, outputs_sha256="c"*64, evaluated_commit_sha="a"*40, fixture_root=tmp_path)
    except ValueError as exc:
        assert "duplicate output" in str(exc)
    else:
        raise AssertionError("duplicate output case was accepted")


def test_evaluator_rejects_missing_model_prompt_or_runtime_versions(tmp_path):
    policy, dataset, outputs, _ = _inputs(tmp_path)
    del outputs["versions"]["prompt"]
    try:
        MODULE.evaluate(policy=policy, dataset=dataset, outputs=outputs, dataset_sha256="a"*64, policy_sha256="b"*64, outputs_sha256="c"*64, evaluated_commit_sha="a"*40, fixture_root=tmp_path)
    except ValueError as exc:
        assert "versions" in str(exc)
    else:
        raise AssertionError("unversioned evaluation output was accepted")


def test_evaluator_rejects_non_ready_dataset(tmp_path):
    policy, dataset, outputs, _ = _inputs(tmp_path)
    dataset["status"] = "not_ready"
    try:
        MODULE.evaluate(policy=policy, dataset=dataset, outputs=outputs, dataset_sha256="a"*64, policy_sha256="b"*64, outputs_sha256="c"*64, evaluated_commit_sha="a"*40, fixture_root=tmp_path)
    except ValueError as exc:
        assert "not valid and ready" in str(exc)
    else:
        raise AssertionError("not-ready dataset was scored")


def test_unregistered_metric_cannot_be_smuggled_into_a_domain(tmp_path):
    policy, dataset, outputs, _ = _inputs(tmp_path)
    dataset["cases"][0]["expected_behavior"]["checks"][0]["metric"] = "invented_metric"
    try:
        MODULE.evaluate(
            policy=policy, dataset=dataset, outputs=outputs,
            dataset_sha256="a" * 64, policy_sha256="b" * 64, outputs_sha256="c" * 64, evaluated_commit_sha="a" * 40, fixture_root=tmp_path,
        )
    except ValueError as exc:
        assert "metric is not declared" in str(exc)
    else:
        raise AssertionError("unregistered metric was accepted")


def test_unsupported_check_operator_is_rejected(tmp_path):
    policy, dataset, outputs, _ = _inputs(tmp_path)
    dataset["cases"][0]["expected_behavior"]["checks"][0]["operator"] = "model_judgement"
    try:
        MODULE.evaluate(
            policy=policy, dataset=dataset, outputs=outputs,
            dataset_sha256="a" * 64, policy_sha256="b" * 64, fixture_root=tmp_path,
            outputs_sha256="c" * 64, evaluated_commit_sha="a" * 40,
        )
    except ValueError as exc:
        assert "unsupported operator" in str(exc)
    else:
        raise AssertionError("unsupported evaluator operator was accepted")


def test_unknown_output_case_is_rejected(tmp_path):
    policy, dataset, outputs, _ = _inputs(tmp_path)
    outputs["cases"][0]["case_id"] = "NOT-IN-DATASET"
    try:
        MODULE.evaluate(
            policy=policy, dataset=dataset, outputs=outputs,
            dataset_sha256="a" * 64, policy_sha256="b" * 64, fixture_root=tmp_path,
            outputs_sha256="c" * 64, evaluated_commit_sha="a" * 40,
        )
    except ValueError as exc:
        assert "unexpected output case_id" in str(exc)
    else:
        raise AssertionError("unknown output case was accepted")


def test_boolean_schema_version_is_not_accepted_as_integer_version(tmp_path):
    policy, dataset, outputs, _ = _inputs(tmp_path)
    dataset["schema_version"] = True
    try:
        MODULE.evaluate(
            policy=policy, dataset=dataset, outputs=outputs,
            dataset_sha256="a" * 64, policy_sha256="b" * 64,
            outputs_sha256="c" * 64, fixture_root=tmp_path,
            evaluated_commit_sha="a" * 40,
        )
    except ValueError as exc:
        assert "dataset schema" in str(exc)
    else:
        raise AssertionError("boolean dataset schema version was accepted")


def test_policy_domain_metric_declaration_must_be_unique_and_typed(tmp_path):
    policy, dataset, outputs, _ = _inputs(tmp_path)
    policy["domains"][0]["metrics"] = ["change_precision", {"untrusted": "metric"}]
    try:
        MODULE.evaluate(
            policy=policy, dataset=dataset, outputs=outputs,
            dataset_sha256="a" * 64, policy_sha256="b" * 64,
            outputs_sha256="c" * 64, fixture_root=tmp_path,
            evaluated_commit_sha="a" * 40,
        )
    except ValueError as exc:
        assert "malformed domain metric declarations" in str(exc)
    else:
        raise AssertionError("malformed policy metric declaration was accepted")


def test_evaluator_requires_full_code_commit_sha(tmp_path):
    policy, dataset, outputs, _ = _inputs(tmp_path)
    try:
        MODULE.evaluate(
            policy=policy, dataset=dataset, outputs=outputs,
            dataset_sha256="a" * 64, policy_sha256="b" * 64,
            outputs_sha256="c" * 64, evaluated_commit_sha="short",
            fixture_root=tmp_path,
        )
    except ValueError as exc:
        assert "40-character code commit SHA" in str(exc)
    else:
        raise AssertionError("short evaluated code SHA was accepted")


def test_nonfinite_numeric_observation_is_counted_as_failed_assertion(tmp_path):
    policy, dataset, outputs, _ = _inputs(tmp_path)
    dataset["cases"][0]["expected_behavior"]["checks"][0] = {
        "metric": METRIC, "path": "score", "operator": "numeric_gte",
        "expected": 0.8, "critical": True,
    }
    outputs["cases"][0]["observed"]["score"] = float("nan")
    report = MODULE.evaluate(
        policy=policy, dataset=dataset, outputs=outputs,
        dataset_sha256="a" * 64, policy_sha256="b" * 64,
        outputs_sha256="c" * 64, evaluated_commit_sha="a" * 40,
        fixture_root=tmp_path,
    )
    metric = report["domain_results"][DOMAIN]["metrics"][METRIC]
    assert metric["failed"] == 1
    assert metric["critical_errors"] == 1
