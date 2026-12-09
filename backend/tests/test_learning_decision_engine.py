"""Unit tests for deterministic improvement decision assessment."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.services.learning_decision_engine import assess_aggregate, ALGORITHM_VERSION
from app.services.learning_experiments import success_criteria_failures
from app.services.learning_impact_assessment import assess_product_impact


def _aggregate(event_name, event_count=20, people=8, days_old=1):
    end = datetime.now(timezone.utc) - timedelta(days=days_old)
    return SimpleNamespace(
        workflow="documents",
        event_name=event_name,
        event_count=event_count,
        distinct_people=people,
        minimum_subject_threshold=5,
        window_start=end - timedelta(days=30),
        window_end=end,
        subject_population_digest="f" * 64,
    )


def test_decision_assessment_is_deterministic_and_explainable():
    aggregate = _aggregate("api_write_failed")
    first = assess_aggregate(aggregate)
    second = assess_aggregate(aggregate)
    assert first == second
    assert first["algorithm_version"] == ALGORITHM_VERSION
    assert 0 <= first["priority_score"] <= 100
    assert first["priority_band"] in {"low", "medium", "high", "critical"}
    assert first["weakness_type"] == "write_reliability"
    assert first["severity_rubric"] == 5


def test_more_severe_and_broader_signals_rank_above_low_severity_feedback():
    severe = assess_aggregate(_aggregate("api_write_failed", event_count=40, people=20))
    mild = assess_aggregate(_aggregate("feedback_other", event_count=5, people=5))
    assert severe["priority_score"] > mild["priority_score"]


def test_successful_or_unclassified_events_do_not_become_weaknesses():
    assert assess_aggregate(_aggregate("workflow_completed")) is None
    assert assess_aggregate(_aggregate("api_write_succeeded")) is None
    assert assess_aggregate(_aggregate("appointment_created")) is None


def test_sub_k_or_stale_evidence_is_not_assessed():
    assert assess_aggregate(_aggregate("api_write_failed", people=4)) is None
    assert assess_aggregate(_aggregate("api_write_failed", days_old=31)) is None


def test_human_correction_is_not_misrepresented_as_proven_ai_failure():
    result = assess_aggregate(_aggregate("ai_suggestion_corrected"))
    assert result is not None
    assert "human_correction_may_be_appropriate_oversight_not_a_product_defect" in result["evidence_gaps"]
    assert result["evidence_quality"] == "limited"


def test_assessment_explicitly_discloses_missing_denominators_and_causality():
    result = assess_aggregate(_aggregate("api_write_failed"))
    assert result["evidence_snapshot"]["attempt_denominator_available"] is False
    assert "attempt_denominator_missing" in result["evidence_gaps"]
    assert "caregiver_outcome_not_directly_measured" in result["evidence_gaps"]
    assert "causal_attribution_not_established" in result["evidence_gaps"]
    assert "population_digest" not in result["evidence_snapshot"]



def test_success_criteria_require_measured_change_and_fail_closed():
    criteria = {"failure_rate_reduction_pct": 20}
    baseline = {"failure_rate_pct": 12}
    assert success_criteria_failures(criteria, baseline, {"failure_rate_pct": 6}) == []
    assert success_criteria_failures(criteria, baseline, {"failure_rate_pct": 11}) == ["failure_rate_reduction_pct"]
    assert success_criteria_failures(criteria, baseline, {}) == ["failure_rate_reduction_pct"]
    assert success_criteria_failures(criteria, {"failure_rate_pct": 0}, {"failure_rate_pct": 0}) == ["failure_rate_reduction_pct"]


def test_absolute_success_criteria_require_present_numeric_metrics():
    criteria = {"save_failure_rate_pct_at_most": 5, "completion_count_at_least": 10}
    assert success_criteria_failures(criteria, {}, {
        "save_failure_rate_pct": 3, "completion_count": 12,
    }) == []
    assert success_criteria_failures(criteria, {}, {
        "save_failure_rate_pct": 7, "completion_count": 8,
    }) == ["completion_count_at_least", "save_failure_rate_pct_at_most"]



def test_impact_assessment_separates_potential_continuity_consequence_from_observed_outcome():
    impact = assess_product_impact("api_write_failed", "documents", 30, 8)
    assert impact["potential_severity"] == "high"
    assert impact["continuity_relevance"] == "potentially_relevant"
    assert impact["measured_caregiver_impact"] is False
    assert impact["causal_effect_established"] is False
    assert "matched_workflow_attempt_denominator" in impact["missing_evidence"]


def test_impact_assessment_labels_caregiver_reported_burden_without_claiming_causality():
    impact = assess_product_impact("feedback_difficult", "daily_care", 8, 6)
    assert impact["caregiver_burden_evidence"] == "caregiver_reported_feedback_category"
    assert impact["measured_caregiver_impact"] is False
    assert impact["causal_effect_established"] is False


def test_ai_correction_is_not_misreported_as_measured_caregiver_harm():
    impact = assess_product_impact("ai_suggestion_corrected", "companion", 9, 5)
    assert impact["caregiver_burden_evidence"] == "not_directly_observed"
    assert impact["measured_caregiver_impact"] is False



def test_strategy_engine_returns_multiple_reversible_hypotheses_without_authorizing_changes():
    result = assess_aggregate(_aggregate("api_write_failed"))
    options = result["strategy_options"]
    assert len(options) >= 2
    assert len({item["strategy_id"] for item in options}) == len(options)
    assert all(item["requires_human_approval"] is True for item in options)
    assert all(item["reversible"] is True for item in options)
    assert all(item["production_change_authorized"] is False for item in options)
    assert all(item["tradeoffs"] and item["validation"] for item in options)



def test_sparse_high_severity_signal_is_not_automatically_critical():
    sparse = assess_aggregate(_aggregate("api_write_failed", event_count=5, people=5))
    broad = assess_aggregate(_aggregate("api_write_failed", event_count=40, people=20))
    assert sparse["priority_band"] == "high"
    assert broad["priority_band"] == "critical"



def test_recurrence_aggregate_is_assessed_with_source_provenance():
    result = assess_aggregate(_aggregate("recurrence_api_write_failed", event_count=15, people=5))
    assert result is not None
    assert result["weakness_type"] == "write_reliability"
    assert result["evidence_snapshot"]["source_kind"] == "caregiver_recurrence_aggregate"
    assert "derived_from_caregiver_scoped_recurrence_signals_and_may_overlap_usage_event_aggregate" in result["evidence_gaps"]
    assert result["impact_assessment"]["potential_severity"] == "high"
