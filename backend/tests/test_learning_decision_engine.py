"""Unit tests for deterministic improvement decision assessment."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.services.learning_decision_engine import assess_aggregate, matched_attempt_metrics, task_denominator_key_for_workflow, ALGORITHM_VERSION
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
    baseline = {"task_failure_rate_pct": 12}
    assert success_criteria_failures(criteria, baseline, {"task_failure_rate_pct": 6}) == []
    assert success_criteria_failures(criteria, baseline, {"task_failure_rate_pct": 11}) == ["failure_rate_reduction_pct"]
    assert success_criteria_failures(criteria, baseline, {}) == ["failure_rate_reduction_pct"]
    assert success_criteria_failures(criteria, {"task_failure_rate_pct": 0}, {"task_failure_rate_pct": 0}) == ["failure_rate_reduction_pct"]


def test_absolute_success_criteria_require_present_numeric_metrics():
    criteria = {"save_task_failure_rate_pct_at_most": 5, "completion_count_at_least": 10}
    assert success_criteria_failures(criteria, {}, {
        "save_task_failure_rate_pct": 3, "completion_count": 12,
    }) == []
    assert success_criteria_failures(criteria, {}, {
        "save_task_failure_rate_pct": 7, "completion_count": 8,
    }) == ["completion_count_at_least", "save_task_failure_rate_pct_at_most"]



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


def test_matched_attempt_metrics_require_same_person_caregiver_task_and_terminal_event():
    rows = []
    for index in range(6):
        person = f"person-{index}"
        caregiver = f"caregiver-{index}"
        task = f"task-{index}"
        rows.append((person, caregiver, task, "workflow_started"))
        if index < 4:
            rows.append((person, caregiver, task, "workflow_completed"))
        else:
            rows.append((person, caregiver, task, "save_failed"))
            rows.append((person, caregiver, task, "save_failed"))  # retries remain one failed task
    rows.extend([
        ("orphan-person", "orphan-caregiver", "orphan-task", "save_failed"),
        ("open-person", "open-caregiver", "open-task", "workflow_started"),
        ("wrong-caregiver", "other-caregiver", "task-0", "save_failed"),
    ])

    result = matched_attempt_metrics(rows, "record_daily_update")

    assert result["available"] is True
    assert result["terminal_task_count"] == 6
    assert result["tasks_with_failure"] == 2
    assert result["distinct_people"] == 6
    assert result["task_failure_rate_pct"] == 33.33
    assert result["measurement"] == "matched_started_and_terminal_task_instances"


def test_matched_attempt_metrics_suppresses_sub_k_denominators():
    rows = []
    for index in range(4):
        task = f"task-{index}"
        rows.extend([
            (f"person-{index}", f"caregiver-{index}", task, "workflow_started"),
            (f"person-{index}", f"caregiver-{index}", task, "save_failed"),
        ])

    result = matched_attempt_metrics(rows, "record_daily_update")

    assert result["available"] is False
    assert result["terminal_task_count"] is None
    assert result["tasks_with_failure"] is None
    assert result["task_failure_rate_pct"] is None
    assert result["median_task_elapsed_seconds"] is None
    assert result["elapsed_task_count"] is None
    assert result["unavailable_reason"] == "matched_attempt_population_below_k"



def test_matched_attempt_metrics_reports_median_elapsed_time_only_for_k_anonymous_people():
    rows = []
    for index in range(6):
        task = f"timed-task-{index}"
        rows.append((f"person-{index}", f"caregiver-{index}", task, "workflow_started", None))
        rows.append((
            f"person-{index}",
            f"caregiver-{index}",
            task,
            "save_failed" if index == 0 else "workflow_completed",
            (index + 1) * 1000,
        ))
    result = matched_attempt_metrics(rows, "appointment_action")
    assert result["median_task_elapsed_seconds"] == 3.5
    assert result["elapsed_task_count"] == 6
    assert result["elapsed_distinct_people"] == 6
    assert result["elapsed_measurement"] == "client_wall_clock_elapsed_not_active_effort"



def test_elapsed_time_is_withheld_when_timed_subset_is_below_k_even_if_failure_denominator_is_available():
    rows = []
    for index in range(6):
        task = f"mixed-timing-task-{index}"
        rows.append((f"person-{index}", f"caregiver-{index}", task, "workflow_started", None))
        rows.append((
            f"person-{index}",
            f"caregiver-{index}",
            task,
            "workflow_completed",
            (index + 1) * 1000 if index < 4 else None,
        ))
    result = matched_attempt_metrics(rows, "handoff_action")
    assert result["available"] is True
    assert result["terminal_task_count"] == 6
    assert result["elapsed_distinct_people"] == 4
    assert result["median_task_elapsed_seconds"] is None
    assert result["elapsed_task_count"] is None
    assert result["elapsed_measurement"] is None


def test_save_failure_decision_uses_matched_denominator_without_claiming_causality():
    metrics = {
        "available": True,
        "task_key": "record_daily_update",
        "terminal_task_count": 20,
        "tasks_with_failure": 4,
        "distinct_people": 8,
        "task_failure_rate_pct": 20.0,
        "measurement": "matched_started_and_terminal_task_instances",
    }
    result = assess_aggregate(_aggregate("save_failed"), attempt_metrics=metrics)

    assert "attempt_denominator_missing" not in result["evidence_gaps"]
    assert result["evidence_snapshot"]["attempt_denominator_available"] is True
    assert result["evidence_snapshot"]["terminal_task_count"] == 20
    assert result["evidence_snapshot"]["tasks_with_failure"] == 4
    assert result["evidence_snapshot"]["task_failure_rate_pct"] == 20.0
    assert result["impact_assessment"]["matched_task_measurement"]["task_failure_rate_pct"] == 20.0
    assert result["impact_assessment"]["measured_caregiver_impact"] is False
    assert result["impact_assessment"]["causal_effect_established"] is False



def test_task_denominator_registry_is_explicit_and_workflow_scoped():
    assert task_denominator_key_for_workflow("daily_care") == "record_daily_update"
    assert task_denominator_key_for_workflow("documents") == "document_upload"
    assert task_denominator_key_for_workflow("appointments") == "appointment_action"
    assert task_denominator_key_for_workflow("handoffs") == "handoff_action"
    assert task_denominator_key_for_workflow("companion") == "companion_action"
    assert task_denominator_key_for_workflow("onboarding") is None
    assert task_denominator_key_for_workflow("settings") is None
