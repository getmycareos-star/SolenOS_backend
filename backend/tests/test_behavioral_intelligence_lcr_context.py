from app.services.lcr_context import format_lcr_context_for_prompt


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
