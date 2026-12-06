from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, relative: str):
    path = ROOT / relative
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PLUGIN = _load("quality_pytest_plugin", "backend/scripts/quality_pytest_plugin.py")
VALIDATOR = _load("validate_quality_test_results", "backend/scripts/validate_quality_test_results.py")


def _registry():
    return {
        "contracts": [{
            "id": "QG-TEST-001",
            "test_nodeids": [
                "backend/tests/test_sample.py::test_one",
                "backend/tests/test_sample.py::test_two",
            ],
            "verification_state": "partially_mapped",
            "uncovered_failure_modes": ["concurrent_retry"],
            "known_gaps": ["Concurrency coverage remains outstanding."],
        }]
    }


def _report(outcomes=None):
    registry = _registry()
    return PLUGIN.build_report(
        registry,
        outcomes or {
            "backend/tests/test_sample.py::test_one": "passed",
            "backend/tests/test_sample.py::test_two": "passed",
        },
        commit_sha="a" * 40,
        workflow_run_id=123,
        registry_sha256="registry-hash",
    )


def test_quality_report_records_each_exact_node_and_preserves_partial_contract_state():
    report = _report()
    assert report["overall_result"] == "passed"
    assert report["contract_results"][0]["mapped_test_result"] == "passed"
    assert report["contract_results"][0]["uncovered_failure_modes"] == ["concurrent_retry"]
    assert report["contract_results"][0]["known_gaps"]


def test_quality_report_does_not_treat_skipped_or_missing_nodes_as_passed():
    report = _report({"backend/tests/test_sample.py::test_one": "passed"})
    assert report["overall_result"] == "incomplete"
    assert report["test_results"]["backend/tests/test_sample.py::test_two"] == "not_collected"
    errors = VALIDATOR.validate_report(
        report, _registry(), registry_sha256="registry-hash",
        expected_commit_sha="a" * 40, expected_run_id=123,
    )
    assert any("did not all pass" in error for error in errors)


def test_quality_report_rejects_stale_commit_and_registry_hash():
    report = _report()
    errors = VALIDATOR.validate_report(
        report, _registry(), registry_sha256="different-hash",
        expected_commit_sha="b" * 40, expected_run_id=123,
    )
    assert any("different quality contract register" in error for error in errors)
    assert any("commit SHA" in error for error in errors)


def test_quality_report_rejects_changed_workflow_run_id():
    report = _report()
    errors = VALIDATOR.validate_report(
        report, _registry(), registry_sha256="registry-hash",
        expected_commit_sha="a" * 40, expected_run_id=999,
    )
    assert any("workflow run ID" in error for error in errors)


def test_quality_report_rejects_duplicate_contract_result_ids():
    report = _report()
    report["contract_results"].append(dict(report["contract_results"][0]))
    errors = VALIDATOR.validate_report(
        report, _registry(), registry_sha256="registry-hash",
        expected_commit_sha="a" * 40, expected_run_id=123,
    )
    assert any("duplicate contract result IDs" in error for error in errors)


def test_quality_report_rejects_non_object_contract_result():
    report = _report()
    report["contract_results"].append("not-a-contract-result")
    errors = VALIDATOR.validate_report(
        report, _registry(), registry_sha256="registry-hash",
        expected_commit_sha="a" * 40, expected_run_id=123,
    )
    assert any("non-object contract result" in error for error in errors)
