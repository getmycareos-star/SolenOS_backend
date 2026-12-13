from app.services.lcr_context import format_lcr_context_for_prompt, _accepted_companion_behavioral_row


def test_companion_lcr_context_includes_bounded_behavioural_intelligence_and_uncertainty():
    context = {
        "schema_status": "complete",
        "history_coverage": "bounded_recent_subset",
        "retrieval_scan_complete": False,
        "retrieval_projection_complete": False,
        "sources": {},
        "evidence_lineage": {},
        "entity_resolution": {},
        "historical_understanding": {},
        "behavioral_intelligence": {
            "cide_assessment": {
                "policy_version": "behavioral-cide-policy.v1",
                "status": "review_candidates_available",
                "decision_authority": "advisory_only",
                "automatic_actions_taken": [],
                "care_record_writes": 0,
                "decision_candidates": [{
                    "candidate_id": "behavioural_pattern_review",
                    "candidate_type": "caregiver_context_review",
                    "priority": "routine_review",
                    "status": "advisory_not_actioned",
                    "title": "Review the recurring circumstances",
                    "reason": "Repeated reports are recorded.",
                    "evidence_ids": ["e1", "e2"],
                    "required_human_action": "Review source observations.",
                    "prohibited_inference": "Association is not cause.",
                }],
                "limitations": ["No clinical conclusion."],
            },
            "schema_version": "behavioural-intelligence.v1",
            "status": "evidence_bounded_assessment",
            "baseline": {
                "status": "not_established",
                "observation_coverage": "unknown",
                "reason": "Observation coverage is unknown.",
            },
            "behavioural_findings": [{
                "category": "distress",
                "observation_count": 3,
                "pattern_status": "recurring_observations",
                "personal_history_reference": {"status": "descriptive_only", "stable_personal_baseline_established": False},
                "interpretation": "Repeated reports are present.",
                "evidence_ids": ["e1", "e2", "e3"],
                "source_record_ids": ["obs-1", "assertion-1"],
                "source_references": [{"evidence_id": "e1", "source_record_id": "assertion-1", "source_record_type": "care_assertion", "observer_label": "Daughter", "occurred_at": "2026-12-01", "epistemic_status": "reported"}],
            }],
            "suspected_context_associations": [{
                "behaviour_category": "distress",
                "context_dimension": "activity",
                "context_value": "evening bathing",
                "association_status": "suspected_association",
                "observation_count": 3,
                "statement": "Distress was repeatedly reported alongside evening bathing; not an established cause.",
                "evidence_ids": ["e1", "e2", "e3"],
                "alternative_explanations": ["Other factors may contribute."],
            }],
            "intervention_response_history": [{
                "behaviour_category": "distress",
                "intervention": "familiar music",
                "recorded_response": "reported_improvement",
                "observation_count": 2,
                "evidence_ids": ["e1", "e2"],
                "interpretation": "Response history only.",
            }],
            "possible_physical_or_medical_contributors": [],
            "coverage_and_uncertainty": {
                "observation_coverage": "unknown",
                "missing_data_is_not_absence": True,
                "causal_claims_permitted": False,
                "source_scan_truncated": True,
                "limitations": ["Coverage is unknown."],
            },
        },
    }
    prompt = format_lcr_context_for_prompt(context)
    assert '"association_status":"suspected_association"' in prompt
    assert '"causal_claims_permitted":false' in prompt
    assert '"observation_coverage":"unknown"' in prompt
    assert '"observer_label":"Daughter"' in prompt
    assert '"source_record_ids":["obs-1","assertion-1"]' in prompt
    assert '"source_record_type":"care_assertion"' in prompt
    assert '"personal_history_reference"' in prompt
    assert '"candidate_type":"caregiver_context_review"' in prompt
    assert '"decision_authority":"advisory_only"' in prompt
    assert '"automatic_actions_taken":[]' in prompt



