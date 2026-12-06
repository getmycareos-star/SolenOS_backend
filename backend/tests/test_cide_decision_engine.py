from datetime import datetime, timezone
from types import SimpleNamespace

from app.services.cide_decision_engine import (
    detect_emergency_phrases,
    _change_candidate,
    _situation_candidate,
    _contradiction_candidate,
    _information_gap_candidate,
    _open_question_candidate,
    _deduplicate_emergency_candidates,
)


def test_emergency_phrase_screen_detects_current_explicit_red_flags():
    assert "new one-sided weakness" in detect_emergency_phrases(
        "Caregiver reports new one-sided weakness that started suddenly."
    )
    assert "difficulty breathing" in detect_emergency_phrases(
        "The person is having difficulty breathing."
    )
    assert "sudden confusion" in detect_emergency_phrases(
        "They became suddenly confused this morning."
    )


def test_emergency_phrase_screen_does_not_treat_negated_or_historical_text_as_current():
    assert detect_emergency_phrases("No difficulty breathing today.") == []
    assert detect_emergency_phrases("History of one-sided weakness years ago.") == []
    assert detect_emergency_phrases("Watch for signs of sudden confusion.") == []
    assert detect_emergency_phrases("The person is no longer having difficulty breathing.") == []
    assert detect_emergency_phrases("If the person develops sudden confusion, call for help.") == []


def test_situation_improvement_and_deterioration_are_independent_decisions():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    improving = SimpleNamespace(
        state="improving", situation_type="recovery_trajectory", signal_ids=["s1"],
        change_ids=["c1"], pattern_ids=[], id="sit-1", person_id="person-1",
        title="Walking is improving", description="More independent walking reported.",
        explanation=None, temporal_start=now, temporal_end=now, alternative_interpretations=[],
        confidence=0.7, context=[],
    )
    worsening = SimpleNamespace(
        state="worsening", situation_type="decline_trajectory", signal_ids=["s2"],
        change_ids=["c2"], pattern_ids=[], id="sit-2", person_id="person-1",
        title="Confusion is worsening", description="More frequent confusion reported.",
        explanation=None, temporal_start=now, temporal_end=now, alternative_interpretations=[],
        confidence=0.6, context=[],
    )
    positive = _situation_candidate(improving, now)
    concern = _situation_candidate(worsening, now)
    assert positive["classification"] == "positive_change"
    assert concern["classification"] == "prompt_professional_attention"
    assert positive["decision_scope_key"] != concern["decision_scope_key"]


def test_insufficient_baseline_does_not_become_a_deterioration_claim():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    class DB:
        def get(self, *_args):
            return None
    change = SimpleNamespace(
        significance_verdict="meaningful_candidate", change_type="increase",
        change_direction="increasing", confirmation_status="detected",
        baseline_id=None, current_coverage_status="unknown", previous_state=None, current_state="more difficulty",
        persistence_days=None, is_persistent=None, evidence_ids=["e1"],
        subject_type="mobility", subject_id="person-1", id="change-1",
        person_id="person-1", explanation="More difficulty was reported.",
        attention_candidate=True, follow_up_candidate=True, confidence=0.5,
        comparison_window_start=None, comparison_window_end=now, created_at=now,
    )
    candidate = _change_candidate(DB(), change, now)
    assert candidate["classification"] == "clarification_required"
    assert candidate["urgency"] == "unknown"
    assert "not established" in candidate["missing_information"][0]


def test_unresolved_contradiction_becomes_conflicting_evidence_not_a_guessed_resolution():
    item = SimpleNamespace(
        id="conflict-1", person_id="person-1", resolution_status="unresolved",
        evidence_ids=["e1", "e2"], event_id="event-1", subject_type="mobility",
        subject_id="person-1", field="walking_assistance",
        description="Two caregivers reported different assistance needs.",
        resolution_notes=None, unresolved_remainder=None, effective_from=None,
        effective_to=None, source_assertion_ids=["a1", "a2"],
    )
    candidate = _contradiction_candidate(item)
    assert candidate["classification"] == "conflicting_evidence"
    assert candidate["evidence_ids"] == ["e1", "e2"]
    assert "keep both reports visible" in candidate["recommended_action"].lower()
    assert _contradiction_candidate(SimpleNamespace(**{**item.__dict__, "resolution_status": "resolved"})) is None


