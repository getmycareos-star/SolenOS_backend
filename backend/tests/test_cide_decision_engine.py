from datetime import datetime, timezone

from app.models.care import Evidence
from app.models.care_continuity import CareAssertion, EvidenceReviewRecord
from types import SimpleNamespace

from sqlalchemy import Column, DateTime, JSON, MetaData, String, Table, create_engine, insert
from sqlalchemy.orm import Session

import app.services.cide_decision_engine as cide_engine

from app.services.cide_decision_engine import (
    detect_emergency_phrases,
    _change_candidate,
    _load_source_record_lookup,
    _source_record_snapshots,
    _situation_candidate,
    _contradiction_candidate,
    _information_gap_candidate,
    _open_question_candidate,
    _deduplicate_emergency_candidates,
    _decision_instance_fingerprint,
    _functional_independence_candidates,
    _functional_stale_decision_candidates,
    screen_cide_emergency_safety,
)



def test_cide_decision_lifecycle_projection_preserves_partial_resolution_and_reopening():
    from app.services.cide_decision_engine import project_cide_decision_lifecycle

    outcomes = [
        {
            "id": "outcome-1", "cide_event_type": "decision_partially_resolved",
            "outcome_status": "partially_resolved", "description": "One part is addressed.",
            "created_at": datetime(2026, 12, 8, 10, tzinfo=timezone.utc),
            "observed_at": datetime(2026, 12, 8, 9, tzinfo=timezone.utc),
            "evidence_ids": ["evidence-1"], "source_event_ids": [],
        },
        {
            "id": "outcome-2", "cide_event_type": "decision_resolved",
            "outcome_status": "resolved", "description": "The remaining concern was reviewed.",
            "created_at": datetime(2026, 12, 8, 11, tzinfo=timezone.utc),
            "observed_at": datetime(2026, 12, 8, 10, tzinfo=timezone.utc),
            "evidence_ids": ["evidence-2"], "source_event_ids": [],
        },
        {
            "id": "outcome-3", "cide_event_type": "decision_reopened",
            "outcome_status": "reopened", "description": "A new report needs review.",
            "created_at": datetime(2026, 12, 8, 12, tzinfo=timezone.utc),
            "observed_at": datetime(2026, 12, 8, 12, tzinfo=timezone.utc),
            "evidence_ids": ["evidence-3"], "source_event_ids": [],
        },
    ]

    projected = project_cide_decision_lifecycle(outcomes)
    assert projected["status"] == "reopened"
    assert [item["to"] for item in projected["history"]] == [
        "partially_resolved", "resolved", "reopened",
    ]
    assert [item["from"] for item in projected["history"]] == [
        "open", "partially_resolved", "resolved",
    ]
    assert projected["is_caregiver_recorded"] is True
    assert projected["clinical_resolution_established"] is False



def test_cide_lifecycle_resets_for_a_new_superseding_decision_but_keeps_prior_history():
    from app.services.cide_decision_engine import project_cide_decision_lifecycle

    outcomes = [
        {
            "id": "old-resolution", "decision_id": "decision-old",
            "cide_event_type": "decision_resolved", "outcome_status": "resolved",
            "description": "Earlier concern was addressed.",
            "created_at": datetime(2026, 12, 8, 10, tzinfo=timezone.utc),
            "observed_at": None, "evidence_ids": ["evidence-old"],
            "source_event_ids": [],
        },
    ]
    historical = project_cide_decision_lifecycle(
        outcomes, current_decision_id="decision-old",
    )
    current = project_cide_decision_lifecycle(
        outcomes, current_decision_id="decision-new",
    )
    assert historical["status"] == "resolved"
    assert len(historical["history"]) == 1
    assert current["status"] == "open"
    assert current["history"] == []



def test_cide_decision_lifecycle_projection_does_not_treat_action_completion_as_resolution():
    from app.services.cide_decision_engine import project_cide_decision_lifecycle

    projected = project_cide_decision_lifecycle([{
        "id": "outcome-action", "cide_event_type": "action_taken",
        "outcome_status": "completed", "description": "A planned action was completed.",
        "created_at": datetime(2026, 12, 8, 10, tzinfo=timezone.utc),
        "observed_at": None, "evidence_ids": [], "source_event_ids": [],
    }])
    assert projected["status"] == "open"
    assert projected["history"] == []
    assert projected["clinical_resolution_established"] is False



