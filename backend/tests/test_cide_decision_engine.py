from types import SimpleNamespace

from app.services.cide_decision_engine import (
    _apply_decision_memory,
    _candidate_for_findings,
    _decision_memory_summary,
    detect_emergency_signals,
)


def _situation(state="active", situation_type="unknown"):
    return SimpleNamespace(
        id="situation-1", title="Mobility change", state=state,
        situation_type=situation_type, signal_ids=["event-1"],
        context=[], alternative_interpretations=[], change_ids=[], pattern_ids=[],
    )


def _empty():
    return [], [], [], [], []


def test_sudden_confusion_is_an_emergency_safety_signal():
    signals = detect_emergency_signals("She became suddenly confused this morning.")
    assert [item["code"] for item in signals] == ["sudden_confusion"]


def test_new_one_sided_weakness_is_an_emergency_safety_signal():
    signals = detect_emergency_signals("There is new weakness on the left side.")
    assert "one_sided_weakness" in {item["code"] for item in signals}


def test_breathing_difficulty_is_detected_without_a_baseline():
    signals = detect_emergency_signals("He is having difficulty breathing.")
    assert "breathing_difficulty" in {item["code"] for item in signals}


def test_negated_breathing_difficulty_is_not_an_emergency_match():
    assert detect_emergency_signals("There is no difficulty breathing.") == []


def test_not_breathing_remains_an_emergency_match():
    signals = detect_emergency_signals("The person is not breathing.")
    assert "breathing_absent" in {item["code"] for item in signals}


def test_negated_confusion_and_weakness_are_not_emergency_matches():
    assert detect_emergency_signals("No new confusion and no weakness on one side.") == []


def test_non_emergency_observation_is_not_escalated():
    assert detect_emergency_signals("Appetite was lower at breakfast.") == []


def test_worsening_situation_routes_to_professional_attention():
    candidate = _candidate_for_findings(
        "person-1", "situation:mobility", "Mobility change",
        _situation("worsening", "decline_trajectory"),
        [], [], [], [], [], [],
    )
    assert candidate["classification"] == "prompt_professional_attention"
    assert candidate["urgency"] == "prompt"


def test_improving_situation_requires_a_supporting_significance_assessment():
    assessment = SimpleNamespace(
        id="assessment-1", verdict="meaningful_candidate", evidence_status="reported",
        evidence_confidence=0.8, attention_candidate=False, follow_up_candidate=True,
        dimensions=[], explanation="Repeated reports indicate possible improvement.",
        algorithm_version="significance.v1", evidence_fingerprint="fingerprint-1",
        source_snapshot={}, possible_context=[],
    )
    candidate = _candidate_for_findings(
        "person-1", "situation:mobility", "Mobility change",
        _situation("improving", "recovery_trajectory"),
        [], [], [assessment], [], [], [],
    )
    assert candidate["classification"] == "positive_change"
    assert "do not declare recovery" in candidate["rationale"]


def test_meaningful_change_only_escalates_when_existing_attention_threshold_is_met():
    assessment = SimpleNamespace(
        id="assessment-2", verdict="meaningful_candidate", evidence_status="reported",
        evidence_confidence=0.8, attention_candidate=True, follow_up_candidate=True,
        dimensions=[], explanation="Repeated mobility changes.",
        algorithm_version="significance.v1", evidence_fingerprint="fingerprint-2",
        source_snapshot={}, possible_context=[],
    )
    candidate = _candidate_for_findings(
        "person-1", "change:mobility:person-1", "Mobility change",
        None, [], [], [assessment], [], [], [],
    )
    assert candidate["classification"] == "prompt_professional_attention"
    assert candidate["urgency"] == "prompt"


def test_meaningful_change_below_attention_threshold_is_not_over_escalated():
    assessment = SimpleNamespace(
        id="assessment-3", verdict="meaningful_candidate", evidence_status="reported",
        evidence_confidence=0.7, attention_candidate=False, follow_up_candidate=True,
        dimensions=[], explanation="A change candidate is present.",
        algorithm_version="significance.v1", evidence_fingerprint="fingerprint-3",
        source_snapshot={}, possible_context=[],
    )
    candidate = _candidate_for_findings(
        "person-1", "change:mobility:person-1", "Mobility change",
        None, [], [], [assessment], [], [], [],
    )
    assert candidate["classification"] == "continue_monitoring"
    assert candidate["urgency"] == "routine"


