from datetime import datetime, timezone, timedelta
from types import SimpleNamespace

from app.services.semantic_relationship_evaluation import evaluate_semantic_relationship_candidates


def assertion(id, value, **kwargs):
    base = dict(
        id=id, person_id="person-a", subject_type="person", subject_id="patient-1",
        field="breathing", assertion_kind="current_state", asserted_value=value,
        source_text=value, source_context={}, assertion_status="reported",
        occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        observed_at=None, superseded_by_assertion_id=None,
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


def test_finds_unlinked_alias_relationship_as_review_candidate():
    rows = [
        assertion("a", "shortness of breath"),
        assertion("b", "difficulty breathing"),
    ]
    result = evaluate_semantic_relationship_candidates(rows, person_id="person-a")
    assert result["candidate_count"] == 1
    assert result["candidates"][0]["candidate_relation"] == "possible_same_topic_or_duplicate_report"
    assert result["candidates"][0]["requires_human_review"] is True


def test_negation_difference_is_candidate_contradiction_not_resolution():
    rows = [
        assertion("a", "breathing difficulty"),
        assertion("b", "no breathing difficulty"),
    ]
    result = evaluate_semantic_relationship_candidates(rows, person_id="person-a", minimum_token_overlap=0.2)
    assert result["candidate_count"] == 1
    assert result["candidates"][0]["candidate_relation"] == "possible_contradiction"
    assert result["candidates"][0]["does_not_establish_truth_or_causation"] is True


def test_distinct_event_windows_are_not_collapsed_into_a_current_conflict():
    rows = [
        assertion("a", "poor appetite", occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc)),
        assertion("b", "not eating", occurred_at=datetime(2026, 3, 1, tzinfo=timezone.utc)),
    ]
    result = evaluate_semantic_relationship_candidates(rows, person_id="person-a", minimum_token_overlap=0.1)
    assert result["candidate_count"] == 1
    assert result["candidates"][0]["temporal_status"] == "different_observation_windows"
    assert result["candidates"][0]["candidate_relation"] == "possible_temporal_recurrence_or_change"


def test_cross_person_rows_never_enter_candidate_comparison():
    rows = [
        assertion("a", "confusion"),
        assertion("private", "confusion", person_id="person-b"),
    ]
    result = evaluate_semantic_relationship_candidates(rows, person_id="person-a")
    assert result["assertions_considered"] == 1
    assert result["candidate_count"] == 0


def test_correction_chain_and_retired_assertions_are_not_compared_as_current():
    rows = [
        assertion("old", "confusion", assertion_status="superseded", superseded_by_assertion_id="new"),
        assertion("new", "confusion"),
        assertion("withdrawn", "confusion", assertion_status="withdrawn"),
    ]
    result = evaluate_semantic_relationship_candidates(rows, person_id="person-a")
    assert result["assertions_considered"] == 1
    assert result["candidate_count"] == 0


def test_missing_event_times_are_explicitly_unresolved_and_bound_is_fail_closed():
    rows = [
        assertion("a", "confusion", occurred_at=None),
        assertion("b", "confusion", occurred_at=None),
        assertion("c", "confusion", occurred_at=None),
    ]
    result = evaluate_semantic_relationship_candidates(rows, person_id="person-a", max_pairs=1)
    assert result["status"] == "indeterminate_truncated"
    assert result["truncated"] is True
    assert all(item["temporal_status"] == "event_time_unresolved" for item in result["candidates"])