def test_cide_outcome_evidence_must_remain_eligible_after_decision_creation():
    from app.api.change import _cide_ineligible_outcome_evidence_ids

    lookup = {
        "eligible": {"eligible": True},
        "retired": {"eligible": False, "retired": True},
        "review_blocked": {"eligible": False, "review_blocked": True},
        "inference_blocked": {"eligible": False, "epistemic_blocked": True},
    }
    assert _cide_ineligible_outcome_evidence_ids(
        ["eligible", "retired", "review_blocked", "inference_blocked"], lookup,
    ) == ["inference_blocked", "retired", "review_blocked"]
    assert _cide_ineligible_outcome_evidence_ids(["missing"], lookup) == ["missing"]


def test_cide_lifecycle_transition_state_machine_rejects_duplicate_close_and_reopen():
    from app.api.change import _cide_lifecycle_transition_error

    assert _cide_lifecycle_transition_error("open", "decision_partially_resolved") is None
    assert _cide_lifecycle_transition_error("partially_resolved", "decision_resolved") is None
    assert _cide_lifecycle_transition_error("resolved", "decision_reopened") is None
    assert _cide_lifecycle_transition_error("resolved", "decision_resolved") is not None
    assert _cide_lifecycle_transition_error("open", "decision_reopened") is not None
    assert _cide_lifecycle_transition_error("reopened", "decision_reopened") is not None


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


def test_cide_source_lookup_excludes_latest_adverse_or_ambiguous_evidence_reviews():
    now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    evidence_rows = [
        SimpleNamespace(
            id=f"evidence-{name}", evidence_status="accepted", source_type="caregiver_report",
            evidence_kind="caregiver_note", epistemic_status="reported", source_text=f"Source {name}",
            reported_by_label="Family caregiver", original_author=None, occurred_at=now,
            reported_at=now, collected_at=now, uploaded_at=now,
            occurred_at_precision="exact", time_provenance="reported",
            source_span_start=None, source_span_end=None,
        )
        for name in ("contested", "insufficient", "ambiguous", "limited")
    ]
    evidence_rows.append(SimpleNamespace(
        **{
            **evidence_rows[0].__dict__,
            "id": "evidence-epistemic-withdrawn",
            "evidence_status": None,
            "epistemic_status": "withdrawn",
        }
    ))
    evidence_rows.append(SimpleNamespace(
        **{
            **evidence_rows[0].__dict__,
            "id": "evidence-inferred",
            "evidence_status": "active",
            "epistemic_status": "inferred",
        }
    ))
    review_rows = [
        SimpleNamespace(
            evidence_id="evidence-contested", review_type="reliability",
            outcome="contested", created_at=now,
        ),
        SimpleNamespace(
            evidence_id="evidence-insufficient", review_type="quality",
            outcome="insufficient", created_at=now,
        ),
        SimpleNamespace(
            evidence_id="evidence-ambiguous", review_type="reliability",
            outcome="supported", created_at=now,
        ),
        SimpleNamespace(
            evidence_id="evidence-ambiguous", review_type="reliability",
            outcome="contested", created_at=now,
        ),
        SimpleNamespace(
            evidence_id="evidence-limited", review_type="quality",
            outcome="limited", created_at=now,
        ),
    ]

    class Query:
        def __init__(self, rows):
            self.rows = rows
        def filter(self, *args):
            return self
        def limit(self, *args):
            return self
        def order_by(self, *args):
            return self
        def all(self):
            return list(self.rows)

    ai_assertion = SimpleNamespace(
        id="assertion-ai-inference",
        assertion_status="accepted",
        epistemic_state="inferred",
        source_context={"kind": "persons_voice", "source_kind": "ai_interpretation"},
        field="persons_voice.personal_preferences",
        assertion_kind="current_state",
        source_text="An AI interpretation that must not become evidence.",
        asserted_value="A possible preference.",
        source_label="SolenOS AI",
        observed_at=now,
        recorded_at=now,
        event_time_text=None,
    )

    uncertain_assertion = SimpleNamespace(
        id="assertion-uncertain",
        assertion_status="accepted",
        epistemic_state="uncertain",
        source_context={},
        field="care_observation",
        assertion_kind="time_bound_observation",
        source_text="An uncertain caregiver report.",
        asserted_value="Possibly fell.",
        source_label="Caregiver",
        observed_at=now,
        recorded_at=now,
        event_time_text=None,
    )

    class DB:
        def query(self, model):
            if model is Evidence:
                return Query(evidence_rows)
            if model is EvidenceReviewRecord:
                return Query(review_rows)
            if model is CareAssertion:
                return Query([ai_assertion, uncertain_assertion])
            return Query([])

    lookup = _load_source_record_lookup(
        DB(), "person-1", [row.id for row in evidence_rows] + [ai_assertion.id, uncertain_assertion.id]
    )
    for source_id in (
        "evidence-contested", "evidence-insufficient", "evidence-ambiguous",
    ):
        assert lookup[source_id]["eligible"] is False
        assert lookup[source_id]["review_blocked"] is True
    assert lookup["evidence-limited"]["eligible"] is True
    assert lookup["evidence-limited"]["review_blocked"] is False
    assert lookup["evidence-limited"]["latest_source_reviews"]["quality"]["outcome"] == "limited"
    assert lookup["evidence-contested"]["latest_source_reviews"]["reliability"]["outcome"] == "contested"
    assert lookup["evidence-ambiguous"]["latest_source_reviews"]["reliability"]["status"] == "ambiguous_latest_review"
    assert lookup["evidence-epistemic-withdrawn"]["retired"] is True
    assert lookup["evidence-inferred"]["eligible"] is False
    assert lookup["evidence-inferred"]["epistemic_blocked"] is True
    assert lookup["assertion-ai-inference"]["eligible"] is False
    assert lookup["assertion-ai-inference"]["epistemic_blocked"] is True
    assert lookup["assertion-uncertain"]["eligible"] is False
    assert lookup["assertion-uncertain"]["epistemic_blocked"] is True

    records, eligible, retired, unresolved, truncated = _source_record_snapshots(
        [row.id for row in evidence_rows] + [ai_assertion.id], lookup
    )
    assert eligible == ["evidence-limited"]
    assert retired == ["evidence-epistemic-withdrawn"]
    assert unresolved == ["assertion-ai-inference", "evidence-inferred"]
    assert truncated is False
    assert {
        row["source_id"] for row in records if row.get("review_blocked")
    } == {
        "evidence-contested", "evidence-insufficient", "evidence-ambiguous",
    }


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


