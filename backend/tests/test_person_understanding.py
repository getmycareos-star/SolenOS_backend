from app.services.person_understanding import build_person_understanding_projection


def test_person_understanding_composes_seven_dimensions_without_guessing_unknown_subjects():
    historical = {
        "retrieval_status": "available",
        "reproducibility": {"source_snapshot_sha256": "a" * 64},
        "coverage": {
            "history_coverage": "complete",
            "retrieval_scan_complete": True,
            "retrieval_projection_complete": True,
            "historical_projection_complete": True,
        },
        "personal_baseline_understanding": {
            "status": "available",
            "source_coverage": {"baseline_records": "available"},
            "historical_baselines": [{
                "baseline_id": "baseline-dressing",
                "subject_type": "daily_activity",
                "subject_id": "dressing",
                "baseline_state": "established",
                "state_value": "independent",
                "coverage_status": "covered",
                "history_completeness": "complete",
                "confidence": "high",
                "window_start": "2026-01-01T00:00:00+00:00",
                "window_end": "2026-02-01T00:00:00+00:00",
                "source_record_ids": ["event-1", "event-2"],
                "interpretation_limit": "Coverage-qualified baseline.",
            }],
            "caregiver_designated": {
                "established": [{
                    "record_id": "baseline-sleep",
                    "source_type": "assertions",
                    "subject_type": "person",
                    "subject_id": "person-1",
                    "field": "dementia_profile.usual_sleep",
                    "content": "Usually sleeps through the night",
                    "person_id": "person-1",
                }],
                "pending_review": [{
                    "record_id": "baseline-candidate",
                    "source_type": "evidence_observations",
                    "subject_type": "daily_activity",
                    "subject_id": "bathing",
                    "field": "bathing",
                    "content": "Needs help bathing",
                }],
            },
        },
        "changes": [
            {"record_id": "fall-change", "subject_type": "fall", "subject_id": "fall-risk"},
            {"record_id": "unknown-change", "subject_type": "unmapped_custom_domain", "subject_id": "unknown"},
            {"record_id": "other-person-change", "person_id": "person-2", "subject_type": "fall"},
        ],
        "patterns": [{"record_id": "mobility-pattern", "subject_type": "mobility", "subject_id": "walking"}],
        "preferences": [{"record_id": "tea-preference", "value": "Prefers tea with breakfast"}],
        "conflicts": [{"record_id": "sleep-conflict", "subject_type": "sleep", "subject_id": "night"}],
        "missing_information": [{"record_id": "medication-gap", "subject_type": "medication", "subject_id": "medication-list"}],
        "evidence": [{"record_id": "context-1", "source_type": "caregiver_contexts"}],
    }
    behavioural = {
        "status": "available",
        "behavioural_findings": [{
            "record_id": "agitation-finding",
            "category": "agitation",
            "source_record_ids": ["obs-1", "obs-2"],
        }],
    }

    result = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding=historical,
        behavioral_intelligence=behavioural,
    )

    assert result["status"] == "available"
    assert result["source_snapshot_sha256"] == "a" * 64
    assert result["dimensions"]["daily_function_independence"]["personal_baselines"][0]["record_id"] == "baseline-dressing"
    assert result["dimensions"]["daily_function_independence"]["personal_baselines"][0]["content"] == "independent"
    assert result["dimensions"]["daily_function_independence"]["baseline_status"] == "established"
    established_baseline = result["dimensions"]["daily_function_independence"]["personal_baselines"][0]
    assert established_baseline["baseline_state"] == "established"
    assert established_baseline["coverage_status"] == "covered"
    assert established_baseline["history_completeness"] == "complete"
    assert established_baseline["state_value"] == "independent"
    assert established_baseline["source_record_ids"] == ["event-1", "event-2"]
    assert result["dimensions"]["daily_function_independence"]["baseline_candidates_pending_review"][0]["record_id"] == "baseline-candidate"
    assert result["dimensions"]["physical_condition"]["caregiver_designated_baselines"][0]["record_id"] == "baseline-sleep"
    assert result["dimensions"]["mobility"]["changes"][0]["record_id"] == "fall-change"
    assert result["dimensions"]["mobility"]["patterns"][0]["record_id"] == "mobility-pattern"
    assert result["dimensions"]["mood_behaviour"]["behavioural_findings"][0]["record_id"] == "agitation-finding"
    assert result["dimensions"]["lived_experience"]["preferences"][0]["record_id"] == "tea-preference"
    assert result["dimensions"]["treatment_health"]["missing_information"][0]["record_id"] == "medication-gap"
    assert "other-person-change" not in {
        row["record_id"] for row in result["longitudinal_understanding"]["changes"]
    }
    assert any(row["record_id"] == "unknown-change" for row in result["unclassified_records"])
    assert result["dimensions"]["cognitive_memory"]["status"] == "unknown"
    assert "does not mean" in result["dimensions"]["cognitive_memory"]["interpretation_limit"]


def test_person_understanding_marks_partial_retrieval_instead_of_assuming_empty_domains_are_clear():
    result = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "insufficient",
            "coverage": {
                "history_coverage": "partial_source_history",
                "retrieval_scan_complete": False,
                "retrieval_projection_complete": False,
                "historical_projection_complete": False,
            },
            "personal_baseline_understanding": {"status": "partial"},
            "changes": [],
            "patterns": [],
            "preferences": [],
            "conflicts": [],
            "missing_information": [],
            "corrections": [{
                "record_id": "person-voice-correction",
                "source_type": "assertions",
                "status": "superseded",
                "correction_refs": ["person-voice-decision"],
                "recorded_at": "2026-12-06T10:00:00+00:00",
                "person_voice_category": "decision_participation",
                "person_voice_attribution": {
                    "source_kind": "caregiver_observation",
                    "person_expression": "This must not be treated as the person's words.",
                },
                "interpretation_limit": "Earlier version retained for history.",
            }],
        },
        behavioral_intelligence={"status": "unavailable", "behavioural_findings": []},
    )
    assert result["status"] == "partial"
    assert result["dimensions"]["mobility"]["status"] == "partial"
    assert result["quality"]["retrieval_complete"] is False




def test_person_understanding_does_not_treat_missing_baseline_coverage_as_complete():
    result = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            # An unknown baseline state is not proof that the baseline source
            # was successfully scanned and found empty.
            "personal_baseline_understanding": {
                "status": "unknown",
                "source_coverage": {},
                "historical_baselines": [],
            },
            "evidence": [],
            "changes": [],
            "patterns": [],
            "preferences": [],
            "conflicts": [],
            "missing_information": [],
        },
        behavioral_intelligence={"status": "available", "behavioural_findings": []},
        wellbeing_intelligence={"status": "available", "history_complete": True},
    )
    assert result["quality"]["baseline_retrieval_complete"] is False
    assert result["quality"]["baseline_source_status"] is None
    assert result["quality"]["retrieval_complete"] is False
    assert result["status"] == "partial"


def test_person_understanding_accepts_only_explicitly_available_empty_baseline_source():
    result = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {
                "status": "available",
                "source_coverage": {"baseline_records": "empty"},
                "historical_baselines": [],
            },
            "evidence": [],
            "changes": [],
            "patterns": [],
            "preferences": [],
            "conflicts": [],
            "missing_information": [],
        },
        behavioral_intelligence={"status": "available", "behavioural_findings": []},
        wellbeing_intelligence={"status": "available", "history_complete": True},
    )
    assert result["quality"]["baseline_retrieval_complete"] is True
    assert result["quality"]["baseline_source_status"] == "empty"
    assert result["quality"]["retrieval_complete"] is True
    assert result["status"] == "available"


def test_person_understanding_includes_source_evidence_and_non_causal_relationships():
    result = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "reproducibility": {"source_snapshot_sha256": "b" * 64},
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {"status": "unknown"},
            "evidence": [
                {
                    "record_id": "sleep-observation",
                    "source_type": "events",
                    "subject_type": "sleep",
                    "subject_id": "night_sleep",
                    "information_status": "reported",
                    "epistemic_status": "reported",
                    "content": "Woke repeatedly overnight",
                },
                {
                    "record_id": "unmapped-evidence",
                    "source_type": "events",
                    "subject_type": "custom_unknown",
                },
            ],
            "changes": [],
            "patterns": [],
            "preferences": [],
            "conflicts": [],
            "missing_information": [],
        },
        behavioral_intelligence={
            "status": "evidence_bounded_assessment",
            "behavioural_findings": [],
            "suspected_context_associations": [{
                "context_dimension": "supervision_requirement",
                "association_status": "suspected",
                "evidence_ids": ["obs-1"],
            }],
            "possible_physical_or_medical_contributors": [{
                "contributor": "reported discomfort",
                "causation_established": False,
            }],
        },
    )
    assert result["dimensions"]["physical_condition"]["evidence"][0]["record_id"] == "sleep-observation"
    assert any(row["record_id"] == "unmapped-evidence" for row in result["unclassified_records"])
    assert result["relationships"]["causation_established"] is False
    assert result["relationships"]["suspected_context_associations"][0]["association_status"] == "suspected"
    assert result["care_support_considerations"]["caregiver_context_associations"][0]["context_dimension"] == "supervision_requirement"



def test_person_understanding_preserves_decisions_and_outcomes_without_claiming_causation():
    result = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {"status": "unknown"},
            "decision_support": {
                "status": "available",
                "decisions": [{
                    "decision_id": "decision-1",
                    "decision_text": "Try a familiar evening routine",
                    "lifecycle_status": "recorded",
                    "outcome_status": "outcome_reported",
                    "outcome_ids": ["outcome-1"],
                    "interpretation_limit": "A decision does not prove action or outcome.",
                }],
                "outcomes": [{
                    "outcome_id": "outcome-1",
                    "decision_id": "decision-1",
                    "decision_link_status": "verified_same_person",
                    "outcome_status": "reported_improvement",
                    "description": "Caregiver reported a calmer evening.",
                    "interpretation_limit": "A reported outcome does not prove causation.",
                }],
                "follow_up_candidates": [{
                    "decision_id": "decision-2",
                    "reason": "No outcome was found in the complete retrieved outcome history.",
                    "caregiver_action": "Check whether an outcome needs to be recorded.",
                }],
                "interpretation_limit": "Timing does not establish causation.",
            },
            "relationships": [{
                "relationship_id": "relationship-1",
                "relationship_type": "supports",
                "status": "active",
                "source_id": "evidence-1",
                "target_id": "assertion-1",
            }],
            "changes": [],
            "patterns": [],
            "preferences": [],
            "conflicts": [],
            "missing_information": [],
            "evidence": [],
        },
        behavioral_intelligence={
            "status": "evidence_bounded_assessment",
            "behavioural_findings": [],
            "suspected_context_associations": [],
            "possible_physical_or_medical_contributors": [],
        },
    )
    support = result["care_support_considerations"]
    assert support["decision_support_status"] == "available"
    assert support["recorded_decisions"][0]["decision_id"] == "decision-1"
    assert support["recorded_decisions"][0]["record_id"] == "decision-1"
    assert support["reported_outcomes"][0]["record_id"] == "outcome-1"
    assert support["reported_outcomes"][0]["decision_id"] == "decision-1"
    assert support["reported_outcomes"][0]["decision_link_status"] == "verified_same_person"
    assert support["recorded_decisions"][0]["lifecycle_status"] == "recorded"
    assert support["reported_outcomes"][0]["content"] == "Caregiver reported a calmer evening."
    assert support["follow_up_candidates"][0]["content"].startswith("No outcome was found")
    assert support["follow_up_candidates"][0]["caregiver_action"] == "Check whether an outcome needs to be recorded."
    assert "does not prove causation" in support["decision_outcome_interpretation_limit"]
    assert result["relationships"]["source_relationships"][0]["relationship_id"] == "relationship-1"
    assert result["relationships"]["causation_established"] is False



