from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = ROOT / "backend" / "scripts" / "validate_quality_contracts.py"
SPEC = importlib.util.spec_from_file_location("validate_quality_contracts", MODULE_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def _payload(state: str = "partially_mapped") -> dict:
    return {
        "schema_version": 1,
        "purpose": "test fixture",
        "evidence_policy": {
            "allowed_states": ["mapped_unverified", "partially_mapped", "verified"],
            "verified_requires": [
                "commit_sha", "workflow_run_url", "workflow_run_id", "conclusion", "test_nodeids"
            ],
            "no_aggregate_accuracy_score": True,
        },
        "contracts": [{
            "id": "QG-TEST-001",
            "domain": "test",
            "severity": "critical",
            "invariant": "A test invariant.",
            "authoritative_boundary": "A real enforcement boundary.",
            "required_failure_modes": ["negative_case"],
            "test_files": ["backend/tests/test_contract_anchor.py"],
            "test_nodeids": ["backend/tests/test_contract_anchor.py::test_anchor"],
            "failure_mode_coverage": {},
            "uncovered_failure_modes": ["negative_case"],
            "known_gaps": ["A deliberately unverified fixture gap."],
            "verification_state": state,
        }],
    }


def _write_fixture(tmp_path: Path, payload: dict) -> Path:
    test_file = tmp_path / "backend" / "tests" / "test_contract_anchor.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_anchor():\n    assert True\n", encoding="utf-8")
    register = tmp_path / "backend" / "quality" / "quality_contracts.json"
    register.parent.mkdir(parents=True, exist_ok=True)
    register.write_text(json.dumps(payload), encoding="utf-8")
    return register


def test_current_quality_contract_register_has_valid_traceability():
    errors = MODULE.validate_registry(
        root=ROOT,
        registry_path=ROOT / "backend" / "quality" / "quality_contracts.json",
    )
    assert errors == []


def test_register_rejects_missing_test_anchor(tmp_path: Path):
    payload = _payload()
    payload["contracts"][0]["test_files"] = ["backend/tests/test_missing.py"]
    errors = MODULE.validate_registry(tmp_path, _write_fixture(tmp_path, payload))
    assert any("does not exist" in error for error in errors)


def test_register_rejects_verified_state_without_exact_run_evidence(tmp_path: Path):
    payload = _payload("verified")
    errors = MODULE.validate_registry(tmp_path, _write_fixture(tmp_path, payload))
    assert any("requires verification_evidence" in error for error in errors)


def test_register_rejects_test_anchor_path_escape(tmp_path: Path):
    payload = _payload()
    payload["contracts"][0]["test_files"] = ["backend/tests/../../outside.py"]
    errors = MODULE.validate_registry(tmp_path, _write_fixture(tmp_path, payload))
    assert any("escapes repository root" in error for error in errors)


def test_register_rejects_test_file_without_test_declaration(tmp_path: Path):
    payload = _payload()
    register = _write_fixture(tmp_path, payload)
    (tmp_path / "backend" / "tests" / "test_contract_anchor.py").write_text(
        "def helper():\n    return True\n", encoding="utf-8"
    )
    errors = MODULE.validate_registry(tmp_path, register)
    assert any("no discoverable test declaration" in error for error in errors)



def test_register_accepts_verified_state_with_complete_exact_run_evidence(tmp_path: Path):
    payload = _payload("verified")
    payload["contracts"][0]["known_gaps"] = []
    payload["contracts"][0]["failure_mode_coverage"] = {
        "negative_case": ["backend/tests/test_contract_anchor.py::test_anchor"]
    }
    payload["contracts"][0]["uncovered_failure_modes"] = []
    payload["contracts"][0]["verification_evidence"] = {
        "commit_sha": "a" * 40,
        "workflow_run_url": "https://github.com/example/repo/actions/runs/123",
        "workflow_run_id": 123,
        "conclusion": "success",
        "test_nodeids": ["backend/tests/test_contract_anchor.py::test_anchor"],
    }
    errors = MODULE.validate_registry(tmp_path, _write_fixture(tmp_path, payload))
    assert errors == []