def test_decision_instance_fingerprint_is_idempotent_but_allows_recurrence():
    content = "same-decision-content"
    first = _decision_instance_fingerprint(content, None)
    repeated_first = _decision_instance_fingerprint(content, None)
    recurrence_after_b = _decision_instance_fingerprint(content, "decision-b")
    repeated_recurrence = _decision_instance_fingerprint(content, "decision-b")
    recurrence_after_c = _decision_instance_fingerprint(content, "decision-c")
    assert first == repeated_first
    assert recurrence_after_b == repeated_recurrence
    assert recurrence_after_b != first
    assert recurrence_after_b != recurrence_after_c


def test_change_decision_carries_same_person_supporting_source_and_requires_usable_baseline():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    baseline = SimpleNamespace(
        confidence="high", coverage_status="covered",
        history_completeness="complete", documentation_bias_flag=False,
        is_active=True, is_stable=True, superseded_by_baseline_id=None,
    )
    change = SimpleNamespace(
        significance_verdict="meaningful_candidate", change_type="increase",
        change_direction="increasing", confirmation_status="confirmed",
        baseline_id="baseline-1", current_coverage_status="covered",
        previous_state="usually walks independently", current_state="needs help more often",
        persistence_days=14, is_persistent=True, evidence_ids=["e1"],
        subject_type="mobility", subject_id="person-1", id="change-supported-1",
        person_id="person-1", explanation="Walking assistance was needed more often over two weeks.",
        attention_candidate=True, follow_up_candidate=True, confidence=0.82,
        comparison_window_start=now, comparison_window_end=now, created_at=now,
    )
    source_lookup = {
        "e1": {
            "record_type": "evidence", "source_id": "e1", "eligible": True,
            "retired": False, "source_excerpt": "Caregiver reported increased walking assistance.",
            "reported_by": "Family caregiver", "occurred_at": now.isoformat(),
        }
    }
    candidate = _change_candidate(
        object(), change, now, {"baseline-1": baseline}, source_lookup,
    )
    assert candidate["classification"] == "prompt_professional_attention"
    assert candidate["evidence_ids"] == ["e1"]
    assert candidate["source_snapshot"]["evidence_records"][0]["source_excerpt"].startswith("Caregiver reported")
    assert candidate["baseline_comparison"]["baseline_history_completeness"] == "complete"