def test_personhood_projection_preserves_identity_routines_priorities_and_choice():
    evidence = [
        ("identity_individuality", "Gardening and old jazz records have always mattered."),
        ("daily_routines", "Prefers a quiet pause before morning activities."),
        ("personal_priorities", "Spending time with family matters most."),
        ("decision_participation", "Wants to choose which activities to take part in."),
    ]
    result = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {"status": "unknown"},
            "evidence": [
                {
                    "record_id": f"personhood-{index}",
                    "source_type": "caregiver_perspectives",
                    "claim_type": category,
                    "content": content,
                    "epistemic_status": "reported",
                    "reported_by": "caregiver-1",
                }
                for index, (category, content) in enumerate(evidence)
            ],
            "changes": [],
            "patterns": [],
            "preferences": [],
            "conflicts": [],
            "missing_information": [],
        },
        behavioral_intelligence={"status": "unavailable"},
    )
    personhood = result["personhood"]
    assert personhood["identity_and_individuality"][0]["record_id"] == "personhood-0"
    assert personhood["daily_routines"][0]["record_id"] == "personhood-1"
    assert personhood["personal_priorities"][0]["record_id"] == "personhood-2"
    assert personhood["decision_participation"][0]["record_id"] == "personhood-3"



def test_dimension_reporting_activity_is_not_misrepresented_as_observation_coverage():
    result = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {"status": "unknown"},
            "evidence": [
                {
                    "record_id": "report-1",
                    "source_type": "events",
                    "subject_type": "mobility",
                    "subject_id": "walking",
                    "event_time": "2026-11-01T09:00:00+00:00",
                    "reported_by": "caregiver-a",
                },
                {
                    "record_id": "report-2",
                    "source_type": "events",
                    "subject_type": "mobility",
                    "subject_id": "walking",
                    "event_time": "2026-11-01T11:00:00+00:00",
                    "reported_by": "caregiver-b",
                },
                {
                    "record_id": "report-3",
                    "source_type": "caregiver_observations",
                    "subject_type": "mobility",
                    "subject_id": "walking",
                    "event_time": "2026-11-03T10:00:00+00:00",
                    "reported_by": "caregiver-a",
                },
            ],
            "changes": [],
            "patterns": [],
            "preferences": [],
            "conflicts": [],
            "missing_information": [],
        },
    )
    activity = result["dimensions"]["mobility"]["reporting_activity"]
    assert activity["record_count"] == 3
    assert activity["distinct_event_days"] == 2
    assert activity["distinct_reporters"] == 2
    evidence = result["dimensions"]["mobility"]["evidence"]
    assert evidence[0]["reporter_attributed"] is True
    assert "reported_by" not in evidence[0]
    assert "caregiver-a" not in str(evidence)
    assert activity["is_observation_coverage"] is False
    assert result["dimensions"]["mobility"]["baseline_status"] == "unknown"



def test_personhood_category_can_be_explicitly_carried_by_assertion_kind_or_field():
    result = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {"status": "unknown"},
            "evidence": [
                {
                    "record_id": "identity-assertion",
                    "source_type": "assertions",
                    "assertion_kind": "identity_individuality",
                    "field": "person_profile.identity_individuality",
                    "content": "Enjoys gardening and jazz.",
                }
            ],
            "changes": [],
            "patterns": [],
            "preferences": [],
            "conflicts": [],
            "missing_information": [],
        },
    )
    assert result["personhood"]["identity_and_individuality"][0]["record_id"] == "identity-assertion"
    assert result["dimensions"]["lived_experience"]["evidence"][0]["record_id"] == "identity-assertion"



def test_companion_safe_person_understanding_preserves_domain_limits_and_is_bounded():
    from app.services.lcr_context import _prompt_safe_person_understanding

    projection = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {"status": "unknown"},
            "evidence": [{
                "record_id": "voice-companion",
                "source_type": "caregiver_observations",
                "content": "The person pointed to the family photo.",
                "person_voice_category": "choice_and_expression",
                "person_voice_attribution": {
                    "category": "choice_and_expression",
                    "communication_method": "pointing",
                    "support_used": "familiar photographs",
                    "person_expression": "Pointed to the photograph of their sister.",
                    "assent_inferred": False,
                },
            }],
            "changes": [],
            "patterns": [],
            "preferences": [],
            "conflicts": [],
            "missing_information": [],
        },
        behavioral_intelligence={"status": "unavailable"},
        functional_independence={
            "person_id": "person-1",
            "version": "functional-independence.v1",
            "retrieval_status": "available",
            "history_complete": True,
            "profiles": [{
                "activity": "dressing",
                "activity_label": "Dressing",
                "baseline": {"label": "Independent", "provisional": True},
                "current": {
                    "assistance_required_label": "Needs verbal prompting",
                    "demonstrated_ability_label": None,
                    "assistance_received_label": "Needs verbal prompting",
                    "observed_at": "2026-12-01T09:00:00+00:00",
                    "recorded_at": "2026-12-01T09:15:00+00:00",
                    "observer_label": "Daughter",
                },
                "change": "increased_assistance",
                "preserved_ability_observed": False,
                "potential_support_gap": None,
                "evidence_ids": ["evidence-1"],
                "measure_profiles": {
                    "assistance_required": {
                        "measure_label": "Help needed",
                        "change": "increased_assistance",
                        "change_basis": "ordered_same_measure_observations",
                        "baseline": {"label": "Does it without help", "observed_at": "2026-10-01", "provisional": True},
                        "current": {"label": "Needs reminders or spoken guidance", "observed_at": "2026-12-01"},
                        "observations_compared": 3,
                        "same_time_disagreements": [],
                        "coverage": {"recorded_observation_days": 3, "span_days": 60},
                    },
                    "demonstrated_ability": {
                        "measure_label": "Ability shown",
                        "change": "insufficient_history",
                        "change_basis": "insufficient_distinct_occasions",
                        "baseline": {"label": "Does it without help", "observed_at": "2026-12-01", "provisional": True},
                        "current": {"label": "Does it without help", "observed_at": "2026-12-01"},
                        "observations_compared": 1,
                        "same_time_disagreements": [],
                        "coverage": {"recorded_observation_days": 1, "span_days": 0},
                    },
                },
            }],
            "caregiver_follow_up_candidates": [{
                "activity": "dressing",
                "question": "Did the person start needing more help suddenly, or did it happen gradually?",
                "reason": "The recorded help-needed level is higher than the earliest available report.",
                "priority": "routine",
                "evidence_ids": ["evidence-1"],
                "conversation_only": True,
                "persisted_question": False,
                "creates_task": False,
            }],
            "overall_interpretation": {
                "status": "evidence_available",
                "statement": "Only explicitly recorded activities are described.",
                "unobserved_activities_are_unknown": True,
            },
        },
    )
    safe = _prompt_safe_person_understanding(projection)
    assert safe["status"] == "unknown"
    assert set(safe["dimensions"]) == {
        "physical_condition", "cognitive_memory", "mood_behaviour", "mobility",
        "daily_function_independence", "treatment_health", "lived_experience",
    }
    assert safe["dimensions"]["mobility"]["status"] == "unknown"
    assert safe["dimensions"]["mobility"]["reporting_activity"]["is_observation_coverage"] is False
    assert safe["relationships"]["causation_established"] is False
    assert safe["personhood"]["voice_and_choice"][0]["person_voice_attribution"]["communication_method"] == "pointing"
    assert safe["personhood"]["voice_and_choice"][0]["person_voice_attribution"]["assent_inferred"] is False
    functional = safe["functional_ability_intelligence"]
    assert functional["status"] == "evidence_available"
    assert functional["profiles"][0]["activity"] == "dressing"
    assert functional["profiles"][0]["baseline"]["provisional"] is True
    assert functional["profiles"][0]["current"]["observer_label"] == "Daughter"
    assert functional["profiles"][0]["measure_profiles"]["assistance_required"]["change"] == "increased_assistance"
    assert functional["profiles"][0]["measure_profiles"]["demonstrated_ability"]["change"] == "insufficient_history"
    assert functional["caregiver_follow_up_candidates"][0]["conversation_only"] is True
    assert functional["caregiver_follow_up_candidates"][0]["persisted_question"] is False
    assert functional["follow_up_policy"]["maximum_questions_per_turn"] == 1
    assert functional["unobserved_activities_are_unknown"] is True



def test_personhood_preserves_private_vs_shared_caregiver_perspective_visibility():
    result = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {"status": "unknown"},
            "evidence": [
                {
                    "record_id": "private-personhood",
                    "source_type": "caregiver_perspectives",
                    "claim_type": "identity_individuality",
                    "content": "Enjoys gardening.",
                    "information_visibility": "private",
                    "is_promoted_to_shared": False,
                    "reported_by": "caregiver-1",
                },
                {
                    "record_id": "shared-personhood",
                    "source_type": "caregiver_perspectives",
                    "claim_type": "personal_priorities",
                    "content": "Family time matters.",
                    "information_visibility": "shared",
                    "is_promoted_to_shared": True,
                    "promoted_by_caregiver_id": "caregiver-1",
                },
            ],
            "changes": [],
            "patterns": [],
            "preferences": [],
            "conflicts": [],
            "missing_information": [],
        },
    )
    private = result["personhood"]["identity_and_individuality"][0]
    shared = result["personhood"]["personal_priorities"][0]
    assert private["information_visibility"] == "private"
    assert private["is_promoted_to_shared"] is False
    assert shared["information_visibility"] == "shared"
    assert shared["is_promoted_to_shared"] is True
    assert shared["promotion_attributed"] is True
    assert "promoted_by_caregiver_id" not in shared
    assert "caregiver-1" not in str(result["personhood"])