def test_only_accepted_reported_companion_observations_enter_behavioural_projection():
    accepted = {
        "id": "assertion-1",
        "field": "care_observation",
        "assertion_kind": "time_bound_observation",
        "assertion_status": "caregiver_reviewed",
        "dependency_currentness": "current",
        "source_label": "Daughter via Companion",
        "epistemic_state": "reported",
        "asserted_value": "Mum became distressed while bathing.",
        "source_text": "Mum became distressed while bathing in a noisy bathroom.",
        "source_context": {
            "behavioral_context": {
                "preceding_activity": "bathing",
                "environment": "noisy bathroom",
            },
        },
        "evidence_ids": [],
        "observed_at": "2026-12-01T09:00:00+00:00",
        "recorded_at": "2026-12-01T10:00:00+00:00",
        "created_by_caregiver_id": "caregiver-1",
    }
    projected = _accepted_companion_behavioral_row(
        accepted, person_id="person-1", evidence_status={},
    )
    assert projected["source_record_id"] == "assertion-1"
    assert projected["source_record_type"] == "care_assertion"
    assert projected["context"]["environment"] == "noisy bathroom"
    assert projected["person_id"] == "person-1"
    assert projected["observer_label"] == "Daughter via Companion"

    pending = {**accepted, "assertion_status": "review_required"}
    inferred = {**accepted, "epistemic_state": "inferred"}
    summary = {**accepted, "field": "care_record_summary", "assertion_kind": "ai_assisted_summary"}
    assert _accepted_companion_behavioral_row(pending, person_id="person-1", evidence_status={}) is None
    assert _accepted_companion_behavioral_row(inferred, person_id="person-1", evidence_status={}) is None
    assert _accepted_companion_behavioral_row(summary, person_id="person-1", evidence_status={}) is None


def test_companion_assertion_with_retired_or_unverifiable_linked_evidence_is_excluded():
    item = {
        "id": "assertion-2",
        "field": "care_observation",
        "assertion_kind": "time_bound_observation",
        "assertion_status": "accepted",
        "dependency_currentness": "current",
        "epistemic_state": "reported",
        "asserted_value": "Mum became distressed.",
        "source_text": "Mum became distressed.",
        "source_context": {},
        "evidence_ids": ["evidence-retired"],
        "observed_at": "2026-12-01T09:00:00+00:00",
    }
    assert _accepted_companion_behavioral_row(
        item, person_id="person-1", evidence_status={"evidence-retired": "withdrawn"},
    ) is None
    assert _accepted_companion_behavioral_row(
        item, person_id="person-1", evidence_status={},
    ) is None



def test_companion_behavioural_projection_requires_original_source_text_and_person_scope():
    accepted = {
        "id": "assertion-source-1",
        "field": "care_observation",
        "assertion_kind": "time_bound_observation",
        "assertion_status": "caregiver_reviewed",
        "epistemic_state": "reported",
        "asserted_value": "Mum became distressed while bathing.",
        "source_text": "Mum became distressed while bathing.",
        "source_context": {"behavioral_context": {"preceding_activity": "bathing"}},
        "evidence_ids": [],
        "observed_at": "2026-12-01T09:00:00+00:00",
        "recorded_at": "2026-12-01T10:00:00+00:00",
    }
    assert _accepted_companion_behavioral_row(
        {**accepted, "source_text": None}, person_id="person-1", evidence_status={},
    ) is None
    assert _accepted_companion_behavioral_row(
        {**accepted, "source_text": "   "}, person_id="person-1", evidence_status={},
    ) is None
    assert _accepted_companion_behavioral_row(
        accepted, person_id="person-2", evidence_status={},
    ) is None


from app.services.behavioral_cide import evaluate_behavioral_intelligence