def test_situation_decision_includes_linked_change_evidence_and_does_not_claim_recovery():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    change = SimpleNamespace(
        id="change-1", evidence_ids=["e1"],
        explanation="More help was needed when walking.",
        previous_state="walks independently", current_state="needs assistance",
        created_at=now,
    )
    situation = SimpleNamespace(
        state="worsening", situation_type="decline_trajectory",
        signal_ids=["e1"], change_ids=["change-1"], pattern_ids=[],
        id="situation-1", person_id="person-1", title="Walking is becoming harder",
        description="Walking assistance has increased.", explanation=None,
        temporal_start=now, temporal_end=now, alternative_interpretations=[],
        confidence=0.7, context=[],
    )
    source_lookup = {
        "e1": {
            "record_type": "evidence", "source_id": "e1", "eligible": True,
            "retired": False, "source_excerpt": "Walking required more help.",
        }
    }
    from app.services.cide_decision_engine import _situation_candidate
    candidate = _situation_candidate(
        situation, now, {"change-1": change}, source_lookup,
    )
    assert candidate["classification"] == "prompt_professional_attention"
    assert candidate["evidence_ids"] == ["e1"]
    assert candidate["source_snapshot"]["supporting_changes"][0]["change_id"] == "change-1"
    assert candidate["source_snapshot"]["evidence_records"][0]["source_excerpt"] == "Walking required more help."


def test_situation_improvement_without_reliable_personal_baseline_requires_clarification():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    change = SimpleNamespace(
        id="change-no-baseline", evidence_ids=["e1"], baseline_id=None,
        explanation="Walking appeared easier in a recent report.",
        previous_state="needs assistance", current_state="walked more independently",
        created_at=now,
    )
    situation = SimpleNamespace(
        state="improving", situation_type="recovery_trajectory",
        signal_ids=["e1"], change_ids=["change-no-baseline"], pattern_ids=[],
        id="situation-no-baseline", person_id="person-1", title="Walking may be improving",
        description="One report describes easier walking.", explanation=None,
        temporal_start=now, temporal_end=now, alternative_interpretations=[],
        confidence=0.7, context=[],
    )
    source_lookup = {
        "e1": {
            "record_type": "evidence", "source_id": "e1", "eligible": True,
            "retired": False, "source_excerpt": "Walking appeared easier.",
        }
    }
    candidate = _situation_candidate(
        situation, now, {"change-no-baseline": change}, source_lookup, {},
    )
    assert candidate["classification"] == "clarification_required"
    assert candidate["urgency"] == "unknown"
    assert any("personal baseline" in item.lower() for item in candidate["missing_information"])


def test_deterioration_without_reliable_baseline_is_labelled_as_a_possible_pattern():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    change = SimpleNamespace(
        id="change-pattern-only", evidence_ids=["e1"], baseline_id=None,
        explanation="Walking difficulty was mentioned more than once.",
        previous_state=None, current_state="walking difficulty reported",
        created_at=now,
    )
    situation = SimpleNamespace(
        state="worsening", situation_type="decline_trajectory",
        signal_ids=["e1"], change_ids=["change-pattern-only"], pattern_ids=[],
        id="situation-pattern-only", person_id="person-1", title="Walking reports are increasing",
        description="Several reports mention walking difficulty.", explanation=None,
        temporal_start=now, temporal_end=now, alternative_interpretations=[],
        confidence=0.65, context=[],
    )
    source_lookup = {
        "e1": {
            "record_type": "evidence", "source_id": "e1", "eligible": True,
            "retired": False, "source_excerpt": "Walking difficulty was reported.",
        }
    }
    candidate = _situation_candidate(
        situation, now, {"change-pattern-only": change}, source_lookup, {},
    )
    assert candidate["classification"] == "emerging_pattern"
    assert candidate["urgency"] == "unknown"
    assert "cannot confirm deterioration" in candidate["recommended_action"].lower()