def test_caregiver_person_understanding_response_is_bounded_and_preserves_unknowns():
    from app.api.care_continuity import _caregiver_person_understanding_projection

    projection = _caregiver_person_understanding_projection({
        "engine_version": "person-understanding.v1",
        "person_id": "person-1",
        "status": "partial",
        "quality": {
            "baseline_retrieval_complete": False,
            "baseline_source_status": "partial",
        },
        "dimensions": {
            "mobility": {
                "status": "unknown",
                "baseline_status": "unknown",
                "evidence_record_count": 0,
                "reporting_activity": {
                    "record_count": 0,
                    "distinct_event_days": 0,
                    "distinct_reporters": 0,
                    "is_observation_coverage": False,
                },
                "evidence": [
                    {"record_id": f"evidence-{index}", "content": "e" * 1000}
                    for index in range(8)
                ],
                "personal_baselines": [
                    {
                        "record_id": f"baseline-{index}",
                        "content": "b" * 1000,
                        "baseline_state": "established",
                        "state_value": "independent",
                        "coverage_status": "covered",
                        "history_completeness": "complete",
                        "confidence": "high",
                        "window_start": "2026-01-01T00:00:00+00:00",
                        "window_end": "2026-02-01T00:00:00+00:00",
                        "source_record_ids": ["source-a", "source-b"],
                    }
                    for index in range(8)
                ],
                "caregiver_designated_baselines": [],
                "baseline_candidates_pending_review": [],
                "changes": [{"record_id": "change-1", "content": "change"}],
                "patterns": [{"record_id": "pattern-1", "content": "pattern"}],
                "behavioural_findings": [],
                "preferences": [],
                "conflicts": [
                    {"record_id": f"conflict-{index}", "content": "c"}
                    for index in range(5)
                ],
                "missing_information": [
                    {"record_id": f"missing-{index}", "content": "m"}
                    for index in range(5)
                ],
                "interpretation_limit": "No supported mobility information was retrieved.",
            },
        },
        "functional_ability_intelligence": {
            "status": "partial",
            "history_complete": False,
            "truncated": True,
            "profiles": [
                {
                    "activity": "dressing",
                    "activity_label": "Dressing",
                    "baseline": {
                        "label": "Independent",
                        "provisional": True,
                        "basis": "earliest_explicit_observation",
                    },
                    "current": {
                        "assistance_required_label": "Needs verbal prompting",
                        "demonstrated_ability_label": None,
                        "assistance_received_label": "Needs verbal prompting",
                        "observed_at": "2026-12-01T09:00:00+00:00",
                        "recorded_at": "2026-12-01T09:15:00+00:00",
                        "observer_label": "Daughter",
                    },
                    "change": "increased_assistance",
                    "change_basis": "same_measure_observation_sequence",
                    "observations_compared": 3,
                    "preserved_ability_observed": False,
                    "potential_support_gap": None,
                    "review_flags": [{
                        "type": "material_functional_change",
                        "clinical_urgency": "not_assessed",
                        "message": "A substantial increase in help was recorded.",
                    }],
                    "evidence_ids": ["evidence-old", "evidence-current"],
                    "limitations": ["Earliest observation is provisional."],
                }
            ],
            "overall_interpretation": {
                "statement": "Only explicitly recorded activities are described.",
                "unobserved_activities_are_unknown": True,
            },
            "limitations": ["No observation does not establish inability."],
        },
        "personhood": {
            "identity_and_individuality": [
                {
                    "record_id": str(index),
                    "content": "x" * 1000,
                    "information_visibility": "private" if index == 0 else "shared",
                    "is_promoted_to_shared": index > 0,
                    "promoted_by_caregiver_id": "promotion-caregiver-secret" if index > 0 else None,
                    "promotion_attributed": index > 0,
                    "reported_by": "caregiver-secret-id" if index == 0 else None,
                    "reporter_attributed": index == 0,
                }
                for index in range(8)
            ],
            "voice_and_choice": [{
                "record_id": "voice-api",
                "content": "The person pointed to a photograph.",
                "person_voice_category": "choice_and_expression",
                "person_voice_attribution": {
                    "category": "choice_and_expression",
                    "communication_method": "pointing",
                    "support_used": "familiar photographs",
                    "assent_inferred": False,
                },
            }],
        },
        "quality": {
            "retrieval_complete": False,
            "unclassified_record_count": 2,
        },
        "source_snapshot_sha256": "must-not-leave-the-service",
        "interpretation_boundary": "Read-only; no diagnosis.",
    })
    assert projection["person_id"] == "person-1"
    assert projection["status"] == "partial"
    assert projection["dimensions"]["mobility"]["status"] == "unknown"
    assert projection["dimensions"]["mobility"]["baseline_status"] == "unknown"
    assert projection["dimensions"]["mobility"]["reporting_activity"]["is_observation_coverage"] is False
    assert len(projection["dimensions"]["mobility"]["evidence"]) == 1
    assert len(projection["dimensions"]["mobility"]["personal_baselines"]) == 1
    assert len(projection["dimensions"]["mobility"]["personal_baselines"][0]["content"]) == 240
    assert projection["dimensions"]["mobility"]["personal_baselines"][0]["baseline_state"] == "established"
    assert projection["dimensions"]["mobility"]["personal_baselines"][0]["coverage_status"] == "covered"
    assert projection["dimensions"]["mobility"]["personal_baselines"][0]["source_record_ids"] == ["source-a", "source-b"]
    assert projection["quality"]["baseline_retrieval_complete"] is False
    assert projection["quality"]["baseline_source_status"] == "partial"
    assert projection["dimensions"]["mobility"]["changes"] == []
    assert len(projection["dimensions"]["mobility"]["conflicts"]) == 2
    assert len(projection["dimensions"]["mobility"]["missing_information"]) == 2
    assert len(projection["personhood"]["identity_and_individuality"]) == 5
    assert len(projection["personhood"]["identity_and_individuality"][0]["content"]) == 320
    assert projection["personhood"]["identity_and_individuality"][0]["information_visibility"] == "private"
    assert projection["personhood"]["identity_and_individuality"][1]["information_visibility"] == "shared"
    assert projection["personhood"]["identity_and_individuality"][0]["reporter_attributed"] is True
    assert projection["personhood"]["identity_and_individuality"][1]["promotion_attributed"] is True
    assert "reported_by" not in projection["personhood"]["identity_and_individuality"][0]
    assert "promoted_by_caregiver_id" not in projection["personhood"]["identity_and_individuality"][1]
    assert "caregiver-secret-id" not in str(projection)
    assert "promotion-caregiver-secret" not in str(projection)
    assert projection["personhood"]["voice_and_choice"][0]["person_voice_attribution"]["communication_method"] == "pointing"
    assert projection["personhood"]["voice_and_choice"][0]["person_voice_attribution"]["assent_inferred"] is False
    functional = projection["functional_ability_intelligence"]
    assert functional["status"] == "partial"
    assert functional["history_complete"] is False
    assert functional["profiles"][0]["baseline"]["provisional"] is True
    assert functional["profiles"][0]["change"] == "increased_assistance"
    assert functional["profiles"][0]["observations_compared"] == 3
    assert functional["profiles"][0]["review_flags"][0]["clinical_urgency"] == "not_assessed"
    assert functional["profiles"][0]["current"]["observer_label"] == "Daughter"
    assert functional["profiles"][0]["current"]["recorded_at"] == "2026-12-01T09:15:00+00:00"
    assert functional["unobserved_activities_are_unknown"] is True
    assert functional["causation_assessed"] is False
    assert "source_snapshot_sha256" not in projection



def test_companion_prompt_budget_compacts_personhood_without_dropping_dimension_status():
    import json
    from app.core.personal_baseline_taxonomy import MONITORING_DIMENSIONS
    from app.services.lcr_context import format_lcr_context_for_prompt

    personhood = {
        key: [
            {
                "record_id": f"{key}-{index}",
                "content": "A" * 500,
                "epistemic_status": "reported",
            }
            for index in range(2)
        ]
        for key in (
            "identity_and_individuality", "daily_routines", "personal_priorities",
            "decision_participation", "preferences",
        )
    }
    personhood["voice_and_choice"] = [
        {
            "record_id": f"voice-{index}",
            "content": "The person communicated a choice." * 20,
            "person_voice_attribution": {
                "category": "choice_and_expression",
                "communication_method": "pointing",
                "support_used": "familiar photographs",
                "person_expression": "Pointed to the photograph of their sister.",
                "participation": "selected one of two options",
                "assent_inferred": False,
            },
        }
        for index in range(2)
    ]
    personhood["voice_and_choice"] = [{
        "record_id": "ai-voice",
        "content": "AI-GENERATED PERSON WISH THAT MUST NOT BE PASSED TO COMPANION " * 20,
        "person_voice_attribution": {
            "source_kind": "ai_interpretation",
            "person_expression": None,
            "currentness": "not_established",
            "wording_status": "ai_generated_inference_not_person_expression",
        },
    }]
    personhood["decision_participation"] = [{
        "record_id": "historical-voice",
        "content": "HISTORICAL WORDS THAT MUST BE LABELLED " * 20,
        "person_voice_attribution": {
            "source_kind": "historical_person_statement",
            "person_expression": "I wanted to stay at home.",
            "currentness": "historical_not_current",
            "wording_status": "historical_person_words_not_independently_verified",
        },
    }]
    dimensions = {
        name: {
            "status": "available",
            "baseline_status": "established",
            "evidence_record_count": 12,
            "reporting_activity": {
                "record_count": 12,
                "distinct_event_days": 8,
                "distinct_reporters": 2,
                "is_observation_coverage": False,
            },
            "interpretation_limit": "This is a bounded source-backed view.",
        }
        for name in MONITORING_DIMENSIONS
    }
    prompt = format_lcr_context_for_prompt(
        {
            "sources": {},
            "person_understanding": {
                "engine_version": "person-understanding.v1",
                "status": "available",
                "dimensions": dimensions,
                "personhood": personhood,
                "longitudinal_trajectory_understanding": {
                    "status": "partial",
                    "history_complete": False,
                    "candidate_count": 1,
                    "returned_candidate_count": 1,
                    "truncated": False,
                    "candidates": [{
                        "status": "multi_domain_change_window_candidate",
                        "direction": "not_established",
                        "start_event_day": "2026-12-01",
                        "end_event_day": "2026-12-21",
                        "event_day_span": 20,
                        "maximum_adjacent_gap_days": 14,
                        "maximum_window_span_days": 90,
                        "distinct_attributes": ["appetite", "mobility", "sleep"],
                        "supporting_record_ids": ["sleep-1", "appetite-2", "mobility-3"],
                        "supporting_records": [{
                            "record_id": "sleep-1",
                            "source_type": "events",
                            "attribute": "sleep",
                            "content": "Sleeping much more than usual. " * 12,
                            "event_day": "2026-12-01",
                            "event_time": "2026-12-01T08:00:00+00:00",
                            "event_timezone": "UTC",
                            "recorded_at": "2026-12-01T09:00:00+00:00",
                            "chronology_order": "exact_timestamp",
                            "epistemic_status": "reported",
                            "reporter_attributed": True,
                        }],
                        "relationship_established": False,
                        "causation_established": False,
                    }],
                    "interpretation_limit": "Temporal grouping does not establish cause.",
                },
                "relationships": {
                    "suspected_context_association_count": 2,
                    "causation_established": False,
                },
                "quality": {
                    "retrieval_complete": True,
                    "history_coverage": "complete",
                    "unclassified_record_count": 0,
                },
                "interpretation_boundary": "Read-only; not a diagnosis.",
            },
            "historical_understanding": {},
            "behavioral_intelligence": {},
            "evidence_lineage": {},
            "entity_resolution": {},
        },
        max_chars=12000,
    )
    header = prompt.splitlines()[0].removeprefix("LCR context metadata: ")
    payload = json.loads(header)
    compacted = payload["person_understanding"]
    assert set(compacted["dimensions"]) == set(MONITORING_DIMENSIONS)
    assert compacted["dimensions"]["mobility"]["status"] == "available"
    assert compacted["dimensions"]["mobility"]["baseline_status"] == "established"
    assert compacted["relationships"]["causation_established"] is False
    trajectory = compacted["longitudinal_trajectory_understanding"]
    assert trajectory["status"] == "partial"
    assert trajectory["history_complete"] is False
    assert trajectory["candidates"][0]["event_day_span"] == 20
    assert trajectory["candidates"][0]["maximum_window_span_days"] == 90
    assert trajectory["candidates"][0]["relationship_established"] is False
    assert trajectory["candidates"][0]["supporting_record_ids"] == [
        "sleep-1", "appetite-2", "mobility-3",
    ]
    assert "supporting_records" not in trajectory["candidates"][0]
    assert trajectory["candidates"][0]["event_day_span"] == 20
    assert trajectory["candidates"][0]["maximum_window_span_days"] == 90
    assert trajectory["candidates"][0]["causation_established"] is False
    assert all(
        len(row.get("content") or "") <= 80
        for rows in compacted["personhood"].values()
        for row in rows
    )
    ai_voice = compacted["personhood"]["voice_and_choice"][0]
    assert ai_voice["content"] is None
    assert ai_voice["person_voice_attribution"]["person_expression"] is None
    assert ai_voice["person_voice_attribution"]["wording_status"] == "ai_generated_inference_not_person_expression"
    assert "AI-GENERATED PERSON WISH" not in str(compacted["personhood"])
    historical_voice = compacted["personhood"]["decision_participation"][0]
    assert historical_voice["content"] is None
    assert historical_voice["person_voice_attribution"]["currentness"] == "historical_not_current"
    assert historical_voice["person_voice_attribution"]["person_expression"] == "I wanted to stay at home."
    assert compacted["personhood"]["voice_and_choice"][0]["person_voice_attribution"]["communication_method"] == "pointing"
    assert compacted["personhood"]["voice_and_choice"][0]["person_voice_attribution"]["assent_inferred"] is False



