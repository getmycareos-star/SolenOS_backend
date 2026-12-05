from app.services.behavioral_cide import evaluate_behavioral_intelligence


def test_sudden_change_and_physical_observation_create_prompt_review_not_diagnosis():
    result = evaluate_behavioral_intelligence({
        "person_id": "p1",
        "as_of": "2026-12-05T10:00:00+00:00",
        "baseline": {"status": "not_established"},
        "behavioural_findings": [],
        "suspected_context_associations": [],
        "possible_physical_or_medical_contributors": [{
            "sudden_change_language_present": True,
            "possible_contributors": ["possible_pain_or_discomfort"],
            "temporally_associated_observations": [{"relationship_status": "temporal_association_only"}],
            "evidence_ids": ["e1", "e2"],
        }],
        "coverage_and_uncertainty": {"observation_coverage": "unknown", "source_scan_truncated": False},
    })
    candidate = result["decision_candidates"][0]
    assert candidate["priority"] == "prompt_review"
    assert candidate["status"] == "advisory_not_actioned"
    assert candidate["evidence_ids"] == ["e1", "e2"]
    assert "does not identify a condition" in candidate["prohibited_inference"]
    assert result["automatic_actions_taken"] == []
    assert result["care_record_writes"] == 0


def test_suspected_trigger_only_produces_routine_context_review():
    result = evaluate_behavioral_intelligence({
        "person_id": "p1",
        "baseline": {"status": "not_established"},
        "behavioural_findings": [{
            "pattern_status": "recurring_observations", "evidence_ids": ["e1", "e2", "e3"],
        }],
        "suspected_context_associations": [{
            "association_status": "suspected_association", "evidence_ids": ["e1", "e2", "e3"],
        }],
        "possible_physical_or_medical_contributors": [],
        "coverage_and_uncertainty": {"observation_coverage": "unknown"},
    })
    candidate = result["decision_candidates"][0]
    assert candidate["priority"] == "routine_review"
    assert candidate["status"] == "advisory_not_actioned"
    assert candidate["evidence_ids"] == ["e1", "e2", "e3"]
    assert "cause" in candidate["prohibited_inference"]


def test_no_observations_does_not_claim_behaviour_absent():
    result = evaluate_behavioral_intelligence({
        "person_id": "p1",
        "baseline": {"status": "not_established"},
        "coverage_and_uncertainty": {"observation_coverage": "unknown", "source_scan_truncated": True},
    })
    candidate = result["decision_candidates"][0]
    assert candidate["priority"] == "informational"
    assert "does not mean no behavioural concern exists" in candidate["prohibited_inference"]
    assert any("truncated" in item for item in result["limitations"])



def test_non_sudden_physical_observation_is_routine_review_not_automatic_urgent_escalation():
    result = evaluate_behavioral_intelligence({
        "person_id": "p1",
        "baseline": {"status": "not_established"},
        "behavioural_findings": [],
        "suspected_context_associations": [],
        "possible_physical_or_medical_contributors": [{
            "sudden_change_language_present": False,
            "possible_contributors": ["possible_pain_or_discomfort"],
            "temporally_associated_observations": [],
            "evidence_ids": ["e1"],
        }],
        "coverage_and_uncertainty": {"observation_coverage": "unknown"},
    })
    candidate = result["decision_candidates"][0]
    assert candidate["priority"] == "routine_review"
    assert candidate["title"] == "Consider physical or medical factors"



def test_repeated_caregiver_impact_context_creates_support_review_not_a_burnout_diagnosis():
    result = evaluate_behavioral_intelligence({
        "person_id": "p1",
        "baseline": {"status": "not_established"},
        "behavioural_findings": [],
        "suspected_context_associations": [{
            "association_status": "suspected_association",
            "context_dimension": "supervision_requirement",
            "observation_count": 3,
            "evidence_ids": ["e1", "e2", "e3"],
            "source_record_ids": ["a1", "a2", "a3"],
        }],
        "possible_physical_or_medical_contributors": [],
        "coverage_and_uncertainty": {"observation_coverage": "unknown"},
    })
    candidate = next(
        item for item in result["decision_candidates"]
        if item["candidate_type"] == "caregiver_support_review"
    )
    assert candidate["priority"] == "routine_review"
    assert candidate["evidence_ids"] == ["e1", "e2", "e3"]
    assert candidate["source_record_ids"] == ["a1", "a2", "a3"]
    assert "do not diagnose caregiver stress or burnout" in candidate["prohibited_inference"]
    assert result["automatic_actions_taken"] == []