def _functional_intelligence(change, *, support_gap=None, evidence_ids=None):
    return {
        "person_id": "person-1",
        "truncated": False,
        "profiles": [{
            "activity": "bathing",
            "change": change,
            "observation_count": 3,
            "distinct_source_count": 2,
            "first_observed": "2026-11-01T09:00:00+00:00",
            "last_observed": "2026-12-05T09:00:00+00:00",
            "observations_compared": 3,
            "baseline": {
                "level": "independent",
                "label": "Independent",
                "basis": "earliest_explicit_observation",
            },
            "current": {
                "assistance_required": "partial_physical_assistance",
                "assistance_required_label": "Needs partial physical assistance",
                "demonstrated_ability": None,
                "demonstrated_ability_label": None,
                "assistance_received": "partial_physical_assistance",
                "observed_at": "2026-12-05T09:00:00+00:00",
                "evidence_ids": ["e3"],
            },
            "evidence_ids": evidence_ids or ["e1", "e2", "e3"],
            "potential_support_gap": support_gap,
            "review_flags": [{
                "type": "material_functional_change",
                "message": "A substantial increase in assistance is recorded.",
                "clinical_urgency": "not_assessed",
            }] if change == "increased_assistance" else [],
        }],
    }


def test_functional_cide_candidate_is_source_linked_and_advisory():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    candidates = _functional_independence_candidates(
        _functional_intelligence("increased_assistance"), now,
    )
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate["classification"] == "prompt_professional_attention"
    assert candidate["urgency"] == "prompt"
    assert candidate["source_type"] == "functional_independence"
    assert candidate["evidence_ids"] == ["e1", "e2", "e3"]
    assert candidate["decision_scope_key"] == "functional_independence:bathing"
    assert candidate["source_snapshot"]["baseline"]["provisional"] is True
    assert candidate["severity"] == "not_clinically_scored"
    assert "diagnosis" not in candidate["recommended_action"].lower()


def test_functional_cide_does_not_turn_missing_or_incomparable_evidence_into_decline():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    for status in (
        "unknown", "insufficient_history", "insufficient_structured_assistance_evidence",
        "not_comparable_measure_changed", "not_comparable_levels",
    ):
        assert _functional_independence_candidates(
            _functional_intelligence(status), now,
        ) == []


def test_functional_cide_handles_reduced_and_variable_assistance_differently():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    reduced = _functional_independence_candidates(
        _functional_intelligence("reduced_assistance"), now,
    )[0]
    variable = _functional_independence_candidates(
        _functional_intelligence("variable_assistance"), now,
    )[0]
    assert reduced["classification"] == "positive_change"
    assert "does not establish overall recovery" in reduced["decision_text"]
    assert variable["classification"] == "clarification_required"
    assert variable["urgency"] == "unknown"


def test_functional_cide_support_gap_is_a_clarification_not_an_assumption():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    candidate = _functional_independence_candidates(
        _functional_intelligence("unknown", support_gap="potential_support_gap"), now,
    )[0]
    assert candidate["classification"] == "clarification_required"
    assert candidate["urgency"] == "unknown"
    assert "Do not assume support was unavailable" in candidate["recommended_action"]


def test_functional_cide_requires_source_evidence_ids():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    assert _functional_independence_candidates(
        _functional_intelligence("increased_assistance", evidence_ids=[]), now,
    ) == []

def test_incomplete_emergency_scan_is_never_reported_as_clear(monkeypatch):
    class FakeSession:
        info = {}

    monkeypatch.setattr(
        cide_engine, "_collect_emergency_candidates",
        lambda _db, _person_id, _now: ([], True),
    )
    monkeypatch.setattr(
        cide_engine, "_persist_candidates",
        lambda _db, _candidates, _now: ([], []),
    )

    result = screen_cide_emergency_safety(
        FakeSession(), "person-1",
        datetime(2026, 12, 6, tzinfo=timezone.utc),
    )

    assert result["status"] == "incomplete"
    assert result["source_scan_truncated"] is True
    assert "not a clear safety screen" in result["interpretation"].lower()
    assert result["automatic_actions_taken"] == []
    assert result["care_record_writes"] == 0




def test_functional_cide_records_repeated_no_change_as_bounded_continuity_not_reassurance():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    intelligence = _functional_intelligence("no_change_observed")
    intelligence["profiles"][0]["baseline"]["level"] = "partial_physical_assistance"
    intelligence["profiles"][0]["baseline"]["label"] = "Needs partial physical assistance"
    candidate = _functional_independence_candidates(intelligence, now)[0]
    assert candidate["classification"] == "continue_monitoring"
    assert candidate["urgency"] == "routine"
    assert "does not prove" in candidate["recommended_action"]