def test_person_understanding_integrates_functional_independence_without_claiming_historical_baseline():
    result = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
                "history_coverage": "complete",
            },
            "personal_baseline_understanding": {"status": "unknown"},
            "evidence": [],
            "changes": [],
            "patterns": [],
            "preferences": [],
            "conflicts": [],
            "missing_information": [],
        },
        behavioral_intelligence={"status": "unavailable"},
        functional_independence={
            "person_id": "person-1",
            "version": "functional-independence.v1",
            "retrieval_status": "available",
            "history_complete": False,
            "truncated": True,
            "profiles": [{
                "activity": "dressing",
                "activity_label": "Dressing",
                "baseline": {
                    "level": "independent",
                    "label": "Independent",
                    "basis": "earliest_explicit_observation",
                    "provisional": True,
                    "evidence_ids": ["evidence-old"],
                },
                "current": {
                    "assistance_required": "verbal_prompting",
                    "assistance_required_label": "Needs verbal prompting",
                    "demonstrated_ability": None,
                    "demonstrated_ability_label": None,
                    "assistance_received": "verbal_prompting",
                    "assistance_received_label": "Needs verbal prompting",
                    "observed_at": "2026-12-01T09:00:00+00:00",
                    "evidence_ids": ["evidence-current"],
                },
                "change": "increased_assistance",
                "preserved_ability_observed": False,
                "potential_support_gap": None,
                "evidence_ids": ["evidence-old", "evidence-current"],
                "limitations": ["Earliest available observation is provisional."],
            }],
            "preserved_abilities": [],
            "support_implications": {"caregiver_burden_measured": False},
            "overall_interpretation": {
                "status": "evidence_available",
                "statement": "Only explicitly recorded activities are described.",
                "unobserved_activities_are_unknown": True,
                "causation_assessed": False,
                "clinical_diagnosis_made": False,
            },
            "limitations": ["No observation does not establish inability."],
        },
    )
    functional = result["functional_ability_intelligence"]
    assert result["status"] == "partial"
    assert result["dimensions"]["daily_function_independence"]["status"] == "partial"
    assert result["dimensions"]["daily_function_independence"]["functional_profile_count"] == 1
    assert functional["status"] == "partial"
    assert functional["history_complete"] is False
    assert functional["profiles"][0]["baseline"]["provisional"] is True
    assert functional["profiles"][0]["change"] == "increased_assistance"
    assert functional["overall_interpretation"]["unobserved_activities_are_unknown"] is True
    assert functional["overall_interpretation"]["causation_assessed"] is False


def test_person_understanding_rejects_foreign_functional_independence_projection():
    result = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {"status": "unknown"},
            "evidence": [],
            "changes": [],
            "patterns": [],
            "preferences": [],
            "conflicts": [],
            "missing_information": [],
        },
        functional_independence={
            "person_id": "person-2",
            "retrieval_status": "available",
            "history_complete": True,
            "profiles": [{
                "activity": "dressing",
                "activity_label": "Dressing",
            }],
            "overall_interpretation": {"status": "evidence_available"},
        },
    )
    assert result["functional_ability_intelligence"]["status"] == "unavailable"
    assert result["functional_ability_intelligence"]["profiles"] == []


def test_person_understanding_preserves_person_voice_attribution_and_decision_limits():
    result = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {"status": "unknown"},
            "evidence": [
                {
                    "record_id": "person-voice-decision",
                    "source_type": "assertions",
                    "field": "persons_voice.decision_participation",
                    "person_voice_category": "decision_participation",
                    "person_voice_attribution": {
                        "category": "decision_participation",
                        "source_kind": "direct_expression",
                        "contributor_label": "Daughter",
                        "record_kind": "care_decision_participation",
                        "decision_under_consideration": "Whether to change the morning routine",
                        "participation": "shared_preference",
                        "person_expression": "I prefer the current routine.",
                        "outcome": "deferred",
                        "relationship_to_wishes": "not_assessed",
                        "assent_inferred": False,
                        "currentness": "not_established",
                        "wording_status": "not_verified_verbatim",
                        "interpretation_limit": "This does not prove consent or agreement.",
                    },
                    "subject_type": "person",
                    "subject_id": "person-1",
                    "epistemic_status": "reported",
                    "content": "Decision participation record.",
                    "reported_by": "caregiver-1",
                },
                {
                    "record_id": "person-voice-identity-observation",
                    "source_type": "assertions",
                    "field": "persons_voice.identity_individuality",
                    "person_voice_category": "identity_individuality",
                    "person_voice_attribution": {
                        "category": "identity_individuality",
                        "source_kind": "caregiver_observation",
                        "contributor_label": "Daughter",
                        "person_expression": "I have always loved gardening.",
                    },
                    "subject_type": "person",
                    "subject_id": "person-1",
                    "epistemic_status": "reported",
                    "content": "Gardening has been a long-standing interest.",
                    "reported_by": "caregiver-1",
                },
            ],
            "changes": [],
            "patterns": [],
            "preferences": [],
            "conflicts": [],
            "missing_information": [],
        },
        behavioral_intelligence={"status": "unavailable"},
    )
    item = result["personhood"]["decision_participation"][0]
    attribution = item["person_voice_attribution"]
    assert attribution["source_kind"] == "direct_expression"
    assert attribution["decision_under_consideration"] == "Whether to change the morning routine"
    assert attribution["person_expression"] == "I prefer the current routine."
    assert attribution["assent_inferred"] is False
    assert attribution["currentness"] == "not_established"
    identity_item = result["personhood"]["identity_and_individuality"][0]
    assert identity_item["person_voice_attribution"]["source_kind"] == "caregiver_observation"
    assert identity_item["person_voice_attribution"]["person_expression"] is None
    correction = result["correction_history"][0]
    assert correction["status"] == "superseded"
    assert correction["person_voice_attribution"]["source_kind"] == "caregiver_observation"
    assert correction["person_voice_attribution"]["person_expression"] is None



def test_caregiver_decision_support_response_preserves_lifecycle_and_outcome_linkage():
    from app.api.care_continuity import _caregiver_decision_support_projection

    result = _caregiver_decision_support_projection({
        "status": "partial",
        "history_complete": False,
        "decision_count": 8,
        "outcome_count": 7,
        "unlinked_outcome_count": 2,
        "follow_up_candidate_count": 1,
        "decisions": [
            {
                "decision_id": "decision-1",
                "title": "Try a familiar evening routine",
                "decision_text": "Use the familiar evening routine.",
                "lifecycle_status": "recorded",
                "outcome_status": "outcome_recorded",
                "decided_at": "2026-12-01T09:00:00+00:00",
                "recorded_at": "2026-12-01T09:10:00+00:00",
                "recorded_by": "caregiver-1",
            }
            for _ in range(8)
        ],
        "outcomes": [{
            "outcome_id": "outcome-1",
            "decision_id": "decision-1",
            "decision_link_status": "verified_same_person",
            "description": "A calmer evening was reported.",
            "observed_at": "2026-12-02T19:00:00+00:00",
            "recorded_at": "2026-12-02T20:00:00+00:00",
            "evidence_ids": ["evidence-1"],
        }],
        "follow_up_candidates": [{
            "decision_id": "decision-2",
            "title": "Review the new routine",
            "reason": "No outcome was found in the complete retrieved outcome history.",
            "caregiver_action": "Check whether an outcome needs to be recorded.",
        }],
        "source_coverage": {
            "decisions": "available",
            "decision_outcomes": "partial",
            "outcome_history_complete": False,
        },
        "interpretation_limit": "Timing does not establish causation.",
    })
    assert result["status"] == "partial"
    assert result["history_complete"] is False
    assert result["decision_count"] == 8
    assert result["follow_up_candidate_count"] == 1
    assert len(result["decisions"]) == 5
    assert result["decisions"][0]["record_id"] == "decision-1"
    assert result["decisions"][0]["event_time"] == "2026-12-01T09:00:00+00:00"
    assert result["outcomes"][0]["decision_link_status"] == "verified_same_person"
    assert result["outcomes"][0]["content"] == "A calmer evening was reported."
    assert result["follow_up_candidates"][0]["content"].startswith("No outcome was found")
    assert result["follow_up_candidates"][0]["caregiver_action"] == "Check whether an outcome needs to be recorded."
    assert result["source_coverage"]["outcome_history_complete"] is False



def test_person_understanding_preserves_explicit_person_voice_and_choice_attribution():
    result = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {"status": "unknown"},
            "evidence": [{
                "record_id": "voice-1",
                "source_type": "caregiver_observations",
                "content": "The person pointed to the family photo.",
                "person_voice_category": "choice_and_expression",
                "person_voice_attribution": {
                    "category": "choice_and_expression",
                    "communication_method": "pointing",
                    "support_used": "familiar photographs",
                    "participation": "selected one of two options",
                    "person_expression": "Pointed to the photograph of their sister.",
                    "decision_under_consideration": "Which family member to call.",
                    "relationship_to_wishes": "Consistent with previously expressed wish to speak with sister.",
                    "assent_inferred": True,
                    "unresolved_questions": ["Whether the person wanted a longer call."],
                },
            }],
            "changes": [],
            "patterns": [],
            "preferences": [],
            "conflicts": [],
            "missing_information": [],
        },
    )
    voice = result["personhood"]["voice_and_choice"][0]
    assert voice["record_id"] == "voice-1"
    assert voice["person_voice_attribution"]["communication_method"] == "pointing"
    assert voice["person_voice_attribution"]["support_used"] == "familiar photographs"
    assert voice["person_voice_attribution"]["assent_inferred"] is True
    assert voice["person_voice_attribution"]["unresolved_questions"] == [
        "Whether the person wanted a longer call."
    ]



def test_person_understanding_preserves_functional_follow_up_as_conversation_only():
    result = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "evidence": [],
            "changes": [],
            "patterns": [],
            "conflicts": [],
            "missing_information": [],
        },
        functional_independence={
            "person_id": "person-1",
            "retrieval_status": "available",
            "history_complete": True,
            "truncated": False,
            "profiles": [],
            "caregiver_follow_up_candidates": [{
                "activity": "bathing",
                "question": "Were these reports about the same occasion?",
                "reason": "Two source reports differ.",
                "priority": "important",
                "evidence_ids": ["e1", "e2"],
                "conversation_only": True,
                "persisted_question": False,
                "creates_task": False,
            }],
            "overall_interpretation": {
                "status": "evidence_available",
                "statement": "Explicit activity reports are available.",
                "unobserved_activities_are_unknown": True,
                "causation_assessed": False,
            },
        },
    )
    functional = result["functional_ability_intelligence"]
    assert functional["caregiver_follow_up_candidates"][0]["question"] == "Were these reports about the same occasion?"
    assert functional["caregiver_follow_up_candidates"][0]["persisted_question"] is False
    assert functional["follow_up_policy"]["maximum_questions_per_turn"] == 1



