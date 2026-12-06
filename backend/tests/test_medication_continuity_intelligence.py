from datetime import datetime, timezone
from types import SimpleNamespace

from app.services.medication_continuity_intelligence import assess_medication_continuity


def assertion(field, value, *, status="accepted", subject="med-1", kind="current_state"):
    return SimpleNamespace(
        id=f"{subject}-{field}-{value}", subject_type="medication", subject_id=subject,
        assertion_kind=kind, assertion_status=status, field=field, asserted_value=value,
    )


def test_conflicting_dose_is_reported_without_recency_winner():
    result = assess_medication_continuity([
        assertion("medication_name", "Example medicine"),
        assertion("medication_status", "active"),
        assertion("dose", "5 mg"),
        assertion("dose", "10 mg", status="reported"),
    ])
    assert len(result["discrepancies"]) == 1
    assert result["discrepancies"][0]["field"] == "dose"
    assert set(result["discrepancies"][0]["reported_values"]) == {"5 mg", "10 mg"}
    assert result["safety_boundaries"]["recency_used_to_resolve_conflicts"] is False


def test_missing_dose_and_schedule_are_gaps_not_invented_instructions():
    result = assess_medication_continuity([
        assertion("medication_name", "Example medicine"),
        assertion("medication_status", "active"),
    ])
    fields = {item["field"] for item in result["information_gaps"]}
    assert {"dose", "frequency", "schedule", "route", "prescriber"} <= fields
    assert result["medications"][0]["reported_instructions"] == {}


def test_reported_missed_dose_is_not_conflated_with_missing_record():
    event = SimpleNamespace(
        id="event-1", event_type="medication_dose_not_given",
        title="Evening dose not given", description="Caregiver reported dose was not given.",
        occurred_at=None, recorded_at=datetime.now(timezone.utc), evidence_ids=[],
    )
    result = assess_medication_continuity([], [event])
    assert len(result["reported_missed_or_not_taken_doses"]) == 1
    assert result["safety_boundaries"]["missing_administration_record_means_missed_dose"] is False


def test_possible_side_effect_is_not_attributed_to_medicine():
    event = SimpleNamespace(
        id="event-2", event_type="medication_side_effect_reported",
        title="Sleepiness reported", description="Caregiver reports sleepiness after medication.",
        occurred_at=None, recorded_at=None, evidence_ids=[],
    )
    result = assess_medication_continuity([], [event])
    assert result["reported_possible_side_effects"][0]["causation_established"] is False


def test_terminal_assertions_do_not_reappear_as_current():
    result = assess_medication_continuity([
        assertion("medication_name", "Old medicine", status="superseded"),
        assertion("medication_status", "active", status="superseded"),
    ])
    assert result["medications"] == []
    assert result["status"] == "insufficient_recorded_information"


def test_history_event_is_not_promoted_to_current_medication():
    event = SimpleNamespace(
        id="event-3", event_type="medication_started",
        title="Medication started", description="Historical report only.",
        occurred_at=None, recorded_at=None, evidence_ids=[],
    )
    result = assess_medication_continuity([], [event])
    assert result["medications"] == []
    assert result["reported_administration_events"][0]["event_id"] == "event-3"


def test_causal_and_prescription_safety_boundaries_are_explicit():
    result = assess_medication_continuity([])
    assert result["safety_boundaries"] == {
        "prescription_changes_made": False,
        "dosage_recommendations_made": False,
        "medication_causality_inferred": False,
        "missing_administration_record_means_missed_dose": False,
        "recency_used_to_resolve_conflicts": False,
        "clinical_verification_implied": False,
    }