def test_functional_cide_supersedes_prior_decision_when_source_is_no_longer_eligible():
    engine = create_engine("sqlite://")
    metadata = MetaData()
    decisions = Table(
        "care_decisions", metadata,
        Column("id", String, primary_key=True),
        Column("person_id", String, nullable=False),
        Column("decision_scope_key", String),
        Column("decision_engine_version", String),
        Column("decision_status", String),
        Column("source_snapshot", JSON),
        Column("evidence_ids", JSON),
        Column("supersedes_decision_id", String),
    )
    metadata.create_all(engine)
    with Session(engine) as db:
        db.execute(insert(decisions), {
            "id": "old-functional-decision",
            "person_id": "person-1",
            "decision_scope_key": "functional_independence:bathing",
            "decision_engine_version": "cide.deterministic.v1",
            "decision_status": "recorded",
            "source_snapshot": {
                "source_type": "functional_independence",
                "activity": "bathing",
            },
            "evidence_ids": ["withdrawn-evidence"],
            "supersedes_decision_id": None,
        })
        db.commit()

        stale = _functional_stale_decision_candidates(
            db, "person-1", [],
            datetime(2026, 12, 6, tzinfo=timezone.utc),
            source_scan_truncated=False,
        )
        assert len(stale) == 1
        assert stale[0]["decision_scope_key"] == "functional_independence:bathing"
        assert stale[0]["classification"] == "clarification_required"
        assert stale[0]["urgency"] == "unknown"
        assert stale[0]["evidence_ids"] == []
        assert stale[0]["source_snapshot"]["prior_evidence_ids_for_audit_only"] == ["withdrawn-evidence"]
        assert "does not establish improvement or decline" in stale[0]["decision_text"]

        still_current = _functional_stale_decision_candidates(
            db, "person-1",
            [{
                "source_type": "functional_independence",
                "decision_scope_key": "functional_independence:bathing",
            }],
            datetime(2026, 12, 6, tzinfo=timezone.utc),
            source_scan_truncated=False,
        )
        assert still_current == []

        not_stale_when_truncated = _functional_stale_decision_candidates(
            db, "person-1", [],
            datetime(2026, 12, 6, tzinfo=timezone.utc),
            source_scan_truncated=True,
        )
        assert not_stale_when_truncated == []
    engine.dispose()



def test_functional_cide_keeps_help_received_separate_in_decision_evidence():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    intelligence = _functional_intelligence("increased_assistance")
    intelligence["profiles"][0]["latest_help_received"] = {
        "level": "partial_physical_assistance",
        "label": "Needs partial physical assistance",
        "observed_at": "2026-12-05T09:00:00+00:00",
        "evidence_id": "help-given-evidence",
        "observer_label": "Family caregiver",
        "same_observation_as_current_ability": False,
    }
    candidate = _functional_independence_candidates(intelligence, now)[0]
    assert candidate["source_snapshot"]["latest_help_received"]["evidence_id"] == "help-given-evidence"
    assert "Needs partial physical assistance" in candidate["known_information"]



def test_functional_same_time_disagreement_creates_clarification_not_a_decline_decision():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    intelligence = {
        "person_id": "person-1",
        "truncated": False,
        "profiles": [{
            "activity": "bathing",
            "change": "conflicting_reports",
            "current": None,
            "baseline": None,
            "potential_support_gap": None,
            "evidence_ids": ["evidence-a", "evidence-b"],
            "same_time_disagreements": [{
                "occurred_at": "2026-12-01T09:00:00+00:00",
                "measure": "assistance_required",
                "reported_levels": ["verbal_prompting", "substantial_assistance"],
                "evidence_ids": ["evidence-a", "evidence-b"],
            }],
        }],
    }
    candidates = _functional_independence_candidates(intelligence, now)
    assert len(candidates) == 1
    assert candidates[0]["classification"] == "clarification_required"
    assert candidates[0]["urgency"] == "unknown"
    assert candidates[0]["evidence_ids"] == ["evidence-a", "evidence-b"]
    assert "which account is correct" in candidates[0]["recommended_action"].lower()