def test_companion_context_preserves_qualified_activity_baseline_and_measure_scope():
    from app.services.lcr_context import _prompt_safe_person_understanding

    projection = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "evidence": [],
            "changes": [],
            "patterns": [],
            "preferences": [],
            "conflicts": [],
            "missing_information": [],
        },
        functional_independence={
            "person_id": "person-1",
            "retrieval_status": "available",
            "history_complete": True,
            "truncated": False,
            "profiles": [{
                "activity": "bathing",
                "activity_label": "Bathing",
                "baseline": {
                    "level": "independent",
                    "label": "Does it without help",
                    "provisional": False,
                    "qualification": "coverage_qualified_personal_historical_baseline",
                    "baseline_id": "baseline-bathing-help",
                },
                "current": {
                    "assistance_required": "verbal_prompting",
                    "assistance_required_label": "Needs reminders or spoken guidance",
                },
                "change": "increased_assistance",
                "evidence_ids": ["current-evidence"],
                "measure_profiles": {
                    "assistance_required": {
                        "measure_label": "Help needed",
                        "change": "increased_assistance",
                        "baseline_qualification": "coverage_qualified_personal_historical_baseline",
                        "baseline": {
                            "level": "independent",
                            "label": "Does it without help",
                            "observed_at": "2026-10-01T00:00:00+00:00",
                            "baseline_id": "baseline-bathing-help",
                            "baseline_source": "derived_read_only_from_accepted_lcr_observations",
                            "coverage_limitations": ["Coverage is a caregiver-recorded statement, not continuous monitoring."],
                            "evidence_ids": ["baseline-evidence"],
                        },
                        "current": {
                            "level": "verbal_prompting",
                            "label": "Needs reminders or spoken guidance",
                            "observed_at": "2026-12-01T09:00:00+00:00",
                            "evidence_ids": ["current-evidence"],
                        },
                        "observations_compared": 3,
                        "same_time_disagreements": [],
                        "coverage": {"recorded_observation_days": 3, "span_days": 60},
                    },
                    "demonstrated_ability": {
                        "measure_label": "Ability shown",
                        "change": "insufficient_history",
                        "baseline_qualification": "provisional_first_recorded_observation",
                        "baseline": {"level": "independent", "label": "Does it without help"},
                        "current": {"level": "independent", "label": "Does it without help"},
                        "observations_compared": 1,
                        "same_time_disagreements": [],
                        "coverage": {"recorded_observation_days": 1, "span_days": 0},
                    },
                },
            }],
            "caregiver_follow_up_candidates": [{
                "activity": "bathing",
                "question": "Did the person start needing more help suddenly, or did it happen gradually?",
                "reason": "The recorded help-needed level is higher than the earliest available report.",
                "priority": "routine",
                "evidence_ids": ["current-evidence"],
                "conversation_only": True,
                "persisted_question": False,
                "creates_task": False,
            }],
            "overall_interpretation": {
                "status": "evidence_available",
                "statement": "The record contains explicit activity observations.",
                "unobserved_activities_are_unknown": True,
                "causation_assessed": False,
            },
        },
    )
    safe = _prompt_safe_person_understanding(projection)
    functional = safe["functional_ability_intelligence"]
    required = functional["profiles"][0]["measure_profiles"]["assistance_required"]
    ability = functional["profiles"][0]["measure_profiles"]["demonstrated_ability"]
    assert required["baseline"]["provisional"] is False
    assert required["baseline"]["qualification"] == "coverage_qualified_personal_historical_baseline"
    assert required["baseline"]["baseline_source"] == "derived_read_only_from_accepted_lcr_observations"
    assert required["baseline"]["coverage_limitations"]
    assert ability["baseline"]["provisional"] is True
    assert functional["caregiver_follow_up_candidates"][0]["persisted_question"] is False



def test_person_understanding_carries_source_coverage_aware_wellbeing_patterns():
    projection = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {},
        },
        wellbeing_intelligence={
            "status": "partial",
            "history_complete": False,
            "records_considered": 3,
            "observations": [{
                "record_id": "single-observation",
                "domain": "hydration",
                "attribute": "fluid_intake",
                "value": "250",
                "units": "ml",
                "evidence_ids": ["single-source"],
            }],
            "eligible_observations_count": 1,
            "patterns": [{
                "pattern_type": "wellbeing_domain_recurrence",
                "title": "Repeated eating or appetite observations",
                "reason": "More than one report was recorded on different days.",
                "evidence_ids": ["evidence-1", "evidence-2"],
                "record_count": 2,
            }],
            "interpretation_limit": "Only retrieved observations were checked.",
        },
    )
    physical = projection["dimensions"]["physical_condition"]
    assert projection["wellbeing_intelligence"]["status"] == "partial"
    assert physical["wellbeing_intelligence"]["history_complete"] is False
    assert physical["wellbeing_patterns"][0]["evidence_ids"] == ["evidence-1", "evidence-2"]
    assert set(physical["evidence_record_ids"]) == {"single-observation"}
    assert set(physical["wellbeing_evidence_ids"]) == {"evidence-1", "evidence-2", "single-source"}
    assert physical["wellbeing_record_count"] == 1
    assert physical["wellbeing_observations"][0]["record_id"] == "single-observation"
    assert physical["status"] == "partial"
    assert projection["status"] == "partial"
    assert projection["wellbeing_intelligence"]["retrieval_complete"] is False
    assert physical["wellbeing_intelligence"]["interpretation_limit"] == "Only retrieved observations were checked."



def test_companion_safe_projection_carries_only_bounded_wellbeing_evidence():
    from app.services.lcr_context import _prompt_safe_person_understanding

    safe = _prompt_safe_person_understanding({
        "engine_version": "person-understanding.test",
        "status": "partial",
        "dimensions": {},
        "wellbeing_intelligence": {
            "status": "partial",
            "history_complete": False,
            "eligible_observations_count": 1,
            "observations": [{
                "record_id": "single-fluid",
                "domain": "hydration",
                "attribute": "fluid_intake",
                "value": "250",
                "units": "ml",
                "evidence_ids": ["source-single"],
            }],
            "patterns": [{
                "title": "Repeated eating or appetite observations",
                "reason": "Reports were recorded on different days.",
                "pattern_type": "wellbeing_domain_recurrence",
                "wellbeing_domain": "nutrition",
                "record_count": 2,
                "evidence_ids": ["evidence-1", "evidence-2"],
                "records": [{
                    "record_id": "observation-1",
                    "attribute": "appetite",
                    "value": "reduced appetite",
                    "units": None,
                    "occurred_at": "2026-12-01T09:00:00+00:00",
                    "evidence_ids": ["evidence-1"],
                }],
            }],
            "interpretation_limit": "Only retrieved observations were checked.",
        },
    })
    assert safe["wellbeing_intelligence"]["status"] == "partial"
    assert safe["wellbeing_intelligence"]["eligible_observations_count"] == 1
    assert safe["wellbeing_intelligence"]["observations"][0]["record_id"] == "single-fluid"
    pattern = safe["wellbeing_intelligence"]["patterns"][0]
    assert pattern["evidence_ids"] == ["evidence-1", "evidence-2"]
    assert pattern["records"][0]["record_id"] == "observation-1"
    assert pattern["records"][0]["value"] == "reduced appetite"
    assert safe["wellbeing_intelligence"]["interpretation_limit"] == "Only retrieved observations were checked."



def test_complete_wellbeing_source_contributes_to_person_understanding_status():
    projection = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {
                "status": "available",
                "source_coverage": {"baseline_records": "empty"},
                "historical_baselines": [],
            },
        },
        wellbeing_intelligence={
            "status": "available",
            "history_complete": True,
            "records_considered": 2,
            "patterns": [{
                "pattern_type": "wellbeing_domain_recurrence",
                "title": "Repeated eating or appetite observations",
                "evidence_ids": ["evidence-a", "evidence-b"],
                "record_count": 2,
            }],
            "interpretation_limit": "Complete bounded observation review.",
        },
    )
    assert projection["status"] == "available"
    assert projection["wellbeing_intelligence"]["retrieval_complete"] is True
    assert projection["dimensions"]["physical_condition"]["status"] == "available"
    assert projection["dimensions"]["physical_condition"]["evidence_record_ids"] == []
    assert set(projection["dimensions"]["physical_condition"]["wellbeing_evidence_ids"]) == {
        "evidence-a", "evidence-b"
    }



def test_single_wellbeing_observation_populates_physical_condition_without_pattern():
    projection = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {},
        },
        wellbeing_intelligence={
            "status": "available",
            "history_complete": True,
            "records_considered": 1,
            "eligible_observations_count": 1,
            "observations": [{
                "record_id": "single-observation",
                "domain": "hydration",
                "attribute": "fluid_intake",
                "value": "250",
                "units": "ml",
                "evidence_ids": ["source-evidence"],
            }],
            "patterns": [],
            "interpretation_limit": "Complete bounded observation review.",
        },
    )
    physical = projection["dimensions"]["physical_condition"]
    assert physical["status"] == "available"
    assert physical["wellbeing_record_count"] == 1
    assert physical["wellbeing_patterns"] == []
    assert physical["evidence_record_ids"] == ["single-observation"]
    assert physical["wellbeing_evidence_ids"] == ["source-evidence"]



def test_opaque_subject_id_never_assigns_a_person_understanding_dimension():
    result = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
                "history_coverage": "complete",
            },
            "evidence": [{
                "record_id": "opaque-id",
                "subject_type": "custom_unmapped_subject",
                "subject_id": "sleep",
                "content": "A custom identifier, not a sleep observation.",
            }],
            "personal_baseline_understanding": {},
        },
        wellbeing_intelligence={"status": "available", "history_complete": True},
    )
    assert result["dimensions"]["physical_condition"]["status"] == "unknown"
    assert result["unclassified_records"][0]["record_id"] == "opaque-id"


def test_person_understanding_filters_explicit_foreign_person_rows_across_nested_projections():
    historical = {
        "retrieval_status": "available",
        "coverage": {
            "retrieval_scan_complete": True,
            "retrieval_projection_complete": True,
            "historical_projection_complete": True,
            "history_coverage": "complete",
        },
        "personal_baseline_understanding": {},
        "relationships": [
            {"record_id": "own-relationship", "person_id": "person-1"},
            {"record_id": "foreign-relationship", "person_id": "person-2"},
        ],
        "decision_support": {
            "status": "available",
            "decisions": [
                {"decision_id": "own-decision", "person_id": "person-1"},
                {"decision_id": "foreign-decision", "person_id": "person-2"},
            ],
            "outcomes": [
                {"outcome_id": "own-outcome", "person_id": "person-1"},
                {"outcome_id": "foreign-outcome", "person_id": "person-2"},
            ],
            "follow_up_candidates": [
                {"record_id": "own-followup", "person_id": "person-1"},
                {"record_id": "foreign-followup", "person_id": "person-2"},
            ],
        },
    }
    behavioural = {
        "status": "available",
        "suspected_context_associations": [
            {"record_id": "own-association", "person_id": "person-1"},
            {"record_id": "foreign-association", "person_id": "person-2"},
        ],
        "possible_physical_or_medical_contributors": [
            {"record_id": "own-contributor", "person_id": "person-1"},
            {"record_id": "foreign-contributor", "person_id": "person-2"},
        ],
    }
    functional = {
        "person_id": "person-1",
        "retrieval_status": "available",
        "history_complete": True,
        "profiles": [
            {"activity": "dressing", "person_id": "person-1"},
            {"activity": "bathing", "person_id": "person-2"},
        ],
        "caregiver_follow_up_candidates": [
            {"activity": "dressing", "person_id": "person-1"},
            {"activity": "bathing", "person_id": "person-2"},
        ],
        "preserved_abilities": [
            {"activity": "walking", "person_id": "person-1"},
            {"activity": "cooking", "person_id": "person-2"},
        ],
    }
    wellbeing = {
        "status": "available",
        "history_complete": True,
        "observations": [
            {"record_id": "own-wellbeing", "person_id": "person-1"},
            {"record_id": "foreign-wellbeing", "person_id": "person-2"},
        ],
        "patterns": [
            {
                "record_id": "own-pattern",
                "person_id": "person-1",
                "records": [
                    {"record_id": "own-pattern-row", "person_id": "person-1"},
                    {"record_id": "foreign-pattern-row", "person_id": "person-2"},
                ],
            },
            {"record_id": "foreign-pattern", "person_id": "person-2"},
        ],
    }
    projection = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding=historical,
        behavioral_intelligence=behavioural,
        functional_independence=functional,
        wellbeing_intelligence=wellbeing,
    )
    assert [row["record_id"] for row in projection["relationships"]["source_relationships"]] == ["own-relationship"]
    assert [row["decision_id"] for row in projection["care_support_considerations"]["recorded_decisions"]] == ["own-decision"]
    assert [row["outcome_id"] for row in projection["care_support_considerations"]["reported_outcomes"]] == ["own-outcome"]
    assert [row["record_id"] for row in projection["care_support_considerations"]["follow_up_candidates"]] == ["own-followup"]
    assert [row["record_id"] for row in projection["relationships"]["suspected_context_associations"]] == ["own-association"]
    assert [row["record_id"] for row in projection["relationships"]["possible_physical_or_medical_contributors"]] == ["own-contributor"]
    assert [row["activity"] for row in projection["functional_ability_intelligence"]["profiles"]] == ["dressing"]
    assert [row["activity"] for row in projection["functional_ability_intelligence"]["preserved_abilities"]] == ["walking"]
    assert [row["record_id"] for row in projection["wellbeing_intelligence"]["observations"]] == ["own-wellbeing"]
    assert [row["record_id"] for row in projection["wellbeing_intelligence"]["patterns"]] == ["own-pattern"]
    assert [row["record_id"] for row in projection["wellbeing_intelligence"]["patterns"][0]["records"]] == ["own-pattern-row"]
    assert "foreign-" not in str(projection)
    # The composer must not mutate caller-owned retrieval objects.
    assert len(wellbeing["patterns"][0]["records"]) == 2