def test_missing_evidence_routes_to_clarification():
    change = SimpleNamespace(
        id="change-1", subject_type="appetite", subject_id="person-1",
        evidence_ids=["event-1"], change_type="increase", previous_state=None,
        current_state="reduced", explanation="Reduced appetite",
        baseline_id=None, baseline_coverage_status="unknown",
        current_coverage_status="unknown", baseline_coverage_fraction=None,
        current_coverage_fraction=None, comparison_window_start=None,
        comparison_window_end=None, persistence_days=None, is_persistent=None,
    )
    candidate = _candidate_for_findings(
        "person-1", "change:appetite:person-1", "Reduced appetite",
        None, [change], [], [], [], [], [],
    )
    assert candidate["classification"] == "clarification_required"


def test_conflict_is_not_collapsed_into_a_single_claim():
    change = SimpleNamespace(
        id="change-1", subject_type="mobility", subject_id="person-1",
        evidence_ids=["event-1"], change_type="increase", previous_state="independent",
        current_state="assisted", explanation="Mobility change",
        baseline_id="baseline-1", baseline_coverage_status="covered",
        current_coverage_status="covered", baseline_coverage_fraction=1.0,
        current_coverage_fraction=1.0, comparison_window_start=None,
        comparison_window_end=None, persistence_days=7, is_persistent=True,
    )
    conflict = SimpleNamespace(
        id="conflict-1", subject_type="mobility", subject_id="person-1",
        evidence_ids=["event-1"], field="walking", description="Caregivers disagree",
        resolution_status="unresolved",
    )
    candidate = _candidate_for_findings(
        "person-1", "change:mobility:person-1", "Mobility change",
        None, [change], [], [], [conflict], [], [],
    )
    assert candidate["classification"] == "conflicting_evidence"
    assert candidate["conflicting_information"][0]["id"] == "conflict-1"


def test_decision_memory_preserves_caregiver_report_without_claiming_causation():
    from datetime import datetime, timezone

    previous = SimpleNamespace(
        id="decision-previous",
        classification="prompt_professional_attention",
        decided_at=datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc),
    )
    outcome = SimpleNamespace(
        id="outcome-1",
        decision_id="decision-previous",
        event_type="outcome_observed",
        outcome_status="improved",
        description="Caregiver reports the person is walking more independently.",
        observed_at=datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc),
        created_at=datetime(2026, 12, 5, 12, 5, tzinfo=timezone.utc),
        evidence_ids=["event-2"],
        source_event_id="event-2",
    )

    memory = _decision_memory_summary(previous, [outcome])

    assert memory["follow_up_status"] == "caregiver_reported_improvement"
    assert memory["outcome_events"][0]["decision_id"] == "decision-previous"
    assert "does not prove recovery or causation" in memory["follow_up_summary"]
    assert "does not establish causation" in memory["interpretation_boundary"]


def test_decision_memory_marks_professional_contact_as_caregiver_reported():
    from datetime import datetime, timezone

    previous = SimpleNamespace(
        id="decision-previous",
        classification="prompt_professional_attention",
        decided_at=datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc),
    )
    outcome = SimpleNamespace(
        id="outcome-2",
        decision_id="decision-previous",
        event_type="professional_contacted",
        outcome_status="completed",
        description="Caregiver reports contacting the clinician.",
        observed_at=datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc),
        created_at=datetime(2026, 12, 5, 12, 5, tzinfo=timezone.utc),
        evidence_ids=[],
        source_event_id=None,
    )

    memory = _decision_memory_summary(previous, [outcome])

    assert memory["follow_up_status"] == "professional_contact_reported"
    assert "advice has not yet been recorded" in memory["follow_up_summary"]


def _decision_memory(status, summary="Caregiver-reported follow-up update."):
    return {
        "previous_decision_id": "decision-previous",
        "previous_classification": "prompt_professional_attention",
        "previous_decided_at": None,
        "follow_up_status": status,
        "follow_up_summary": summary,
        "outcome_events": [],
        "interpretation_boundary": "Caregiver-reported follow-up is not independent verification and does not establish causation.",
    }