def test_open_information_gap_and_question_are_clarification_candidates():
    gap = SimpleNamespace(
        id="gap-1", person_id="person-1", lifecycle_status="open",
        epistemic_state="unknown", gap_reason="not_provided", priority="high",
        evidence_ids=[], subject_type="nutrition", subject_id="person-1",
        field="appetite_frequency", description="How often has appetite been reduced?",
        expected_by=None, context=[], created_at=None,
    )
    question = SimpleNamespace(
        id="question-1", person_id="person-1", status="open", answered_at=None,
        evidence_ids=["e1"], subject_type="nutrition", subject_id="person-1",
        question="Has the reduced appetite happened more than once?",
        necessity="necessary", priority="medium", intended_answerer_role="caregiver",
        intended_answerer_label=None, asked_at=None,
    )
    gap_candidate = _information_gap_candidate(gap)
    question_candidate = _open_question_candidate(question)
    assert gap_candidate["classification"] == "clarification_required"
    assert question_candidate["classification"] == "clarification_required"
    assert "leave it unanswered" in gap_candidate["recommended_action"].lower()
    assert "leave it open" in question_candidate["recommended_action"].lower()
    low_priority_gap = SimpleNamespace(**{**gap.__dict__, "priority": "low"})
    assert _information_gap_candidate(low_priority_gap) is None


def test_linked_emergency_sources_are_merged_into_one_decision_thread():
    candidates = [
        {
            "person_id": "person-1", "source_id": "observation-1",
            "evidence_ids": ["evidence-1"], "source_event_ids": [],
            "source_snapshot": {
                "source_type": "evidence_observation", "source_id": "observation-1",
                "matched_safety_phrases": ["difficulty breathing"],
                "occurred_at": None, "recorded_at": "2026-12-06T10:00:00+00:00",
            },
        },
        {
            "person_id": "person-1", "source_id": "event-1",
            "evidence_ids": ["evidence-1"], "source_event_ids": ["event-1"],
            "source_snapshot": {
                "source_type": "care_event", "source_id": "event-1",
                "matched_safety_phrases": ["difficulty breathing"],
                "occurred_at": None, "recorded_at": "2026-12-06T10:00:00+00:00",
            },
        },
    ]
    merged = _deduplicate_emergency_candidates(candidates)
    assert len(merged) == 1
    assert merged[0]["classification"] == "immediate_safety_concern"
    assert merged[0]["evidence_ids"] == ["evidence-1"]
    assert merged[0]["source_event_ids"] == ["event-1"]
    assert len(merged[0]["source_snapshot"]["source_records"]) == 2


def test_rejected_change_is_not_reissued_and_inconclusive_change_requires_clarification():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    class DB:
        def get(self, *_args):
            return None
    change = SimpleNamespace(
        significance_verdict="meaningful_candidate", change_type="increase",
        change_direction="increasing", confirmation_status="rejected",
        baseline_id=None, current_coverage_status="unknown",
        previous_state="usual mobility", current_state="more difficulty",
        persistence_days=None, is_persistent=None, evidence_ids=["e1"],
        subject_type="mobility", subject_id="person-1", id="change-review-1",
        person_id="person-1", explanation="More difficulty was reported.",
        attention_candidate=False, follow_up_candidate=False, confidence=0.5,
        comparison_window_start=None, comparison_window_end=now, created_at=now,
    )
    assert _change_candidate(DB(), change, now) is None
    change.confirmation_status = "inconclusive"
    candidate = _change_candidate(DB(), change, now)
    assert candidate["classification"] == "clarification_required"
    assert candidate["urgency"] == "unknown"