def test_claim_type_and_assertion_kind_contribute_explicit_dimension_classification():
    result = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "evidence": [
                {
                    "record_id": "sleep-claim",
                    "claim_type": "sleep",
                    "content": "Sleep was interrupted.",
                },
                {
                    "record_id": "mobility-assertion",
                    "assertion_kind": "mobility_assistance_required",
                    "content": "Help was needed during a transfer.",
                },
            ],
            "personal_baseline_understanding": {},
        },
        wellbeing_intelligence={"status": "available", "history_complete": True},
    )
    assert result["dimensions"]["physical_condition"]["evidence"][0]["record_id"] == "sleep-claim"
    assert result["dimensions"]["mobility"]["evidence"][0]["record_id"] == "mobility-assertion"
    assert result["dimensions"]["daily_function_independence"]["evidence"][0]["record_id"] == "mobility-assertion"



def test_person_understanding_dependency_version_vector_is_deterministic_and_content_free():
    historical = {
        "retrieval_status": "available",
        "coverage": {
            "retrieval_scan_complete": True,
            "retrieval_projection_complete": True,
            "historical_projection_complete": True,
            "history_coverage": "complete",
        },
        "reproducibility": {
            "algorithm_version": "historical-understanding.test",
            "source_snapshot_sha256": "a" * 64,
            "source_manifest": {
                "assertions": {
                    "status": "available",
                    "record_count": 2,
                    "sha256": "b" * 64,
                    "records": [{"record_id": "private-id", "sha256": "c" * 64}],
                },
            },
        },
        "personal_baseline_understanding": {},
        "evidence": [{
            "record_id": "evidence-1",
            "subject_type": "mobility",
            "content": "PRIVATE CARE DETAIL THAT MUST NOT APPEAR IN THE MANIFEST",
        }],
    }
    functional = {
        "person_id": "person-1",
        "version": "functional-independence.test",
        "retrieval_status": "available",
        "history_complete": True,
        "profiles": [],
    }
    wellbeing = {
        "version": "wellbeing.test",
        "status": "available",
        "history_complete": True,
        "observations": [],
        "patterns": [],
    }
    kwargs = {
        "person_id": "person-1",
        "historical_understanding": historical,
        "functional_independence": functional,
        "wellbeing_intelligence": wellbeing,
    }
    first = build_person_understanding_projection(**kwargs)
    second = build_person_understanding_projection(**kwargs)
    first_manifest = first["dependency_manifest"]
    assert first["engine_version"] == "person-understanding.v15-trajectory-status-order"
    assert first["policy_version"] == "person-understanding-policy.v1"
    assert first_manifest["version_vector"]["person_understanding_engine"] == "person-understanding.v15-trajectory-status-order"
    assert first_manifest["version_vector"]["person_understanding_policy"] == "person-understanding-policy.v1"
    assert first_manifest["version_vector"]["personal_monitoring_taxonomy"] == "personal-monitoring-taxonomy.v4-personhood-namespaced-fields"
    assert first_manifest["snapshot_kind"] == "ephemeral_retrieval_version_vector"
    assert first_manifest["status"] == "complete"
    assert first_manifest["version_vector"]["personal_monitoring_taxonomy"] == "personal-monitoring-taxonomy.v3-functional-subjects"
    assert first_manifest["dependency_snapshot_sha256"] == second["dependency_manifest"]["dependency_snapshot_sha256"]
    other_caregiver = build_person_understanding_projection(
        **{**kwargs, "caregiver_id": "caregiver-2"}
    )
    other_person = build_person_understanding_projection(
        **{**kwargs, "person_id": "person-2"}
    )
    assert other_caregiver["dependency_manifest"]["dependency_snapshot_sha256"] != first_manifest["dependency_snapshot_sha256"]
    assert other_person["dependency_manifest"]["dependency_snapshot_sha256"] != first_manifest["dependency_snapshot_sha256"]
    assert "caregiver-2" not in str(other_caregiver["dependency_manifest"])
    assert "person-2" not in str(other_person["dependency_manifest"])
    assert first_manifest["historical_sources"]["assertions"]["sha256"] == "b" * 64
    assert "PRIVATE CARE DETAIL" not in str(first_manifest)
    assert "private-id" not in str(first_manifest)

    changed_history = {
        **historical,
        "evidence": [{
            "record_id": "evidence-1",
            "subject_type": "mobility",
            "content": "A corrected source detail.",
        }],
    }
    changed = build_person_understanding_projection(
        **{**kwargs, "historical_understanding": changed_history}
    )
    assert changed["dependency_manifest"]["dependency_snapshot_sha256"] != first_manifest["dependency_snapshot_sha256"]



def test_partial_baseline_source_prevents_available_person_understanding_status():
    projection = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
                "history_coverage": "complete",
            },
            "personal_baseline_understanding": {
                "status": "partial",
                "source_coverage": {"baseline_records": "partial"},
                "historical_baselines": [],
            },
        },
        wellbeing_intelligence={"status": "available", "history_complete": True},
    )
    assert projection["status"] == "partial"
    assert projection["quality"]["retrieval_complete"] is False
    assert projection["quality"]["baseline_retrieval_complete"] is False
    assert projection["quality"]["baseline_source_status"] == "partial"



def test_companion_person_understanding_quality_keeps_baseline_source_incompleteness():
    from app.services.lcr_context import _prompt_safe_person_understanding

    safe = _prompt_safe_person_understanding({
        "engine_version": "person-understanding.test",
        "status": "partial",
        "dimensions": {},
        "quality": {
            "retrieval_complete": False,
            "baseline_retrieval_complete": False,
            "baseline_source_status": "partial",
            "behavioural_retrieval_complete": False,
            "history_coverage": "complete",
        },
    })
    assert safe["quality"]["retrieval_complete"] is False
    assert safe["quality"]["baseline_retrieval_complete"] is False
    assert safe["quality"]["baseline_source_status"] == "partial"
    assert safe["quality"]["behavioural_retrieval_complete"] is False



def test_person_voice_preserves_historical_words_but_never_treats_them_as_current_wishes():
    result = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {"status": "unknown"},
            "evidence": [
                {
                    "record_id": "historical-voice",
                    "field": "persons_voice.expressed_wishes",
                    "person_voice_attribution": {
                        "source_kind": "historical_person_statement",
                        "person_expression": "I want to remain in my own home.",
                        "communication_certainty": "reported_by_daughter",
                    },
                },
                {
                    "record_id": "ai-voice",
                    "field": "persons_voice.expressed_wishes",
                    "content": "AI-INFERRED WISH MUST NOT LEAK THROUGH GENERIC EVIDENCE CONTENT.",
                    "person_voice_attribution": {
                        "source_kind": "ai_interpretation",
                        "person_expression": "The person probably wants to remain at home.",
                    },
                },
                {
                    "record_id": "unknown-voice",
                    "field": "persons_voice.expressed_wishes",
                    "person_voice_attribution": {
                        "source_kind": "invented_source_kind",
                        "person_expression": "Unverified words.",
                    },
                },
            ],
        },
        wellbeing_intelligence={"status": "available", "history_complete": True},
    )
    by_id = {
        row["record_id"]: row
        for row in result["personhood"]["voice_and_choice"]
    }
    historical_voice = by_id["historical-voice"]["person_voice_attribution"]
    assert historical_voice["person_expression"] == "I want to remain in my own home."
    assert historical_voice["currentness"] == "historical_not_current"
    assert historical_voice["wording_status"] == "historical_person_words_not_independently_verified"
    assert historical_voice["communication_certainty"] == "reported_by_daughter"
    ai_voice = by_id["ai-voice"]["person_voice_attribution"]
    assert ai_voice["person_expression"] is None
    assert ai_voice["wording_status"] == "ai_generated_inference_not_person_expression"
    assert ai_voice["content"] == ""
    assert "AI-INFERRED WISH MUST NOT LEAK" not in str(result)
    unknown_voice = by_id["unknown-voice"]["person_voice_attribution"]
    assert unknown_voice["source_kind"] == "unknown"
    assert unknown_voice["person_expression"] is None



def test_caregiver_api_preserves_person_voice_currentness_and_wording_status():
    from app.api.care_continuity import _caregiver_person_understanding_projection

    projection = _caregiver_person_understanding_projection({
        "engine_version": "person-understanding.test",
        "policy_version": "person-understanding-policy.v1",
        "person_id": "person-1",
        "status": "partial",
        "dimensions": {},
        "personhood": {
            "voice_and_choice": [
                {
                    "record_id": "historical-voice",
                    "person_voice_attribution": {
                        "source_kind": "historical_person_statement",
                        "person_expression": "I want to remain at home.",
                        "currentness": "historical_not_current",
                        "wording_status": "historical_person_words_not_independently_verified",
                        "communication_certainty": "reported_by_family",
                    },
                },
                {
                    "record_id": "ai-voice",
                    "person_voice_attribution": {
                        "source_kind": "ai_interpretation",
                        "person_expression": None,
                        "currentness": "not_established",
                        "wording_status": "ai_generated_inference_not_person_expression",
                    },
                },
            ],
        },
    })
    assert projection["policy_version"] == "person-understanding-policy.v1"
    historical, ai = projection["personhood"]["voice_and_choice"]
    assert historical["person_voice_attribution"]["currentness"] == "historical_not_current"
    assert historical["person_voice_attribution"]["wording_status"] == "historical_person_words_not_independently_verified"
    assert historical["person_voice_attribution"]["communication_certainty"] == "reported_by_family"
    assert ai["person_voice_attribution"]["person_expression"] is None
    assert ai["person_voice_attribution"]["wording_status"] == "ai_generated_inference_not_person_expression"