def _decision_candidate(classification):
    return {
        "classification": classification,
        "urgency": "routine",
        "severity": "normal",
        "escalation_reason": None,
        "rationale": "Existing rationale.",
        "recommended_action": "Review the saved care information.",
        "source_snapshot": {},
        "known_information": [],
        "contextual_factors": [],
    }


def test_caregiver_reported_worsening_escalates_a_non_emergency_decision():
    candidate = _decision_candidate("continue_monitoring")
    _apply_decision_memory(candidate, _decision_memory("caregiver_reported_worsening"))
    assert candidate["classification"] == "prompt_professional_attention"
    assert candidate["urgency"] == "prompt"
    assert "Contact the person's healthcare professional promptly" in candidate["recommended_action"]


def test_caregiver_reported_improvement_does_not_downgrade_professional_review():
    candidate = _decision_candidate("prompt_professional_attention")
    _apply_decision_memory(candidate, _decision_memory("caregiver_reported_improvement"))
    assert candidate["classification"] == "prompt_professional_attention"
    assert "Keep the planned professional review" in candidate["recommended_action"]


def test_caregiver_reported_improvement_does_not_hide_emergency_guidance():
    candidate = _decision_candidate("immediate_safety_concern")
    candidate["recommended_action"] = "Contact emergency medical services immediately."
    _apply_decision_memory(candidate, _decision_memory("caregiver_reported_improvement"))
    assert candidate["classification"] == "immediate_safety_concern"
    assert "Contact emergency medical services immediately" in candidate["recommended_action"]
    assert "does not replace emergency assessment" in candidate["recommended_action"]


def test_context_classifier_recognizes_care_context_categories():
    from app.services.cide_contextual_evidence import classify_context_categories

    assert classify_context_categories("Medication dose changed") == ["medication"]
    assert classify_context_categories("Hospital discharge and clinic appointment") == ["illness", "appointment"]
    assert classify_context_categories("Moved to a new room after a routine change") == ["environment"]


def test_context_selection_is_time_bounded_and_excludes_the_finding_source():
    from datetime import datetime, timezone
    from app.services.cide_contextual_evidence import select_cide_context_for_findings

    change = SimpleNamespace(
        comparison_window_start=datetime(2026, 11, 20, tzinfo=timezone.utc),
        comparison_window_end=datetime(2026, 11, 27, tzinfo=timezone.utc),
        created_at=datetime(2026, 11, 27, tzinfo=timezone.utc),
        evidence_ids=["event-own"],
    )
    records = [
        {
            "source_type": "care_event", "source_id": "med-1",
            "categories": ["medication"], "description": "Dose changed.",
            "event_time": datetime(2026, 11, 25, tzinfo=timezone.utc),
            "recorded_at": datetime(2026, 11, 25, tzinfo=timezone.utc),
            "source_status": "active", "epistemic_state": None,
        },
        {
            "source_type": "care_event", "source_id": "event-own",
            "categories": ["illness"], "description": "The finding itself.",
            "event_time": datetime(2026, 11, 25, tzinfo=timezone.utc),
            "recorded_at": datetime(2026, 11, 25, tzinfo=timezone.utc),
            "source_status": "active", "epistemic_state": None,
        },
        {
            "source_type": "care_assertion", "source_id": "old-1",
            "categories": ["appointment"], "description": "Old appointment.",
            "event_time": datetime(2026, 9, 1, tzinfo=timezone.utc),
            "recorded_at": datetime(2026, 9, 1, tzinfo=timezone.utc),
            "source_status": "active", "epistemic_state": "reported",
        },
    ]

    selected = select_cide_context_for_findings(
        records, [change], None, datetime(2026, 11, 27, tzinfo=timezone.utc),
    )

    assert [row["source_id"] for row in selected] == ["med-1"]
    assert selected[0]["relationship"] == "temporal_proximity_only"
    assert "No causal relationship is inferred" in selected[0]["interpretation"]
    assert "does not show that it caused the change" in selected[0]["summary"]
