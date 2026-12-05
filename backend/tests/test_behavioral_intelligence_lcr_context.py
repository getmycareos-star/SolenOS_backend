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