def test_behavioral_source_truncation_makes_mood_dimension_and_projection_partial():
    projection = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
                "history_coverage": "complete",
            },
            "personal_baseline_understanding": {
                "status": "unknown",
                "source_coverage": {"baseline_records": "available"},
            },
            "evidence": [{
                "record_id": "mood-report",
                "subject_type": "mood_behaviour",
                "content": "A caregiver recorded a change in mood.",
            }],
        },
        behavioral_intelligence={
            "status": "evidence_bounded_assessment",
            "behavioural_findings": [],
            "coverage_and_uncertainty": {
                "source_observation_count": 2000,
                "eligible_behaviour_observation_count": 1400,
                "source_scan_truncated": True,
                "observation_coverage": "unknown",
            },
        },
        wellbeing_intelligence={"status": "available", "history_complete": True},
    )
    assert projection["status"] == "partial"
    assert projection["dimensions"]["mood_behaviour"]["status"] == "partial"
    assert projection["quality"]["behavioural_history_truncated"] is True
    assert projection["dependency_manifest"]["status"] == "partial"
    assert projection["quality"]["behavioural_observation_count"] == 2000
    assert "analysis limit" in projection["dimensions"]["mood_behaviour"]["interpretation_limit"]



def test_companion_person_understanding_does_not_expose_raw_caregiver_identifiers():
    from app.services.lcr_context import _prompt_safe_person_understanding

    safe = _prompt_safe_person_understanding({
        "engine_version": "person-understanding.test",
        "status": "available",
        "dimensions": {},
        "personhood": {
            "reported_context": [{
                "record_id": "perspective-1",
                "reported_by": "caregiver-secret-id",
                "reporter_attributed": True,
                "content": "Prefers a quiet morning.",
            }],
        },
    })
    record = safe["personhood"]["reported_context"][0]
    assert record["reporter_attributed"] is True
    assert "reported_by" not in record
    assert "caregiver-secret-id" not in str(safe)



def test_labelled_person_understanding_domain_assignment_benchmark():
    """Small deterministic contract corpus; not a substitute for caregiver-labelled field data."""
    cases = [
        ("physical", {"subject_type": "sleep"}, {"physical_condition"}),
        ("cognitive", {"field": "cognitive_memory"}, {"cognitive_memory"}),
        ("behaviour", {"claim_type": "agitation"}, {"mood_behaviour"}),
        ("mobility", {"event_type": "fall"}, {"mobility"}),
        ("daily_function", {"assertion_kind": "bathing"}, {"daily_function_independence"}),
        ("treatment", {"attribute": "medication_refusal"}, {"treatment_health"}),
        ("lived_experience", {"claim_type": "hobby"}, {"lived_experience"}),
        ("personhood", {"assertion_kind": "identity_individuality"}, {"lived_experience"}),
        ("priorities", {"claim_type": "personal_priorities"}, {"lived_experience"}),
        ("decision_participation", {"field": "decision_participation"}, {"lived_experience"}),
        ("daily_routines", {"claim_type": "daily_routines"}, {"daily_function_independence", "lived_experience"}),
        ("voice_choice", {"claim_type": "choice_and_expression"}, {"lived_experience"}),
        ("multi_domain", {"subject_type": "mobility_assistance_required"}, {"mobility", "daily_function_independence"}),
        ("unknown", {"subject_type": "unmapped_future_category", "subject_id": "sleep"}, set()),
    ]
    expected = {record_id: dimensions for record_id, _row, dimensions in cases}
    evidence = [
        {"record_id": record_id, **row}
        for record_id, row, _dimensions in cases
    ]
    projection = build_person_understanding_projection(
        person_id="person-benchmark",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {"status": "unknown"},
            "evidence": evidence,
        },
        wellbeing_intelligence={"status": "available", "history_complete": True},
    )
    actual = {
        record_id: {
            dimension
            for dimension, data in projection["dimensions"].items()
            for record in data["evidence"]
            if record["record_id"] == record_id
        }
        for record_id, _row, _dimensions in cases
    }
    for record_id, expected_dimensions in expected.items():
        assert actual[record_id] == expected_dimensions, record_id
    unclassified_ids = {
        row["record_id"] for row in projection["unclassified_records"]
    }
    assert unclassified_ids == {"unknown"}
    mapped_expected = sum(len(value) for value in expected.values())
    mapped_actual = sum(len(value) for value in actual.values())
    assert mapped_actual == mapped_expected



def test_behavioural_findings_are_assigned_to_their_actual_personal_domains():
    findings = [
        {"record_id": "sleep", "category": "sleep_behaviour"},
        {"record_id": "wandering", "category": "wandering"},
        {"record_id": "withdrawal", "category": "social_withdrawal_or_change"},
        {"record_id": "personal-care", "category": "personal_care_resistance"},
        {"record_id": "confusion", "category": "confusion_disorientation"},
        {"record_id": "repeated-questions", "category": "repetitive_questions"},
        {"record_id": "anxiety", "category": "anxiety_fear"},
        {"record_id": "distress", "category": "distress"},
        {"record_id": "restlessness", "category": "restlessness"},
        {"record_id": "unusual", "category": "unusual_behaviour"},
        {"record_id": "unknown", "category": "future_unmapped_behaviour"},
    ]
    projection = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {"status": "unknown"},
        },
        behavioral_intelligence={
            "status": "available",
            "behavioural_findings": findings,
            "coverage_and_uncertainty": {"source_scan_truncated": False},
        },
        wellbeing_intelligence={"status": "available", "history_complete": True},
    )
    def ids(dimension):
        return {
            row["record_id"]
            for row in projection["dimensions"][dimension]["behavioural_findings"]
        }
    assert ids("physical_condition") == {"sleep"}
    assert ids("mood_behaviour") == {
        "wandering", "withdrawal", "personal-care", "anxiety",
        "distress", "restlessness", "unusual",
    }
    assert ids("mobility") == {"wandering"}
    assert ids("lived_experience") == {"withdrawal"}
    assert ids("daily_function_independence") == {"personal-care"}
    assert ids("cognitive_memory") == {"confusion", "repeated-questions"}
    assert "unknown" in {
        row["record_id"] for row in projection["unclassified_records"]
    }



def test_personhood_only_evidence_is_not_reported_as_no_understanding():
    projection = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
                "history_coverage": "complete",
            },
            "personal_baseline_understanding": {
                "status": "unknown",
                "source_coverage": {"baseline_records": "available"},
            },
            "evidence": [{
                "record_id": "identity-only",
                "source_type": "assertions",
                "assertion_kind": "identity_individuality",
                "field": "person_profile.identity_individuality",
                "content": "Enjoys gardening and jazz.",
            }],
        },
        wellbeing_intelligence={"status": "available", "history_complete": True},
    )
    assert projection["status"] == "available"
    assert projection["quality"]["personhood_record_count"] == 1
    assert projection["personhood"]["identity_and_individuality"][0]["record_id"] == "identity-only"
    assert projection["dimensions"]["lived_experience"]["status"] == "available"
    assert all(
        dimension["status"] == "unknown"
        for name, dimension in projection["dimensions"].items()
        if name != "lived_experience"
    )



def test_unavailable_behavioural_source_prevents_available_person_understanding():
    projection = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {"status": "unknown"},
        },
        behavioral_intelligence={
            "status": "unavailable",
            "behavioural_findings": [],
            "coverage_and_uncertainty": {"observation_coverage": "unknown"},
        },
        wellbeing_intelligence={"status": "available", "history_complete": True},
    )
    assert projection["status"] == "partial"
    assert projection["quality"]["behavioural_retrieval_complete"] is False
    assert projection["dependency_manifest"]["status"] == "partial"

    missing_status = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {"status": "unknown"},
        },
        behavioral_intelligence={},
        wellbeing_intelligence={"status": "available", "history_complete": True},
    )
    assert missing_status["status"] == "partial"
    assert missing_status["quality"]["behavioural_retrieval_complete"] is False

    missing_coverage = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {"status": "unknown"},
        },
        behavioral_intelligence={"status": "evidence_bounded_assessment"},
        wellbeing_intelligence={"status": "available", "history_complete": True},
    )
    assert missing_coverage["status"] == "partial"
    assert missing_coverage["quality"]["behavioural_retrieval_complete"] is False


def test_companion_safe_person_voice_keeps_historical_and_ai_interpretation_labels():
    from app.services.lcr_context import _prompt_safe_person_understanding

    projection = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {"status": "unknown"},
            "evidence": [
                {
                    "record_id": "historical-voice",
                    "field": "persons_voice.expressed_wishes",
                    "person_voice_attribution": {
                        "source_kind": "historical_person_statement",
                        "person_expression": "I want to remain at home.",
                        "communication_certainty": "reported_by_family",
                    },
                },
                {
                    "record_id": "ai-voice",
                    "field": "persons_voice.expressed_wishes",
                    "person_voice_attribution": {
                        "source_kind": "ai_interpretation",
                        "person_expression": "The person probably wants to remain at home.",
                    },
                },
            ],
        },
        wellbeing_intelligence={"status": "available", "history_complete": True},
    )
    safe = _prompt_safe_person_understanding(projection)
    assert safe["policy_version"] == "person-understanding-policy.v1"
    by_id = {
        row["record_id"]: row["person_voice_attribution"]
        for row in safe["personhood"]["voice_and_choice"]
    }
    assert by_id["historical-voice"]["currentness"] == "historical_not_current"
    assert by_id["historical-voice"]["wording_status"] == "historical_person_words_not_independently_verified"
    assert by_id["historical-voice"]["communication_certainty"] == "reported_by_family"
    assert by_id["ai-voice"]["person_expression"] is None
    assert by_id["ai-voice"]["wording_status"] == "ai_generated_inference_not_person_expression"



def test_caregiver_api_preserves_reporter_attribution_without_exposing_caregiver_ids():
    from app.api.care_continuity import _caregiver_person_understanding_projection

    projection = _caregiver_person_understanding_projection({
        "engine_version": "person-understanding.test",
        "person_id": "person-1",
        "status": "available",
        "dimensions": {},
        "personhood": {
            "reported_context": [{
                "record_id": "context-1",
                "content": "Prefers a quiet morning.",
                "reported_by": "caregiver-private-account-id",
                "reporter_attributed": True,
            }],
        },
    })
    record = projection["personhood"]["reported_context"][0]
    assert record["reporter_attributed"] is True
    assert "reported_by" not in record
    assert "caregiver-private-account-id" not in str(projection)



def test_person_understanding_reports_source_attribution_without_caregiver_identifier():
    projection = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {"status": "unknown"},
            "evidence": [{
                "record_id": "caregiver-authored-context",
                "person_id": "person-1",
                "source_type": "caregiver_perspectives",
                "caregiver_id": "private-caregiver-id",
                "claim_type": "daily_routines",
                "field": "person_profile.daily_routines",
                "content": "Prefers a quiet morning.",
            }],
        },
        wellbeing_intelligence={"status": "available", "history_complete": True},
    )
    record = projection["personhood"]["daily_routines"][0]
    assert record["reporter_attributed"] is True
    assert "reported_by" not in record
    assert "caregiver_id" not in record
    assert "private-caregiver-id" not in str(record)



