from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.services.caregiver_capacity_intelligence import build_caregiver_capacity_assessment


NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


def event(days_ago=0, **data):
    occurred = NOW - timedelta(days=days_ago)
    return SimpleNamespace(
        source="caregiver_report",
        event_type="capacity_check_in",
        event_data={"capacity": "unknown", **data},
        occurred_at=occurred,
        recorded_at=occurred + timedelta(minutes=2),
    )


def test_no_reports_is_insufficient_not_wellbeing_or_recovery():
    result = build_caregiver_capacity_assessment([], now=NOW)
    assert result["state"] == "insufficient_information"
    assert result["state_is_diagnostic"] is False
    assert result["pressure_dimensions"] == []


def test_unknown_answers_are_not_converted_to_recovery_or_capacity():
    result = build_caregiver_capacity_assessment([
        event(emotional_exhaustion="unknown", sleep="unknown", respite_need="unknown")
    ], now=NOW)
    assert result["state"] == "insufficient_information"
    assert result["dimensions"]["sleep"]["status"] == "not_reported"


def test_confidence_and_condition_understanding_gaps_are_not_misclassified_as_unsustainable_care():
    result = build_caregiver_capacity_assessment([
        event(care_confidence="low", condition_understanding="needs_explanation")
    ], now=NOW)
    assert result["state"] == "support_or_information_need_reported"
    assert set(result["pressure_dimensions"]) == {"care_confidence", "condition_understanding"}
    assert result["severe_pressure_dimensions"] == []
    assert result["suggested_next_step"] == (
        "Offer a clear explanation or answer one care question at a time, if wanted."
    )


def test_persistent_knowledge_gaps_alone_never_create_sustainability_concern():
    result = build_caregiver_capacity_assessment([
        event(days_ago=10, care_confidence="low", condition_understanding="needs_explanation"),
        event(days_ago=1, care_confidence="low", condition_understanding="needs_explanation"),
    ], now=NOW)
    assert result["state"] == "support_or_information_need_reported"
    assert result["persistent_pressure_dimensions"] == ["care_confidence", "condition_understanding"]


def test_single_reported_pressure_is_emerging_pressure_not_diagnosis():
    result = build_caregiver_capacity_assessment([
        event(sleep="severely_disrupted")
    ], now=NOW)
    assert result["state"] == "emerging_pressure"
    assert result["pressure_dimensions"] == ["sleep"]
    assert result["severe_pressure_dimensions"] == ["sleep"]
    assert result["state_is_diagnostic"] is False


def test_multiple_distinct_pressure_domains_create_explainable_support_concern():
    result = build_caregiver_capacity_assessment([
        event(
            emotional_exhaustion="high",
            stress_overwhelm="overwhelmed",
            available_time="very_limited",
            respite_need="needed",
        )
    ], now=NOW)
    assert result["state"] == "sustainability_concern"
    assert set(result["pressure_dimensions"]) == {
        "emotional_exhaustion", "stress_overwhelm", "available_time", "respite_need"
    }
    assert result["reason_codes"]


def test_persistence_requires_multiple_report_days_and_minimum_span():
    result = build_caregiver_capacity_assessment([
        event(days_ago=10, sleep="disrupted"),
        event(days_ago=1, sleep="disrupted"),
    ], now=NOW)
    assert result["state"] == "increasing_strain"
    assert result["persistent_pressure_dimensions"] == ["sleep"]


def test_explicit_recovery_clears_current_and_persistent_pressure_state():
    result = build_caregiver_capacity_assessment([
        event(days_ago=12, sleep="disrupted"),
        event(days_ago=5, sleep="severely_disrupted"),
        event(days_ago=0, sleep="adequate"),
    ], now=NOW)
    assert result["dimensions"]["sleep"]["latest_value"] == "adequate"
    assert result["dimensions"]["sleep"]["persistent_pressure_reported"] is False
    assert "sleep" not in result["persistent_pressure_dimensions"]
    assert "sleep" not in result["pressure_dimensions"]
    assert result["state"] == "no_current_pressure_reported"


def test_one_day_repeated_reports_do_not_claim_persistent_pressure():
    result = build_caregiver_capacity_assessment([
        event(days_ago=1, sleep="disrupted"),
        event(days_ago=1, sleep="severely_disrupted"),
    ], now=NOW)
    assert result["persistent_pressure_dimensions"] == []


def test_stale_reports_are_excluded_and_counted():
    result = build_caregiver_capacity_assessment([
        event(days_ago=60, sleep="severely_disrupted")
    ], now=NOW)
    assert result["state"] == "insufficient_information"
    assert result["evidence"]["stale_events_excluded"] == 1


def test_non_caregiver_report_source_is_rejected():
    row = event(sleep="severely_disrupted")
    row.source = "product_observation"
    result = build_caregiver_capacity_assessment([row], now=NOW)
    assert result["state"] == "insufficient_information"
    assert result["evidence"]["non_caregiver_or_invalid_events_excluded"] == 1


