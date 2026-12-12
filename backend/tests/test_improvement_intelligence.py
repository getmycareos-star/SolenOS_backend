from app.services.improvement_intelligence import (
    build_improvement_intelligence,
    evaluate_quality_metric,
)


def test_metric_does_not_report_zero_when_evidence_is_missing():
    result = evaluate_quality_metric(
        metric="retrieval_accuracy",
        numerator=None,
        denominator=None,
        observation_window_days=30,
        minimum_denominator=10,
    )
    assert result["status"] == "insufficient_evidence"
    assert result["rate"] is None
    assert result["numerator"] is None


def test_metric_requires_minimum_denominator_and_valid_rate():
    small = evaluate_quality_metric(
        metric="retrieval_accuracy", numerator=3, denominator=4,
        observation_window_days=30, minimum_denominator=10,
    )
    assert small["status"] == "insufficient_evidence"
    assert small["rate"] is None
    valid = evaluate_quality_metric(
        metric="retrieval_accuracy", numerator=8, denominator=10,
        observation_window_days=30, minimum_denominator=10,
    )
    assert valid["status"] == "measurable"
    assert valid["rate"] == 0.8


def test_metric_rejects_numerator_above_denominator():
    result = evaluate_quality_metric(
        metric="correction_propagation", numerator=11, denominator=10,
        observation_window_days=30, minimum_denominator=5,
    )
    assert result["status"] == "insufficient_evidence"
    assert "numerator_exceeds_denominator" in result["evidence_reasons"]


def test_improvement_projection_keeps_execution_and_experience_unknown_without_evidence():
    result = build_improvement_intelligence(
        person_understanding={
            "status": "available",
            "dependency_manifest": {"status": "complete", "dependency_snapshot_sha256": "abc"},
            "dimensions": {
                "daily_function_independence": {
                    "status": "available", "evidence_record_count": 2,
                    "evidence_record_ids": ["a", "b"], "baseline_status": "established",
                    "changes": [], "patterns": [], "behavioural_findings": [],
                    "conflicts": [], "missing_information": [],
                }
            },
        }
    )
    assert result["read_only"] is True
    assert result["lcr_is_sole_source_of_truth"] is True
    assert result["independent_dimensions"]["understanding"]["status"] == "available"
    assert result["independent_dimensions"]["execution"]["status"] == "unknown"
    assert result["independent_dimensions"]["experience"]["status"] == "unknown"
    assert len(result["quality_metrics"]) == 12
    assert all(item["status"] == "insufficient_evidence" and item["rate"] is None for item in result["quality_metrics"].values())
    assert result["reproducibility"]["projection_sha256"]


def test_improvement_projection_flags_missing_baseline_and_incomplete_manifest():
    result = build_improvement_intelligence(
        person_understanding={
            "status": "partial",
            "dependency_manifest": {"status": "partial"},
            "dimensions": {
                "sleep": {
                    "status": "partial", "evidence_record_count": 1,
                    "evidence_record_ids": ["e1"], "baseline_status": "unknown",
                    "changes": [], "patterns": [], "behavioural_findings": [],
                    "conflicts": [{"record_id": "c1"}],
                    "missing_information": [{"record_id": "m1"}],
                }
            },
        }
    )
    codes = {item["gap_code"] for item in result["capability_gaps"]}
    assert "personal_baseline_not_established" in codes
    assert "unresolved_information_conflict" in codes
    assert "missing_information_reported" in codes
    assert "person_understanding_dependency_manifest_incomplete" in codes



def test_one_known_dimension_does_not_claim_complete_person_understanding():
    result = build_improvement_intelligence(
        person_understanding={
            "status": "partial",
            "dependency_manifest": {"status": "partial"},
            "dimensions": {
                "mobility": {
                    "status": "available", "evidence_record_count": 2,
                    "evidence_record_ids": ["m1", "m2"], "baseline_status": "established",
                },
                "sleep": {
                    "status": "unknown", "evidence_record_count": 0,
                    "evidence_record_ids": [], "baseline_status": "unknown",
                },
            },
        }
    )
    assert result["capabilities"]["continuous_care_understanding"]["status"] == "partial"
    assert result["capabilities"]["trust_and_reliability"]["status"] == "partial"

def test_every_capability_gap_has_a_caregiver_relevant_explanation():
    result = build_improvement_intelligence(
        person_understanding={
            "status": "partial",
            "dependency_manifest": {"status": "partial"},
            "dimensions": {
                "sleep": {
                    "status": "partial",
                    "evidence_record_count": 1,
                    "evidence_record_ids": ["sleep-1"],
                    "baseline_status": "unknown",
                    "conflicts": [{"record_id": "conflict-1"}],
                    "missing_information": [{"record_id": "missing-1"}],
                }
            },
        },
        coordination_snapshot=None,
        caregiver_experience_snapshot=None,
    )
    assert result["capability_gaps"]
    assert all(isinstance(gap.get("reason"), str) and gap["reason"].strip() for gap in result["capability_gaps"])
    assert all(gap.get("creates_care_fact") is False for gap in result["capability_gaps"])
    assert all(gap.get("creates_task") is False for gap in result["capability_gaps"])