def test_functional_independence_cide_scopes_help_needed_and_ability_separately():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    intelligence = {
        "person_id": "person-1",
        "truncated": False,
        "profiles": [{
            "activity": "bathing",
            "observation_count": 4,
            "distinct_source_count": 4,
            "first_observed": "2026-10-01T09:00:00+00:00",
            "last_observed": "2026-12-01T09:00:00+00:00",
            "potential_support_gap": None,
            "review_flags": [],
            "measure_profiles": {
                "assistance_required": {
                    "measure_label": "Help needed",
                    "change": "increased_assistance",
                    "baseline": {"level": "independent", "label": "Does it without help", "observed_at": "2026-10-01T09:00:00+00:00", "evidence_ids": ["baseline-evidence-only"]},
                    "current": {"level": "verbal_prompting", "label": "Needs reminders or spoken guidance", "observed_at": "2026-12-01T09:00:00+00:00", "evidence_ids": ["e2", "e3"]},
                    "observations_compared": 3,
                    "evidence_ids": ["e1", "e2", "e3"],
                    "same_time_disagreements": [],
                },
                "demonstrated_ability": {
                    "measure_label": "Ability shown",
                    "change": "increased_ability",
                    "baseline": {"level": "fully_dependent", "label": "Needs another person to do all the steps", "observed_at": "2026-10-01T09:00:00+00:00", "evidence_ids": ["e4"]},
                    "current": {"level": "independent_with_difficulty", "label": "Can do it alone, but with difficulty", "observed_at": "2026-12-01T09:00:00+00:00", "evidence_ids": ["e5", "e6"]},
                    "observations_compared": 3,
                    "evidence_ids": ["e4", "e5", "e6"],
                    "same_time_disagreements": [],
                },
                "assistance_received": {
                    "measure_label": "Help received",
                    "change": "increased_assistance",
                    "baseline": {"level": "independent", "evidence_ids": ["e7"]},
                    "current": {"level": "supervision", "evidence_ids": ["e8"]},
                    "evidence_ids": ["e7", "e8"],
                },
            },
        }],
    }
    candidates = _functional_independence_candidates(intelligence, now)
    assert len(candidates) == 2
    assert {item["decision_scope_key"] for item in candidates} == {
        "functional_independence:bathing:assistance_required",
        "functional_independence:bathing:demonstrated_ability",
    }
    assert all("assistance_received" not in item["decision_scope_key"] for item in candidates)
    assert "baseline-evidence-only" in next(item for item in candidates if item["source_snapshot"]["measure"] == "assistance_required")["evidence_ids"]
    assert {item["source_snapshot"]["measure"] for item in candidates} == {
        "assistance_required", "demonstrated_ability"
    }
    ability = next(item for item in candidates if item["source_snapshot"]["measure"] == "demonstrated_ability")
    assert ability["title"] == "Change reported in ability during bathing"


def test_functional_independence_cide_does_not_raise_prompt_urgency_for_single_large_change():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    intelligence = {
        "person_id": "person-1",
        "truncated": False,
        "profiles": [{
            "activity": "mobility",
            "change": "increased_assistance",
            "baseline": {"level": "independent", "label": "Does it without help"},
            "current": {"assistance_required": "fully_dependent", "assistance_required_label": "Needs another person to do all the steps"},
            "potential_support_gap": None,
            "observation_count": 2,
            "distinct_source_count": 2,
            "evidence_ids": ["e1", "e2"],
            "review_flags": [],
            "same_time_disagreements": [],
            "measure_profiles": {
                "assistance_required": {
                    "measure_label": "Help needed",
                    "change": "increased_assistance",
                    "baseline": {"level": "independent", "label": "Does it without help", "observed_at": "2026-12-01", "evidence_ids": ["e1"]},
                    "current": {"level": "fully_dependent", "label": "Needs another person to do all the steps", "observed_at": "2026-12-02", "evidence_ids": ["e2"]},
                    "observations_compared": 2,
                    "evidence_ids": ["e1", "e2"],
                    "same_time_disagreements": [],
                }
            },
        }],
    }
    candidates = _functional_independence_candidates(intelligence, now)
    assert len(candidates) == 1
    assert candidates[0]["urgency"] == "routine"
    assert candidates[0]["classification"] == "clarification_required"
    assert candidates[0]["escalation_reason"] is None