def test_future_or_timezone_naive_event_is_rejected():
    future = event(sleep="severely_disrupted")
    future.occurred_at = NOW + timedelta(days=2)
    naive = event(available_time="very_limited")
    naive.occurred_at = NOW.replace(tzinfo=None)
    result = build_caregiver_capacity_assessment([future, naive], now=NOW)
    assert result["state"] == "insufficient_information"
    assert result["evidence"]["non_caregiver_or_invalid_events_excluded"] == 2


def test_truncated_sample_is_explicitly_partial():
    result = build_caregiver_capacity_assessment(
        [event(sleep="disrupted")], now=NOW, sample_truncated=True
    )
    assert result["evidence"]["partial"] is True
    assert result["evidence"]["sample_truncated"] is True


def test_product_telemetry_is_never_an_input_or_reason_code():
    result = build_caregiver_capacity_assessment([
        event(sleep="adequate")
    ], now=NOW)
    serialized = str(result).casefold()
    assert "workflow_abandoned" not in serialized
    assert "response_delay" not in serialized
    assert "missed_task" not in serialized


def test_withdrawal_marker_removes_target_from_current_assessment_without_mutating_history():
    original = event(days_ago=1, sleep="severely_disrupted")
    original.id = "original-report"
    withdrawal = event(days_ago=0, capacity="unknown", report_action="withdraw", target_event_id="original-report")
    withdrawal.id = "withdrawal-marker"
    result = build_caregiver_capacity_assessment([original, withdrawal], now=NOW)
    assert result["state"] == "insufficient_information"
    assert result["dimensions"]["sleep"]["status"] == "not_reported"


def test_recent_correction_to_stale_root_is_honoured_without_resurrecting_stale_dimensions():
    original = event(days_ago=60, sleep="severely_disrupted", available_time="very_limited")
    original.id = "stale-original"
    correction = event(days_ago=0, capacity="unknown", sleep="adequate")
    correction.id = "recent-correction"
    correction.event_data.update({
        "report_action": "correct",
        "target_event_id": "stale-original",
    })
    result = build_caregiver_capacity_assessment([original, correction], now=NOW)
    assert result["dimensions"]["sleep"]["latest_value"] == "adequate"
    assert result["dimensions"]["available_time"]["status"] == "not_reported"
    assert result["state"] == "no_current_pressure_reported"
    assert result["evidence"]["stale_events_excluded"] == 1


def test_correction_marker_supersedes_original_and_contributes_corrected_answer():
    original = event(days_ago=2, sleep="severely_disrupted")
    original.id = "original-report"
    correction = event(days_ago=0, capacity="unknown", report_action="correct",
                       target_event_id="original-report", sleep="adequate")
    correction.id = "correction-report"
    result = build_caregiver_capacity_assessment([original, correction], now=NOW)
    assert result["state"] == "no_current_pressure_reported"
    assert result["dimensions"]["sleep"]["latest_value"] == "adequate"
    assert result["dimensions"]["sleep"]["report_count"] == 1


def test_withdrawn_report_does_not_reappear_when_marker_is_newer():
    original = event(days_ago=20, sleep="disrupted")
    original.id = "old-report"
    withdrawal = event(days_ago=0, capacity="unknown", report_action="withdraw", target_event_id="old-report")
    withdrawal.id = "withdrawal"
    result = build_caregiver_capacity_assessment([original, withdrawal], now=NOW)
    assert "sleep" not in result["pressure_dimensions"]


def test_capacity_event_contract_accepts_only_allowlisted_voluntary_dimensions_and_lifecycle_actions():
    import pytest
    from fastapi import HTTPException
    from app.api.caregiver_adaptation import _validate_event_data

    _validate_event_data("capacity_check_in", {
        "capacity": "unknown",
        "emotional_exhaustion": "high",
        "stress_overwhelm": "overwhelmed",
        "care_confidence": "uncertain",
        "condition_understanding": "some_questions",
        "responsibility_difficulty": "difficult",
        "respite_need": "needed",
    })
    _validate_event_data("capacity_check_in", {
        "capacity": "unknown",
        "report_action": "withdraw",
        "target_event_id": "8f3c9c8d-5a7a-4b1e-9b9d-3d1e6c7a8f10",
    })
    with pytest.raises(HTTPException):
        _validate_event_data("capacity_check_in", {
            "capacity": "unknown", "mental_health_score": 9,
        })
    with pytest.raises(HTTPException):
        _validate_event_data("capacity_check_in", {
            "capacity": "unknown", "report_action": "withdraw", "target_event_id": "not-a-uuid",
        })


def test_lack_of_reported_support_is_a_separate_pressure_dimension():
    result = build_caregiver_capacity_assessment([
        event(support_available="none", respite_need="needed")
    ], now=NOW)
    assert set(result["pressure_dimensions"]) == {"support_available", "respite_need"}
    assert result["state"] == "increasing_strain"


