from datetime import datetime, timezone
from types import SimpleNamespace

from app.services.medication_continuity_intelligence import assess_medication_continuity


def assertion(field, value, *, status="accepted", subject="med-1", kind="current_state"):
    return SimpleNamespace(
        id=f"{subject}-{field}-{value}", subject_type="medication", subject_id=subject,
        assertion_kind=kind, assertion_status=status, field=field, asserted_value=value,
        review_after_days=30, recorded_at=datetime.now(timezone.utc),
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


def test_medication_event_does_not_treat_creator_as_original_reporter():
    event = SimpleNamespace(
        id="event-recorder-reporter",
        event_type="medication_started",
        title="Medication started",
        description="A caregiver entered a medication update on behalf of a family member.",
        occurred_at=None,
        recorded_at=datetime.now(timezone.utc),
        evidence_ids=[],
        created_by_caregiver_id="caregiver-recorder",
        reported_by_caregiver_id=None,
        reported_by_label=None,
    )
    result = assess_medication_continuity([], [event])
    record = result["reported_medication_events"][0]
    assert record["reported_by_caregiver_id"] is None
    assert record["reported_by_label"] is None
    assert record["recorded_by_caregiver_id"] == "caregiver-recorder"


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
    assert result["reported_medication_events"][0]["event_id"] == "event-3"
    assert result["reported_administration_events"] == []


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


def test_medication_assertions_keep_field_level_source_lineage():
    source = SimpleNamespace(
        id="document-assertion-1", subject_type="medication", subject_id="med-1",
        assertion_kind="current_state", assertion_status="reported",
        field="dose", asserted_value="2 mg", review_after_days=30,
        source_label="Caregiver-reviewed discharge document",
        evidence_ids=["discharge-evidence-1"], epistemic_state="reported",
        observed_at=datetime(2026, 11, 30, tzinfo=timezone.utc),
        recorded_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        created_by_caregiver_id="caregiver-1",
    )
    result = assess_medication_continuity([
        assertion("medication_name", "Example medicine"),
        assertion("medication_status", "active"),
        source,
    ])
    sources = result["medications"][0]["assertion_sources"]
    medication_source = next(item for item in sources if item["assertion_id"] == "document-assertion-1")
    assert medication_source["source_label"] == "Caregiver-reviewed discharge document"
    assert medication_source["source_evidence_ids"] == ["discharge-evidence-1"]
    assert medication_source["epistemic_state"] == "reported"
    assert medication_source["observed_at"] == "2026-11-30T00:00:00+00:00"
    assert medication_source["recorded_at"] == "2026-12-01T00:00:00+00:00"


def test_strength_is_not_treated_as_prescribed_dose():
    result = assess_medication_continuity([
        assertion("medication_name", "Example medicine"),
        assertion("medication_status", "active"),
        assertion("strength", "250 mg per tablet"),
    ])
    medication = result["medications"][0]
    assert medication["reported_instructions"]["strength"] == "250 mg per tablet"
    assert "dose" not in medication["reported_instructions"]
    assert any(item["field"] == "dose" for item in result["information_gaps"])


def test_legacy_medication_dose_field_is_normalized_without_losing_value():
    result = assess_medication_continuity([
        assertion("medication_name", "Example medicine"),
        assertion("medication_status", "active"),
        assertion("medication_dose", "5 mg"),
    ])
    assert result["medications"][0]["reported_instructions"]["dose"] == "5 mg"


def test_expired_caregiver_review_is_not_described_as_current():
    old_review = datetime(2026, 10, 1, tzinfo=timezone.utc)
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    claims = [
        assertion("medication_name", "Example medicine"),
        assertion("medication_status", "active"),
        assertion("dose", "5 mg"),
    ]
    reviewed = {str(claim.id): old_review for claim in claims}
    result = assess_medication_continuity(
        claims,
        now=now,
        reviewed_at_by_assertion=reviewed,
    )
    medication = result["medications"][0]
    assert medication["review_state"] == "caregiver_review_expired_needs_confirmation"
    assert medication["field_review_states"]["dose"] == "caregiver_review_expired_needs_confirmation"


def test_medication_started_event_is_a_treatment_change_not_an_administration():
    event = SimpleNamespace(
        id="event-started",
        event_type="medication_started",
        title="Medication started",
        description="Caregiver reports that a new medicine was started after discharge.",
        occurred_at=None,
        recorded_at=datetime.now(timezone.utc),
        evidence_ids=[],
        created_by_caregiver_id="caregiver-1",
        occurred_at_precision="unknown",
    )
    result = assess_medication_continuity([], [event])
    assert result["counts"]["reported_treatment_changes"] == 1
    assert result["counts"]["administration_events"] == 0
    assert result["reported_treatment_changes"][0]["requires_confirmation"] is True


def test_withheld_dose_is_not_mislabeled_as_missed():
    event = SimpleNamespace(
        id="event-withheld",
        event_type="medication_dose_withheld",
        title="Dose withheld",
        description="A caregiver reports the dose was withheld pending advice.",
        occurred_at=None,
        recorded_at=datetime.now(timezone.utc),
        evidence_ids=[],
        created_by_caregiver_id="caregiver-1",
        occurred_at_precision="unknown",
    )
    result = assess_medication_continuity([], [event])
    assert result["counts"]["reported_withheld_doses"] == 1
    assert result["counts"]["reported_missed_or_not_taken_doses"] == 0


def test_reported_dose_reduction_is_a_treatment_change_not_an_instruction_update():
    event = SimpleNamespace(
        id="event-dose-reduced",
        event_type="medication_dose_reduced",
        title="Dose reduced after appointment",
        description="Caregiver reports a clinician changed the dose; exact instructions not yet recorded.",
        occurred_at=datetime.now(timezone.utc),
        recorded_at=datetime.now(timezone.utc),
        evidence_ids=[],
        created_by_caregiver_id="caregiver-1",
        occurred_at_precision="day",
    )
    result = assess_medication_continuity([], [event])
    assert result["counts"]["reported_treatment_changes"] == 1
    assert result["reported_treatment_changes"][0]["requires_confirmation"] is True
    assert result["medications"] == []


def test_structured_daily_care_supply_issue_is_classified_and_linked_to_same_person_medication():
    import json

    event = SimpleNamespace(
        id="daily-care-supply-event",
        event_type="daily_care_entry",
        title="Daily Care entry",
        description=json.dumps({
            "original_capture": {
                "medications": [{
                    "medication_id": "med-1",
                    "medication_name": "Example medicine",
                    "status": "out_of_stock",
                    "note": "The pharmacy had no supply.",
                }]
            }
        }),
        occurred_at=None,
        recorded_at=datetime.now(timezone.utc),
        evidence_ids=["evidence-1"],
        created_by_caregiver_id="caregiver-1",
        occurred_at_precision="unknown",
    )
    result = assess_medication_continuity([
        assertion("medication_name", "Example medicine"),
        assertion("medication_status", "active"),
    ], [event])
    issue = result["reported_availability_issues"][0]
    assert result["counts"]["reported_availability_issues"] == 1
    assert issue["medication_id"] == "med-1"
    assert issue["medication_link_status"] == "linked_to_same_person_medication_assertion"
    assert issue["reported_status"] == "out_of_stock"


def test_structured_daily_care_missed_and_withheld_doses_remain_distinct():
    import json

    event = SimpleNamespace(
        id="daily-care-administration-event",
        event_type="daily_care_entry",
        title="Daily Care entry",
        description=json.dumps({
            "original_capture": {
                "medications": [
                    {"medication_name": "Medicine A", "status": "missed", "dose": "5 mg"},
                    {"medication_name": "Medicine B", "status": "withheld", "dose": "2 mg"},
                    {"medication_name": "Medicine C", "status": "scheduled"},
                    {"medication_name": "Medicine D", "status": "given", "dose": "5 mg"},
                ]
            }
        }),
        occurred_at=None,
        recorded_at=datetime.now(timezone.utc),
        evidence_ids=[],
        created_by_caregiver_id="caregiver-1",
        occurred_at_precision="unknown",
    )
    result = assess_medication_continuity([], [event])
    assert result["counts"]["reported_missed_or_not_taken_doses"] == 1
    assert result["counts"]["reported_withheld_doses"] == 1
    assert result["counts"]["scheduled_doses_not_confirmed_as_given"] == 1
    assert result["counts"]["administration_events"] == 3
    assert result["counts"]["reported_given_doses"] == 1
    assert result["reported_given_doses"][0]["medication_name"] == "Medicine D"


def test_structured_medication_notes_preserve_possible_side_effect_and_treatment_change_without_causality():
    import json

    event = SimpleNamespace(
        id="daily-care-medication-note-event",
        event_type="daily_care_entry",
        title="Daily Care entry",
        description=json.dumps({
            "original_capture": {
                "medications": [
                    {
                        "medication_name": "Medicine A",
                        "status": "other",
                        "note": "Caregiver noticed possible side effect; clinician changed the dose at the last appointment.",
                    }
                ]
            }
        }),
        occurred_at=None,
        recorded_at=datetime.now(timezone.utc),
        evidence_ids=[],
        created_by_caregiver_id="caregiver-1",
        occurred_at_precision="unknown",
    )
    result = assess_medication_continuity([], [event])
    assert result["counts"]["reported_possible_side_effects"] == 1
    assert result["counts"]["reported_treatment_changes"] == 1
    assert result["reported_possible_side_effects"][0]["causation_established"] is False
    assert result["reported_treatment_changes"][0]["requires_confirmation"] is True


def test_explicit_structured_side_effect_and_treatment_change_statuses_keep_safety_boundaries():
    import json

    event = SimpleNamespace(
        id="daily-care-explicit-medication-status-event",
        event_type="structured_daily_capture",
        title="Daily Care entry",
        description=json.dumps({
            "original_capture": {
                "medications": [
                    {"medication_name": "Medicine A", "status": "possible_side_effect", "note": "Sleepiness reported."},
                    {"medication_name": "Medicine B", "status": "treatment_changed", "note": "New instructions reported after appointment."},
                ]
            }
        }),
        occurred_at=None,
        recorded_at=datetime.now(timezone.utc),
        evidence_ids=[],
        created_by_caregiver_id="caregiver-1",
        occurred_at_precision="unknown",
    )
    result = assess_medication_continuity([], [event])
    assert result["counts"]["reported_possible_side_effects"] == 1
    assert result["counts"]["reported_treatment_changes"] == 1
    assert result["reported_possible_side_effects"][0]["causation_established"] is False
    assert result["reported_treatment_changes"][0]["requires_confirmation"] is True


def test_empty_structured_daily_care_medication_list_is_not_a_medication_event():
    import json

    event = SimpleNamespace(
        id="daily-care-no-medication-entry",
        event_type="structured_daily_capture",
        title="Structured daily capture",
        description=json.dumps({
            "original_capture": {
                "capture_kind": "measurement",
                "medications": [],
                "notes": "Caregiver recorded a blood pressure measurement.",
            }
        }),
        occurred_at=None,
        recorded_at=datetime.now(timezone.utc),
        evidence_ids=[],
        created_by_caregiver_id="caregiver-1",
        occurred_at_precision="unknown",
    )
    result = assess_medication_continuity([], [event])
    assert result["counts"]["medication_events"] == 0
    assert result["status"] == "insufficient_recorded_information"


def test_medication_review_freshness_discloses_recorded_time_fallback():
    result = assess_medication_continuity([
        assertion("medication_name", "Example medicine"),
        assertion("medication_status", "active"),
        assertion("dose", "5 mg"),
    ])
    sources = result["medications"][0]["field_review_timestamp_sources"]
    assert sources["dose"] == "recorded_at_fallback"


def test_same_name_active_medication_records_are_flagged_without_merging():
    result = assess_medication_continuity([
        assertion("medication_name", "Example medicine", subject="med-1"),
        assertion("medication_status", "active", subject="med-1"),
        assertion("medication_name", "Example medicine", subject="med-2"),
        assertion("medication_status", "active", subject="med-2"),
    ])
    assert result["counts"]["possible_duplicate_medication_records"] == 1
    duplicate = result["possible_duplicate_medication_records"][0]
    assert set(duplicate["medication_ids"]) == {"med-1", "med-2"}
    assert duplicate["requires_confirmation"] is True
    assert len(result["medications"]) == 2


def test_dose_and_strength_spacing_is_normalized_without_erasing_schedule_conflicts():
    equivalent = assess_medication_continuity([
        assertion("medication_name", "Example medicine"),
        assertion("medication_status", "active"),
        assertion("dose", "5mg once daily"),
        assertion("dose", "5.0 mg once daily", status="reported"),
        assertion("strength", "250 mg per tablet"),
        assertion("strength", "250mg/tablet", status="reported"),
    ])
    assert equivalent["discrepancies"] == []

    different_schedule = assess_medication_continuity([
        assertion("medication_name", "Example medicine"),
        assertion("medication_status", "active"),
        assertion("dose", "5 mg once daily"),
        assertion("dose", "5 mg twice daily", status="reported"),
    ])
    assert len(different_schedule["discrepancies"]) == 1
    assert different_schedule["discrepancies"][0]["field"] == "dose"

def test_structured_discontinuation_is_a_reviewable_treatment_change_not_a_status_update():
    import json
    event = SimpleNamespace(
        id="event-discontinued",
        event_type="daily_care_entry",
        title="Daily Care entry",
        description=json.dumps({"original_capture": {"medications": [{
            "medication_name": "Example medicine",
            "status": "discontinued",
            "note": "Hospital discharge paperwork reportedly said to stop it.",
        }]}}),
        occurred_at=datetime.now(timezone.utc),
        recorded_at=datetime.now(timezone.utc),
        evidence_ids=["evidence-discharge-1"],
        created_by_caregiver_id="caregiver-1",
        occurred_at_precision="day",
    )
    result = assess_medication_continuity([], [event])
    assert result["counts"]["reported_treatment_changes"] == 1
    change = result["reported_treatment_changes"][0]
    assert change["reported_status"] == "discontinued"
    assert change["requires_confirmation"] is True
    assert result["medications"] == []