def test_functional_independence_cide_persists_bounded_measure_snapshot():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    evidence_ids = [f"e-{index}" for index in range(120)]
    occasions = [
        {"occasion_key": f"day-{index}", "occurred_at": f"2026-10-{(index % 28) + 1:02d}",
         "level": "independent", "levels": ["independent"], "evidence_ids": [evidence_ids[index]]}
        for index in range(120)
    ]
    intelligence = {
        "person_id": "person-1",
        "truncated": False,
        "profiles": [{
            "activity": "dressing",
            "observation_count": 120,
            "distinct_source_count": 120,
            "first_observed": "2026-10-01",
            "last_observed": "2026-12-01",
            "potential_support_gap": None,
            "review_flags": [],
            "measure_profiles": {
                "assistance_required": {
                    "measure_label": "Help needed",
                    "change": "increased_assistance",
                    "baseline": {"level": "independent", "label": "Does it without help", "observed_at": "2026-10-01", "evidence_ids": ["e-0"]},
                    "current": {"level": "verbal_prompting", "label": "Needs reminders or spoken guidance", "observed_at": "2026-12-01", "evidence_ids": ["e-119"]},
                    "observations_compared": 120,
                    "evidence_ids": evidence_ids,
                    "same_time_disagreements": [],
                    "occasion_count": 120,
                    "occasions_truncated": True,
                    "occasions": occasions[:25] + occasions[-25:],
                    "coverage": {"recorded_observation_days": 120, "span_days": 60},
                    "trend_assessment": {"persistence_established": False},
                }
            },
        }],
    }
    candidates = _functional_independence_candidates(intelligence, now)
    assert len(candidates) == 1
    candidate = candidates[0]
    assert len(candidate["evidence_ids"]) <= 50
    assert candidate["evidence_assessment"]["supporting_evidence_count"] == 120
    summary = candidate["source_snapshot"]["measure_summary"]
    assert summary["occasion_count"] == 120
    assert "occasions" not in summary
    assert summary["occasions_truncated"] is True
    assert candidate["evidence_assessment"]["source_scan_truncated"] is True



def test_functional_ability_conflict_cide_does_not_describe_it_as_help_needed():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    intelligence = {
        "person_id": "person-1",
        "profiles": [{
            "activity": "dressing",
            "measure_profiles": {
                "demonstrated_ability": {
                    "measure_label": "Ability shown",
                    "change": "conflicting_reports",
                    "baseline": None,
                    "current": None,
                    "observations_compared": 0,
                    "evidence_ids": ["e1", "e2"],
                    "same_time_disagreements": [{
                        "measure": "demonstrated_ability",
                        "occurred_at": "2026-12-01T09:00:00+00:00",
                        "conflict_type": "same_time_reports_differ",
                        "reported_levels": ["independent", "fully_dependent"],
                        "evidence_ids": ["e1", "e2"],
                    }],
                }
            },
        }],
    }
    candidates = _functional_independence_candidates(intelligence, now)
    assert len(candidates) == 1
    assert "what the person could do" in candidates[0]["title"].lower()
    assert "help needed" not in candidates[0]["decision_text"].lower()



def test_functional_cide_fails_closed_when_source_evidence_cannot_be_resolved():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    intelligence = {
        "person_id": "person-1",
        "truncated": False,
        "profiles": [{
            "activity": "bathing",
            "change": "increased_assistance",
            "potential_support_gap": None,
            "evidence_ids": ["evidence-a", "evidence-b"],
            "measure_profiles": {
                "assistance_required": {
                    "measure_label": "Help needed",
                    "change": "increased_assistance",
                    "change_basis": "provisional_coverage_qualified_historical_reference",
                    "baseline_qualification": "provisional_coverage_qualified_historical_reference",
                    "baseline": {
                        "level": "independent",
                        "label": "Does it without help",
                        "provisional": True,
                        "evidence_ids": ["evidence-a"],
                    },
                    "current": {
                        "level": "verbal_prompting",
                        "label": "Needs reminders or spoken guidance",
                        "evidence_ids": ["evidence-b"],
                    },
                    "evidence_ids": ["evidence-a", "evidence-b"],
                    "evidence_ids_total_count": 2,
                    "observations_compared": 2,
                    "same_time_disagreements": [],
                },
            },
        }],
    }
    assert _functional_independence_candidates(
        intelligence, now, source_lookup={},
    ) == []