def test_partial_correction_changes_only_the_dimensions_the_caregiver_corrected():
    original = event(days_ago=2, emotional_exhaustion="high", sleep="severely_disrupted")
    original.id = "original-report"
    correction = event(days_ago=0, capacity="unknown", report_action="correct",
                       target_event_id="original-report", emotional_exhaustion="none")
    correction.id = "correction-report"
    result = build_caregiver_capacity_assessment([original, correction], now=NOW)
    assert result["dimensions"]["emotional_exhaustion"]["latest_value"] == "none"
    assert result["dimensions"]["sleep"]["latest_value"] == "severely_disrupted"
    assert result["pressure_dimensions"] == ["sleep"]


def test_explicit_unknown_correction_clears_only_that_dimension():
    original = event(days_ago=2, emotional_exhaustion="high", sleep="disrupted")
    original.id = "original-report"
    correction = event(days_ago=0, capacity="unknown", report_action="correct",
                       target_event_id="original-report", emotional_exhaustion="unknown")
    correction.id = "correction-report"
    result = build_caregiver_capacity_assessment([original, correction], now=NOW)
    assert result["dimensions"]["emotional_exhaustion"]["status"] == "not_reported"
    assert result["dimensions"]["sleep"]["latest_value"] == "disrupted"
    assert result["pressure_dimensions"] == ["sleep"]


def test_withdrawing_a_correction_restores_the_original_reported_dimension():
    original = event(days_ago=3, emotional_exhaustion="high", sleep="disrupted")
    original.id = "original-report"
    correction = event(days_ago=2, capacity="unknown", report_action="correct",
                       target_event_id="original-report", emotional_exhaustion="none")
    correction.id = "correction-report"
    withdrawal = event(days_ago=0, capacity="unknown", report_action="withdraw",
                       target_event_id="correction-report")
    withdrawal.id = "withdraw-correction"
    result = build_caregiver_capacity_assessment(
        [original, correction, withdrawal], now=NOW
    )
    assert result["dimensions"]["emotional_exhaustion"]["latest_value"] == "high"
    assert result["dimensions"]["sleep"]["latest_value"] == "disrupted"
    assert set(result["pressure_dimensions"]) == {"emotional_exhaustion", "sleep"}


def test_exact_event_limit_is_not_marked_truncated_without_evidence_of_omitted_rows():
    rows = [event(sleep="disrupted") for _ in range(250)]
    result = build_caregiver_capacity_assessment(rows, now=NOW)
    assert result["evidence"]["sample_truncated"] is False
    assert result["evidence"]["partial"] is False


def test_more_than_event_limit_is_bounded_and_marked_partial():
    rows = [event(sleep="disrupted") for _ in range(251)]
    result = build_caregiver_capacity_assessment(rows, now=NOW)
    assert result["evidence"]["examined_events"] == 250
    assert result["evidence"]["sample_truncated"] is True
    assert result["evidence"]["partial"] is True


def test_orphaned_correction_does_not_revive_source_withdrawn_outside_bounded_sample():
    correction = event(days_ago=1, capacity="unknown", report_action="correct",
                       target_event_id="older-root-not-in-window", sleep="severely_disrupted")
    correction.id = "orphan-correction"
    withdrawal = event(days_ago=0, capacity="unknown", report_action="withdraw",
                       target_event_id="older-root-not-in-window")
    withdrawal.id = "root-withdrawal"
    result = build_caregiver_capacity_assessment([correction, withdrawal], now=NOW)
    assert result["state"] == "insufficient_information"


def test_orphaned_correction_without_source_is_explicitly_partial():
    correction = event(days_ago=1, capacity="unknown", report_action="correct",
                       target_event_id="older-root-not-in-window", sleep="disrupted")
    correction.id = "orphan-correction"
    result = build_caregiver_capacity_assessment([correction], now=NOW)
    assert result["evidence"]["unresolved_correction_sources"] == 1
    assert result["evidence"]["partial"] is True


def test_duplicate_correction_markers_do_not_depend_on_history_order():
    original = event(days_ago=3, emotional_exhaustion="high")
    original.id = "original-report"
    correction_a = event(days_ago=2, capacity="unknown", report_action="correct",
                         target_event_id="original-report", emotional_exhaustion="none")
    correction_a.id = "correction-a"
    correction_b = event(days_ago=1, capacity="unknown", report_action="correct",
                         target_event_id="original-report", emotional_exhaustion="severe")
    correction_b.id = "correction-b"
    result = build_caregiver_capacity_assessment(
        [correction_b, original, correction_a], now=NOW
    )
    assert result["dimensions"]["emotional_exhaustion"]["latest_value"] == "high"
    assert result["evidence"]["unresolved_correction_sources"] == 1
    assert result["evidence"]["partial"] is True