def test_cide_emits_prompt_review_for_sudden_change_without_diagnosing_or_actioning():
    result = evaluate_behavioral_intelligence({
        "person_id": "person-1",
        "as_of": "2026-12-05T12:00:00+00:00",
        "baseline": {"status": "not_established"},
        "behavioural_findings": [],
        "suspected_context_associations": [],
        "possible_physical_or_medical_contributors": [{
            "sudden_change_language_present": True,
            "possible_contributors": [],
            "temporally_associated_observations": [],
            "evidence_ids": ["evidence-1"],
            "source_record_ids": ["observation-1"],
        }],
        "coverage_and_uncertainty": {
            "source_scan_truncated": False,
            "observation_coverage": "unknown",
        },
    })
    candidate = next(
        item for item in result["decision_candidates"]
        if item["candidate_id"] == "behavioural_medical_review"
    )
    assert candidate["priority"] == "prompt_review"
    assert candidate["status"] == "advisory_not_actioned"
    assert candidate["source_record_ids"] == ["observation-1"]
    assert "does not identify a condition" in candidate["prohibited_inference"]
    assert result["decision_authority"] == "advisory_only"
    assert result["automatic_actions_taken"] == []
    assert result["care_record_writes"] == 0


def test_cide_does_not_upgrade_routine_temporal_associations_to_prompt_review():
    result = evaluate_behavioral_intelligence({
        "person_id": "person-1",
        "baseline": {"status": "provisional_only"},
        "behavioural_findings": [{
            "pattern_status": "recurring_observations",
            "evidence_ids": ["evidence-1"],
            "source_record_ids": ["observation-1"],
        }],
        "suspected_context_associations": [{
            "association_status": "suspected_association",
            "context_dimension": "environment",
            "evidence_ids": ["evidence-1"],
            "source_record_ids": ["observation-1"],
        }],
        "possible_physical_or_medical_contributors": [{
            "sudden_change_language_present": False,
            "possible_contributors": ["possible_pain_or_discomfort"],
            "temporally_associated_observations": [{
                "relationship_status": "temporal_association_only",
                "evidence_ids": ["evidence-2"],
                "source_record_ids": ["observation-2"],
            }],
        }],
        "coverage_and_uncertainty": {
            "source_scan_truncated": True,
            "observation_coverage": "unknown",
        },
    })
    medical = next(
        item for item in result["decision_candidates"]
        if item["candidate_id"] == "behavioural_medical_review"
    )
    assert medical["priority"] == "routine_review"
    assert result["source_scan_truncated"] is True
    assert any("truncated" in item for item in result["limitations"])
    assert all(item["status"] == "advisory_not_actioned" for item in result["decision_candidates"])
    assert result["automatic_actions_taken"] == []
    assert result["care_record_writes"] == 0


def test_behavioural_projection_rejects_blocked_stale_uncertain_incomplete_and_semantically_unreviewed_claims():
    accepted = {
        "id": "assertion-gated",
        "field": "care_observation",
        "assertion_kind": "time_bound_observation",
        "assertion_status": "caregiver_reviewed",
        "dependency_currentness": "current",
        "epistemic_state": "reported",
        "asserted_value": "A time-bound caregiver observation.",
        "source_text": "The caregiver recorded a time-bound observation.",
        "source_context": {},
        "evidence_ids": [],
        "observed_at": "2026-12-01T09:00:00+00:00",
    }
    assert _accepted_companion_behavioral_row(
        accepted, person_id="person-a", evidence_status={},
    ) is not None
    for changes in (
        {"dependency_currentness": "blocked"},
        {"dependency_currentness": "unknown"},
        {"information_status": "assertion_dependency_currentness_unknown"},
        {"information_status": "evidence_freshness_stale"},
        {"information_status": "uncertain"},
        {"information_status": "missing"},
        {"information_status": "conflicting_information"},
        {"information_status": "evidence_completeness_incomplete"},
        {"semantic_relationship_review_required": True},
    ):
        assert _accepted_companion_behavioral_row(
            {**accepted, **changes}, person_id="person-a", evidence_status={},
        ) is None
