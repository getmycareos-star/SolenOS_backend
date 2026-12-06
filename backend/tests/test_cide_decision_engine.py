from datetime import datetime, timezone
from types import SimpleNamespace

from app.services.cide_decision_engine import (
    detect_emergency_phrases,
    _change_candidate,
    _situation_candidate,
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