def test_register_rejects_node_id_for_missing_test_function(tmp_path: Path):
    payload = _payload()
    payload["contracts"][0]["test_nodeids"] = [
        "backend/tests/test_contract_anchor.py::test_does_not_exist"
    ]
    errors = MODULE.validate_registry(tmp_path, _write_fixture(tmp_path, payload))
    assert any("missing test function" in error for error in errors)


def test_register_requires_known_gaps_to_be_explicit(tmp_path: Path):
    payload = _payload()
    del payload["contracts"][0]["known_gaps"]
    errors = MODULE.validate_registry(tmp_path, _write_fixture(tmp_path, payload))
    assert any("missing fields" in error for error in errors)


def test_verified_evidence_must_cover_the_contracts_exact_node_ids(tmp_path: Path):
    payload = _payload("verified")
    payload["contracts"][0]["known_gaps"] = []
    payload["contracts"][0]["verification_evidence"] = {
        "commit_sha": "d" * 40,
        "workflow_run_url": "https://github.com/example/repo/actions/runs/127",
        "workflow_run_id": 127,
        "conclusion": "success",
        "test_nodeids": ["backend/tests/test_contract_anchor.py::test_another"],
    }
    errors = MODULE.validate_registry(tmp_path, _write_fixture(tmp_path, payload))
    assert any("cover exactly the contract test_nodeids" in error for error in errors)


def test_register_rejects_failure_mode_missing_from_covered_and_uncovered_sets(tmp_path: Path):
    payload = _payload()
    payload["contracts"][0]["uncovered_failure_modes"] = []
    errors = MODULE.validate_registry(tmp_path, _write_fixture(tmp_path, payload))
    assert any("must partition required_failure_modes" in error for error in errors)


def test_register_rejects_failure_mode_mapped_to_undeclared_node_id(tmp_path: Path):
    payload = _payload()
    payload["contracts"][0]["failure_mode_coverage"] = {
        "negative_case": ["backend/tests/test_contract_anchor.py::test_missing"]
    }
    payload["contracts"][0]["uncovered_failure_modes"] = []
    errors = MODULE.validate_registry(tmp_path, _write_fixture(tmp_path, payload))
    assert any("references an undeclared test node" in error for error in errors)



def test_register_rejects_duplicate_required_failure_modes(tmp_path: Path):
    payload = _payload()
    payload["contracts"][0]["required_failure_modes"] = ["negative_case", "negative_case"]
    errors = MODULE.validate_registry(tmp_path, _write_fixture(tmp_path, payload))
    assert any("required_failure_modes contains duplicates" in error for error in errors)


def test_register_rejects_duplicate_uncovered_failure_modes(tmp_path: Path):
    payload = _payload()
    payload["contracts"][0]["uncovered_failure_modes"] = ["negative_case", "negative_case"]
    errors = MODULE.validate_registry(tmp_path, _write_fixture(tmp_path, payload))
    assert any("uncovered_failure_modes contains duplicates" in error for error in errors)


def test_register_rejects_invalid_failure_mode_mapping_key(tmp_path: Path):
    payload = _payload()
    payload["contracts"][0]["failure_mode_coverage"] = {
        "": ["backend/tests/test_contract_anchor.py::test_anchor"]
    }
    payload["contracts"][0]["uncovered_failure_modes"] = ["negative_case"]
    errors = MODULE.validate_registry(tmp_path, _write_fixture(tmp_path, payload))
    assert any("invalid failure-mode key" in error for error in errors)


def test_register_rejects_duplicate_json_object_keys(tmp_path: Path):
    register = _write_fixture(tmp_path, _payload())
    register.write_text(
        '{"schema_version":1,"schema_version":1,"contracts":[]}',
        encoding="utf-8",
    )
    errors = MODULE.validate_registry(tmp_path, register)
    assert any("duplicate JSON object key" in error for error in errors)