def test_person_understanding_dependency_fingerprint_ignores_retrieval_clock_noise():
    historical = {
        "as_of": "2026-12-09T01:00:00+00:00",
        "retrieval_status": "available",
        "coverage": {
            "retrieval_scan_complete": True,
            "retrieval_projection_complete": True,
            "historical_projection_complete": True,
            "history_coverage": "complete",
        },
        "personal_baseline_understanding": {
            "status": "unknown",
            "source_coverage": {"baseline_records": "available"},
        },
        "evidence": [{"record_id": "one", "subject_type": "mobility", "content": "Uses a cane."}],
        "reproducibility": {
            "generated_at": "2026-12-09T01:00:00+00:00",
            "source_snapshot_sha256": "d" * 64,
            "source_manifest": {},
        },
    }
    functional = {
        "person_id": "person-1",
        "version": "functional.test",
        "as_of": "2026-12-09T01:00:00+00:00",
        "retrieval_status": "available",
        "history_complete": True,
        "profiles": [],
    }
    wellbeing = {
        "version": "wellbeing.test",
        "as_of": "2026-12-09T01:00:00+00:00",
        "status": "available",
        "history_complete": True,
        "observations": [],
        "patterns": [],
    }
    behavioural = {
        "version": "behaviour.test",
        "as_of": "2026-12-09T01:00:00+00:00",
        "status": "evidence_bounded_assessment",
        "coverage_and_uncertainty": {"source_scan_truncated": False},
        "behavioural_findings": [],
    }
    def fingerprint(h, f, w, b):
        return build_person_understanding_projection(
            person_id="person-1",
            historical_understanding=h,
            functional_independence=f,
            wellbeing_intelligence=w,
            behavioral_intelligence=b,
            caregiver_id="caregiver-1",
        )["dependency_manifest"]["dependency_snapshot_sha256"]

    first = fingerprint(historical, functional, wellbeing, behavioural)
    same_day = fingerprint(
        {**historical, "as_of": "2026-12-09T23:59:00+00:00",
         "reproducibility": {**historical["reproducibility"], "generated_at": "2026-12-09T23:59:00+00:00"}},
        {**functional, "as_of": "2026-12-09T23:58:00+00:00"},
        {**wellbeing, "as_of": "2026-12-09T23:57:00+00:00"},
        {**behavioural, "as_of": "2026-12-09T23:56:00+00:00"},
    )
    next_day = fingerprint(
        {**historical, "as_of": "2026-12-10T00:01:00+00:00"},
        {**functional, "as_of": "2026-12-10T00:01:00+00:00"},
        {**wellbeing, "as_of": "2026-12-10T00:01:00+00:00"},
        {**behavioural, "as_of": "2026-12-10T00:01:00+00:00"},
    )
    assert same_day == first
    assert next_day != first



def test_person_understanding_rejects_foreign_top_level_source_projections():
    projection = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "person_id": "person-2",
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
            },
            "personal_baseline_understanding": {"status": "available"},
            "evidence": [{
                "record_id": "foreign-history-row-without-person-id",
                "subject_type": "mobility",
                "content": "Foreign person's private mobility detail.",
            }],
        },
        behavioral_intelligence={
            "person_id": "person-2",
            "status": "evidence_bounded_assessment",
            "behavioural_findings": [{
                "record_id": "foreign-behaviour",
                "category": "agitation",
                "content": "Foreign person's private behaviour detail.",
            }],
            "coverage_and_uncertainty": {"source_scan_truncated": False},
        },
        wellbeing_intelligence={"status": "available", "history_complete": True},
    )
    assert projection["status"] == "partial"
    assert projection["quality"]["retrieval_complete"] is False
    assert projection["quality"]["behavioural_retrieval_complete"] is False
    assert "foreign-history-row-without-person-id" not in str(projection)
    assert "foreign-behaviour" not in str(projection)
    assert "Foreign person's private" not in str(projection)



def test_ai_person_voice_interpretation_alone_does_not_establish_person_understanding():
    projection = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
                "history_coverage": "complete",
            },
            "personal_baseline_understanding": {
                "status": "unknown",
                "source_coverage": {"baseline_records": "available"},
            },
            "evidence": [{
                "record_id": "ai-only-voice",
                "person_id": "person-1",
                "source_type": "assertions",
                "claim_type": "choice_and_expression",
                "content": "The person probably prefers to stay at home.",
                "person_voice_attribution": {
                    "source_kind": "ai_interpretation",
                    "person_expression": "The person probably prefers to stay at home.",
                },
            }],
        },
        wellbeing_intelligence={"status": "available", "history_complete": True},
    )
    assert projection["status"] == "unknown"
    assert projection["quality"]["personhood_record_count"] == 0
    assert all(
        dimension["status"] == "unknown"
        for dimension in projection["dimensions"].values()
    )
    ai_voice = projection["personhood"]["voice_and_choice"][0]
    assert ai_voice["person_voice_attribution"]["wording_status"] == "ai_generated_inference_not_person_expression"
    assert ai_voice["person_voice_attribution"]["person_expression"] is None
    assert ai_voice["content"] == ""


def test_companion_prompt_preserves_functional_currentness_gap_separately_from_history_truncation():
    from app.services.lcr_context import format_lcr_context_for_prompt

    prompt = format_lcr_context_for_prompt({
        "schema_status": "available",
        "history_coverage": "complete",
        "sources": {},
        "person_understanding": {
            "engine_version": "person-understanding.test",
            "policy_version": "test",
            "status": "partial",
            "dimensions": {},
            "personhood": {},
            "quality": {"retrieval_complete": True},
            "functional_ability_intelligence": {
                "status": "partial",
                "retrieval_status": "partial_currentness_unavailable",
                "history_complete": False,
                "history_truncated": False,
                "currentness_check_complete": False,
                "profiles": [],
                "caregiver_follow_up_candidates": [],
                "overall_interpretation": "Accepted assertion sources could not be checked for correction/currentness.",
                "unobserved_activities_are_unknown": True,
                "causation_assessed": False,
            },
        },
    })
    assert '"retrieval_status":"partial_currentness_unavailable"' in prompt
    assert '"history_truncated":false' in prompt
    assert '"currentness_check_complete":false' in prompt
    assert "could not be checked for correction/currentness" in prompt



def test_person_understanding_integrates_same_person_longitudinal_trajectory_candidates():
    projection = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "available",
            "coverage": {
                "history_coverage": "complete",
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
                "truncated_sections": [],
            },
            "personal_baseline_understanding": {"status": "unknown"},
            "evidence": [{
                "record_id": "sleep-day-1", "source_type": "events",
                "subject_type": "person", "subject_id": "person-1",
                "field": "sleep", "content": "Sleeping much more than usual.",
                "event_time": "2026-12-01", "event_time_precision": "date",
                "epistemic_status": "reported",
            }],
            "trajectory_candidates": [
                {
                    "subject_type": "person", "subject_id": "person-1",
                    "status": "multi_domain_change_window_candidate",
                    "direction": "mixed_or_uncertain",
                    "direction_basis": "explicit_direction_changed_over_time",
                    "direction_sequence": [
                        {"event_day": "2026-12-01", "reported_directions": ["improvement"]},
                        {"event_day": "2026-12-21", "reported_directions": ["worsening"]},
                    ],
                    "direction_sequence_count": 2,
                    "direction_sequence_truncated": False,
                    "start_event_day": "2026-12-01", "end_event_day": "2026-12-21",
                    "event_day_span": 20, "maximum_adjacent_gap_days": 14,
                    "maximum_window_span_days": 90,
                    "distinct_event_days": 3,
                    "distinct_attributes": ["appetite", "mobility", "sleep"],
                    "supporting_record_ids": ["sleep-day-1", "appetite-day-2", "mobility-day-3"],
                    "supporting_records": [{
                        "record_id": "sleep-day-1", "source_type": "events",
                        "attribute": "sleep", "content": "Sleeping much more than usual.",
                        "event_day": "2026-12-01", "event_time_precision": "date",
                        "epistemic_status": "reported", "information_status": "reported",
                        "reporter_attributed": True,
                    }],
                    "relationship_established": False,
                    "causation_established": False,
                },
                {
                    "subject_type": "person", "subject_id": "another-person",
                    "status": "multi_domain_change_window_candidate",
                    "supporting_record_ids": ["wrong-person-source"],
                },
            ],
        },
        wellbeing_intelligence={"status": "available", "history_complete": True},
    )
    trajectory = projection["longitudinal_trajectory_understanding"]
    assert trajectory["status"] == "available"
    assert trajectory["history_complete"] is True
    assert trajectory["candidate_count"] == 1
    assert trajectory["candidates"][0]["supporting_record_ids"] == [
        "sleep-day-1", "appetite-day-2", "mobility-day-3",
    ]
    assert trajectory["candidates"][0]["direction"] == "mixed_or_uncertain"
    assert trajectory["candidates"][0]["direction_sequence"] == [
        {"event_day": "2026-12-01", "reported_directions": ["improvement"]},
        {"event_day": "2026-12-21", "reported_directions": ["worsening"]},
    ]
    assert trajectory["candidates"][0]["direction_sequence_count"] == 2
    assert trajectory["candidates"][0]["direction_sequence_truncated"] is False
    assert trajectory["candidates"][0]["relationship_established"] is False
    assert trajectory["candidates"][0]["causation_established"] is False
    assert "another-person" not in str(trajectory)
    trajectory_quality = projection["quality"]["trajectory_projection"]
    assert trajectory_quality["status"] == "complete"
    assert trajectory_quality["authenticated_subject_scope_applied"] is True
    assert trajectory_quality["out_of_scope_candidates_excluded"] == 1
    assert trajectory_quality["source_truth_independently_verified"] is False
    assert trajectory_quality["clinical_accuracy_validated"] is False
    assert trajectory_quality["causation_assessed"] is False


def test_trajectory_completeness_is_not_downgraded_by_unrelated_evidence_projection_truncation():
    projection = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "insufficient",
            "coverage": {
                "history_coverage": "complete",
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": False,
                "missing_required_sources": [],
                "projection_counts": {"trajectory_candidates": 1},
                "truncated_sections": ["evidence"],
            },
            "personal_baseline_understanding": {"status": "unknown"},
            "evidence": [],
            "trajectory_candidates": [{
                "subject_type": "person",
                "subject_id": "person-1",
                "status": "multi_domain_change_window_candidate",
                "direction": "not_established",
                "supporting_record_ids": ["sleep-1", "appetite-2"],
                "distinct_attributes": ["appetite", "sleep"],
                "relationship_established": False,
                "causation_established": False,
            }],
        },
        wellbeing_intelligence={"status": "available", "history_complete": True},
    )
    trajectory = projection["longitudinal_trajectory_understanding"]
    assert trajectory["status"] == "available"
    assert trajectory["history_complete"] is True
    assert trajectory["truncated"] is False
    assert trajectory["candidate_count"] == 1


def test_person_understanding_marks_trajectory_projection_partial_when_history_is_incomplete():
    projection = build_person_understanding_projection(
        person_id="person-1",
        historical_understanding={
            "retrieval_status": "insufficient",
            "coverage": {
                "history_coverage": "partial",
                "retrieval_scan_complete": False,
                "retrieval_projection_complete": False,
                "historical_projection_complete": True,
                "projection_counts": {"trajectory_candidates": 13},
                "projection_limits": {"trajectory_candidates": 12},
                "truncated_sections": ["trajectory_candidates"],
            },
            "trajectory_candidates": [{
                "subject_type": "person", "subject_id": "person-1",
                "status": "multi_domain_change_window_candidate",
                "direction": "not_established",
                "supporting_record_ids": ["record-1", "record-2"],
                "supporting_records": [],
            }],
            "personal_baseline_understanding": {"status": "unknown"},
            "evidence": [],
        },
        wellbeing_intelligence={"status": "available", "history_complete": True},
    )
    trajectory = projection["longitudinal_trajectory_understanding"]
    assert trajectory["status"] == "partial"
    assert trajectory["history_complete"] is False
    assert trajectory["candidate_count"] == 13
    assert trajectory["returned_candidate_count"] == 1
    assert trajectory["truncated"] is True
    assert "incomplete retrieval" in trajectory["interpretation_limit"]


