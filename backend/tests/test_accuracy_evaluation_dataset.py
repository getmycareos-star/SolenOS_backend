from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = ROOT / "backend" / "scripts" / "validate_accuracy_evaluation_dataset.py"
SPEC = importlib.util.spec_from_file_location("validate_accuracy_evaluation_dataset", MODULE_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
POLICY = json.loads((ROOT / "backend" / "quality" / "accuracy_evaluation_policy.json").read_text())


def _case(root: Path, *, status="adjudicated", annotator_count=2):
    fixture = root / "backend" / "quality" / "evaluation_fixtures" / "case-001.json"
    fixture.parent.mkdir(parents=True, exist_ok=True)
    fixture.write_text('{"synthetic": true, "observation": "Person declined breakfast twice."}\n', encoding="utf-8")
    return {
        "case_id": "SYNTH-001",
        "domain": "change_detection",
        "split": "held_out",
        "data_class": "synthetic",
        "fixture_path": "backend/quality/evaluation_fixtures/case-001.json",
        "fixture_sha256": hashlib.sha256(fixture.read_bytes()).hexdigest(),
        "expected_behavior": {
            "must_include": ["source_attribution", "time_window"],
            "must_not_claim": ["confirmed_decline_without_comparable_baseline"],
            "uncertainty_state": "insufficient_evidence",
        },
        "annotation": {
            "status": status,
            "ground_truth_origin": "human",
            "model_self_graded": False,
            "disagreement_present": False,
            "annotators": [
                {"reviewer_id": f"reviewer-{i}", "independent": True}
                for i in range(annotator_count)
            ],
            "adjudicator_id": "independent-adjudicator",
            "adjudication_decision": "consensus",
            "adjudicated_at": "2026-12-01T12:00:00+00:00",
        },
    }


def test_empty_held_out_dataset_is_not_ready_not_zero_accuracy(tmp_path: Path):
    dataset = {"status": "not_ready", "cases": []}
    errors, status = MODULE.validate_dataset(dataset, POLICY, root=tmp_path)
    assert errors == []
    assert status == "not_ready"


def test_draft_labels_never_become_gold_accuracy_cases(tmp_path: Path):
    dataset = {"status": "not_ready", "cases": [_case(tmp_path, status="draft")]}
    errors, status = MODULE.validate_dataset(dataset, POLICY, root=tmp_path)
    assert errors == []
    assert status == "not_ready"


def test_two_independent_human_annotators_make_a_case_gold_eligible(tmp_path: Path):
    dataset = {"status": "ready", "cases": [_case(tmp_path)]}
    errors, status = MODULE.validate_dataset(dataset, POLICY, root=tmp_path)
    assert errors == []
    assert status == "ready"


def test_two_annotators_without_independent_adjudication_cannot_be_scored(tmp_path: Path):
    case = _case(tmp_path)
    case["annotation"].pop("adjudicator_id")
    dataset = {"status": "ready", "cases": [case]}
    errors, status = MODULE.validate_dataset(dataset, POLICY, root=tmp_path)
    assert any("independent adjudicator distinct from the annotators" in error for error in errors)
    assert status == "invalid"


def test_single_annotator_is_rejected_for_gold_evaluation(tmp_path: Path):
    dataset = {"status": "not_ready", "cases": [_case(tmp_path, annotator_count=1)]}
    errors, status = MODULE.validate_dataset(dataset, POLICY, root=tmp_path)
    assert any("two distinct independent human annotators" in error for error in errors)
    assert status == "not_ready"


def test_fixture_hash_mismatch_is_rejected(tmp_path: Path):
    case = _case(tmp_path)
    case["fixture_sha256"] = "0" * 64
    dataset = {"status": "not_ready", "cases": [case]}
    errors, status = MODULE.validate_dataset(dataset, POLICY, root=tmp_path)
    assert any("does not match the fixture bytes" in error for error in errors)
    assert status == "not_ready"


def test_llm_generated_ground_truth_is_rejected(tmp_path: Path):
    case = _case(tmp_path)
    case["annotation"]["ground_truth_origin"] = "llm"
    dataset = {"status": "not_ready", "cases": [case]}
    errors, status = MODULE.validate_dataset(dataset, POLICY, root=tmp_path)
    assert any("human annotation" in error for error in errors)
    assert status == "not_ready"


def test_deidentified_fixture_requires_explicit_privacy_review(tmp_path: Path):
    case = _case(tmp_path)
    case["data_class"] = "deidentified"
    dataset = {"status": "not_ready", "cases": [case]}
    errors, status = MODULE.validate_dataset(dataset, POLICY, root=tmp_path)
    assert any("de-identification review" in error for error in errors)
    assert status == "not_ready"


def test_duplicate_case_ids_are_rejected(tmp_path: Path):
    first = _case(tmp_path)
    second = _case(tmp_path)
    dataset = {"status": "not_ready", "cases": [first, second]}
    errors, status = MODULE.validate_dataset(dataset, POLICY, root=tmp_path)
    assert any("duplicate evaluation case_id" in error for error in errors)
    assert status == "not_ready"


def test_non_held_out_case_cannot_enter_accuracy_scoring(tmp_path: Path):
    case = _case(tmp_path)
    case["split"] = "training"
    dataset = {"status": "not_ready", "cases": [case]}
    errors, status = MODULE.validate_dataset(dataset, POLICY, root=tmp_path)
    assert any("must be held_out" in error for error in errors)
    assert status == "not_ready"
