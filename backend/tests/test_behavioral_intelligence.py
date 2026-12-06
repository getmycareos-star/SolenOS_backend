from datetime import datetime, timedelta, timezone

from app.services.behavioral_intelligence import build_behavioral_intelligence, _explicit_context

PERSON = "person-a"
NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)


def row(i, *, day=0, category="distress", context=None, passage=None, **extra):
    text = {
        "distress": "She became distressed and upset",
        "confusion_disorientation": "She became confused and disoriented",
        "wandering": "She started wandering and tried to leave",
        "agitation": "She was agitated and pacing",
    }[category]
    return {
        "id": f"observation-{i}", "person_id": PERSON,
        "evidence_id": f"evidence-{i}", "epistemic_status": "reported",
        "attribute": category, "source_passage": passage or text,
        "context": context or {},
        "occurred_at": (NOW - timedelta(days=day)).isoformat(),
        **extra,
    }


def test_recurring_context_is_only_a_suspected_association():
    rows = [row(i, day=i * 2, context={"activity": "evening bathing"}, passage="She became distressed and upset during evening bathing") for i in range(3)]
    result = build_behavioral_intelligence(rows, person_id=PERSON, as_of=NOW)
    assert result["behavioural_findings"][0]["pattern_status"] == "recurring_observations"
    assert result["suspected_context_associations"]
    assert all(x["association_status"] == "suspected_association" for x in result["suspected_context_associations"])
    assert all("not an established cause" in x["statement"] for x in result["suspected_context_associations"])
    assert result["coverage_and_uncertainty"]["causal_claims_permitted"] is False


def test_duplicate_source_is_not_independent_corroboration():
    first = row(1, day=4)
    duplicate = row(2, day=4)
    duplicate["evidence_id"] = first["evidence_id"]
    result = build_behavioral_intelligence([first, duplicate], person_id=PERSON, as_of=NOW)
    assert result["behavioural_findings"][0]["observation_count"] == 1


def test_uncertain_negated_untimed_and_cross_person_rows_are_excluded():
    rows = [
        row(1, hedge_marker="maybe"), row(2, negated=True),
        row(3, occurred_at=None), row(4, epistemic_status="inferred"),
        row(5, person_id="person-b"),
    ]
    result = build_behavioral_intelligence(rows, person_id=PERSON, as_of=NOW)
    assert result["behavioural_findings"] == []
    assert result["coverage_and_uncertainty"]["eligible_behaviour_observation_count"] == 0


def test_intervention_response_and_medical_differential_are_not_diagnoses():
    rows = [
        row(i, day=i, category="confusion_disorientation",
            context={"intervention": "familiar music", "outcome": "settled"},
            passage="Suddenly much more confused; possible fever and urinary infection. Familiar music helped her settle and she settled.")
        for i in range(3)
    ]
    result = build_behavioral_intelligence(rows, person_id=PERSON, as_of=NOW)
    assert result["intervention_response_history"][0]["recorded_response"] == "reported_improvement"
    assert result["possible_physical_or_medical_contributors"]
    assert "cannot determine the cause" in result["possible_physical_or_medical_contributors"][0]["guidance"]


def test_unknown_coverage_prevents_claiming_a_stable_baseline():
    rows = [row(i, day=i) for i in range(15)]
    result = build_behavioral_intelligence(rows, person_id=PERSON, as_of=NOW)
    assert result["baseline"]["status"] == "provisional_only"
    assert result["baseline"]["observation_coverage"] == "unknown"
    assert "without explicit subject-specific observation coverage" in result["baseline"]["reason"]



def test_source_attribution_and_frequency_counts_remain_explicitly_qualified():
    rows = [
        row(1, day=1, observer_label="Daughter", observer_caregiver_id="caregiver-1"),
        row(2, day=20, observer_label="Son", observer_caregiver_id="caregiver-2"),
        row(3, day=22, observer_label="Daughter", observer_caregiver_id="caregiver-1"),
    ]
    result = build_behavioral_intelligence(rows, person_id=PERSON, as_of=NOW)
    finding = result["behavioural_findings"][0]
    assert {ref["observer_label"] for ref in finding["source_references"]} == {"Daughter", "Son"}
    assert finding["recorded_frequency_context"]["comparison_status"] == "descriptive_counts_only_coverage_unknown"
    assert "not rates" in finding["recorded_frequency_context"]["interpretation"]



def test_unverified_legacy_event_time_is_not_used_for_pattern_timing():
    item = row(1, occurred_at_precision="legacy_unverified")
    result = build_behavioral_intelligence([item], person_id=PERSON, as_of=NOW)
    assert result["behavioural_findings"] == []
    assert result["coverage_and_uncertainty"]["excluded_observations"]["missing_event_time"] == 1



def test_source_quoted_context_marker_is_read_from_legacy_text_context():
    rows = [
        row(
            i,
            day=i * 2,
            context=(
                "Source-grounded caregiver extraction. Behavioural context (source quoted): "
                + '{"activity":"bathing","environment":"noisy bathroom"}'
            ),
            passage="She became distressed while bathing in a noisy bathroom.",
        )
        for i in range(3)
    ]
    result = build_behavioral_intelligence(rows, person_id=PERSON, as_of=NOW)
    assert result["suspected_context_associations"]
    assert {item["context_dimension"] for item in result["suspected_context_associations"]} == {
        "activity", "environment",
    }



def test_temporally_nearby_physical_observation_is_a_possible_contributor_not_a_cause():
    behaviour = row(1, day=2, category="distress")
    physical = row(2, day=1, category="distress")
    physical["attribute"] = "pain"
    physical["source_passage"] = "Mum said her hip hurts when standing."
    result = build_behavioral_intelligence([behaviour, physical], person_id=PERSON, as_of=NOW)
    flags = result["possible_physical_or_medical_contributors"]
    assert flags
    flag = flags[0]
    assert "possible_pain_or_discomfort" in flag["possible_contributors"]
    assert flag["temporally_associated_observations"][0]["relationship_status"] == "temporal_association_only"
    assert set(flag["source_record_ids"]) == {"observation-1", "observation-2"}
    assert "does not establish a cause" in flag["interpretation"]


def test_physical_observation_outside_temporal_window_is_not_linked():
    behaviour = row(1, day=2, category="distress")
    physical = row(2, day=10, category="distress")
    physical["attribute"] = "pain"
    physical["source_passage"] = "Mum reported hip pain."
    result = build_behavioral_intelligence([behaviour, physical], person_id=PERSON, as_of=NOW)
    assert result["possible_physical_or_medical_contributors"] == []



def test_unquoted_context_metadata_is_not_used_as_a_suspected_association():
    rows = [
        row(i, day=i * 2, context={"activity": "evening bathing"})
        for i in range(3)
    ]
    result = build_behavioral_intelligence(rows, person_id=PERSON, as_of=NOW)
    assert result["suspected_context_associations"] == []


def test_ordinary_bathing_is_not_misclassified_as_personal_care_resistance():
    item = row(1, category="distress", passage="She was calm while bathing this morning.")
    result = build_behavioral_intelligence([item], person_id=PERSON, as_of=NOW)
    categories = {finding["category"] for finding in result["behavioural_findings"]}
    assert "personal_care_resistance" not in categories



def test_distinct_episodes_in_one_source_are_counted_without_claiming_independent_corroboration():
    rows = [
        row(i, day=i * 2, context={"activity": "evening bathing"},
            passage="She became distressed and upset during evening bathing",
            observer_label="Daughter")
        for i in range(3)
    ]
    for item in rows:
        item["evidence_id"] = "one-caregiver-note"
    result = build_behavioral_intelligence(rows, person_id=PERSON, as_of=NOW)
    finding = result["behavioural_findings"][0]
    assert finding["observation_count"] == 3
    assert finding["distinct_source_count"] == 1
    assert finding["distinct_reporter_count"] == 1
    assert finding["corroboration_status"] == "single_reporter_or_reporter_unknown"



def test_date_only_event_time_does_not_generate_time_of_day_context():
    item = row(1, occurred_at_timezone="America/New_York", occurred_at_precision="date")
    assert "time_of_day" not in _explicit_context(item)
    item["occurred_at_precision"] = "exact"
    assert _explicit_context(item).get("time_of_day") == "morning"


def test_medical_pain_match_does_not_fire_inside_unrelated_word():
    item = row(1, category="distress", passage="She was distressed while painting a picture.")
    result = build_behavioral_intelligence([item], person_id=PERSON, as_of=NOW)
    assert result["possible_physical_or_medical_contributors"] == []



def test_explicitly_negated_behaviour_is_not_counted_as_an_episode():
    rows = [
        row(1, passage="She was not agitated and showed no signs of distress."),
        row(2, passage="She never wandered and was without anxiety."),
        row(3, passage="She denied feeling frightened and did not pace."),
    ]
    result = build_behavioral_intelligence(rows, person_id=PERSON, as_of=NOW)
    assert result["behavioural_findings"] == []
    assert result["coverage_and_uncertainty"]["eligible_behaviour_observation_count"] == 0


def test_positive_behaviour_in_a_separate_sentence_survives_prior_negated_sentence():
    item = row(
        1,
        passage="There was no agitation earlier. Later she became agitated and paced for ten minutes.",
    )
    result = build_behavioral_intelligence([item], person_id=PERSON, as_of=NOW)
    categories = {finding["category"] for finding in result["behavioural_findings"]}
    assert "agitation" in categories


def test_negated_structured_behaviour_category_is_overruled_by_source_wording():
    item = row(1, passage="No distress was observed during the visit.")
    item["attribute"] = "distress"
    result = build_behavioral_intelligence([item], person_id=PERSON, as_of=NOW)
    assert result["behavioural_findings"] == []



def test_contrastive_clause_does_not_inherit_negation_from_previous_clause():
    item = row(
        1,
        passage="There was no agitation earlier, but she became agitated later.",
    )
    result = build_behavioral_intelligence([item], person_id=PERSON, as_of=NOW)
    categories = {finding["category"] for finding in result["behavioural_findings"]}
    assert "agitation" in categories


def test_not_only_is_not_treated_as_a_negated_behaviour():
    item = row(1, passage="She was not only restless but also pacing.")
    result = build_behavioral_intelligence([item], person_id=PERSON, as_of=NOW)
    categories = {finding["category"] for finding in result["behavioural_findings"]}
    assert "restlessness" in categories



def test_negated_medical_symptoms_do_not_become_possible_contributors():
    item = row(
        1,
        passage="She became distressed, but reported no pain, no fever and no sudden change.",
    )
    result = build_behavioral_intelligence([item], person_id=PERSON, as_of=NOW)
    assert result["possible_physical_or_medical_contributors"] == []


def test_positive_medical_symptom_after_contrastive_negation_is_retained():
    item = row(
        1,
        passage="She had no pain earlier, but later said her hip hurts and became distressed.",
    )
    result = build_behavioral_intelligence([item], person_id=PERSON, as_of=NOW)
    assert result["possible_physical_or_medical_contributors"]
    assert "possible_pain_or_discomfort" in result["possible_physical_or_medical_contributors"][0]["possible_contributors"]


def test_negated_sudden_change_does_not_escalate_cide_candidate():
    item = row(
        1,
        passage="She became distressed, but there was no sudden or acute change.",
    )
    result = build_behavioral_intelligence([item], person_id=PERSON, as_of=NOW)
    assert not any(
        flag["sudden_change_language_present"]
        for flag in result["possible_physical_or_medical_contributors"]
    )



def test_negated_source_overrides_structured_pain_attribute():
    item = row(1, category="distress", passage="She became distressed but reported no pain.")
    item["attribute"] = "pain"
    result = build_behavioral_intelligence([item], person_id=PERSON, as_of=NOW)
    assert result["possible_physical_or_medical_contributors"] == []


def test_negated_physical_observation_is_not_linked_to_nearby_behaviour():
    behaviour = row(1, day=2, category="distress")
    physical = row(2, day=1, category="distress", passage="Mum reported no hip pain.")
    physical["attribute"] = "pain"
    result = build_behavioral_intelligence([behaviour, physical], person_id=PERSON, as_of=NOW)
    assert result["possible_physical_or_medical_contributors"] == []



def test_category_history_reference_is_descriptive_not_a_stable_baseline():
    rows = [row(i, day=i * 3) for i in range(4)]
    result = build_behavioral_intelligence(rows, person_id=PERSON, as_of=NOW)
    reference = result["behavioural_findings"][0]["personal_history_reference"]
    assert reference["status"] == "descriptive_only"
    assert reference["observation_count"] == 4
    assert reference["distinct_observation_days"] == 4
    assert reference["observed_span_days"] == 9
    assert reference["observation_coverage"] == "unknown"
    assert reference["stable_personal_baseline_established"] is False



def test_common_dementia_behaviour_phrases_map_to_expected_domains():
    examples = [
        ("anxiety_fear", "She seemed nervous and uneasy."),
        ("repetitive_questions", "She repeatedly asked the same thing."),
        ("sleep_behaviour", "She was up all night and sleeping during the day."),
        ("wandering", "She tried to get out and walked out of the house."),
        ("social_withdrawal_or_change", "She stopped joining conversations and became less sociable."),
    ]
    for index, (expected, passage) in enumerate(examples, start=1):
        item = row(index, passage=passage)
        result = build_behavioral_intelligence([item], person_id=PERSON, as_of=NOW)
        categories = {finding["category"] for finding in result["behavioural_findings"]}
        assert expected in categories, passage



def test_textual_uncertainty_is_excluded_even_without_extraction_hedge_metadata():
    rows = [
        row(1, passage="She seemed distressed after bathing."),
        row(2, passage="Maybe she was agitated this afternoon."),
        row(3, passage="She might have wandered away."),
    ]
    result = build_behavioral_intelligence(rows, person_id=PERSON, as_of=NOW)
    assert result["behavioural_findings"] == []
    assert result["coverage_and_uncertainty"]["excluded_observations"]["uncertain_or_inferred"] == 3



def test_negated_intervention_response_is_not_reported_as_improvement():
    item = row(
        1,
        passage="Familiar music did not make her calmer.",
        context={"intervention": "familiar music", "outcome": "did not make her calmer"},
    )
    result = build_behavioral_intelligence([item], person_id=PERSON, as_of=NOW)
    assert result["intervention_response_history"][0]["recorded_response"] == "reported_mixed_or_unclear"


def test_positive_later_response_survives_earlier_negated_response():
    item = row(
        1,
        passage="Familiar music did not make her calmer at first, but later she became calmer.",
        context={"intervention": "familiar music", "outcome": "later she became calmer"},
    )
    result = build_behavioral_intelligence([item], person_id=PERSON, as_of=NOW)
    assert result["intervention_response_history"][0]["recorded_response"] == "reported_mixed_or_unclear"



def test_explicit_caregiver_impact_and_supervision_context_becomes_suspected_association():
    rows = []
    for index, day in enumerate((2, 4, 6), start=1):
        passage = (
            "Mum became distressed. I am exhausted from staying awake. "
            "She needs someone nearby overnight. Personal care is harder for me."
        )
        rows.append(row(
            index,
            day=day,
            passage=passage,
            context={
                "caregiver_impact": "I am exhausted from staying awake",
                "supervision_requirement": "needs someone nearby overnight",
                "care_task_difficulty": "Personal care is harder for me",
            },
        ))
    result = build_behavioral_intelligence(rows, person_id=PERSON, as_of=NOW)
    dimensions = {item["context_dimension"] for item in result["suspected_context_associations"]}
    assert {"caregiver_impact", "supervision_requirement", "care_task_difficulty"} <= dimensions



def test_uncertain_cause_does_not_discard_a_clearly_reported_behaviour():
    item = row(
        1,
        passage="She became distressed, perhaps because she was tired.",
    )
    result = build_behavioral_intelligence([item], person_id=PERSON, as_of=NOW)
    assert len(result["behavioural_findings"]) == 1
    assert result["behavioural_findings"][0]["category"] == "distress"
    assert result["coverage_and_uncertainty"]["excluded_observations"]["uncertain_or_inferred"] == 0



def test_behavioral_baseline_requires_exact_subject_coverage_and_sufficient_history():
    from app.services.behavioral_intelligence import apply_subject_specific_observation_coverage

    rows = [
        row(index, day=day, passage="Mum became agitated and paced around the room.")
        for index, day in enumerate((1, 5, 10, 15, 20), start=1)
    ]
    projection = build_behavioral_intelligence(rows, person_id=PERSON, as_of=NOW)
    finding = projection["behavioural_findings"][0]
    assert finding["category"] == "agitation"
    assert finding["personal_history_reference"]["observation_coverage"] == "unknown"
    assert projection["baseline"]["status"] == "not_established"

    covered = apply_subject_specific_observation_coverage(
        projection,
        {
            "agitation": {
                "coverage_status": "covered",
                "coverage_fraction": 1.0,
                "records": [{"id": "agitation-coverage"}],
                "limitations": [],
            }
        },
    )
    covered_finding = covered["behavioural_findings"][0]
    assert covered["baseline"]["status"] == "established"
    assert covered_finding["personal_history_reference"]["stable_personal_baseline_established"] is True
    assert covered_finding["personal_history_reference"]["coverage_record_ids"] == ["agitation-coverage"]

    partial = apply_subject_specific_observation_coverage(
        projection,
        {
            "agitation": {
                "coverage_status": "partial",
                "coverage_fraction": 0.5,
                "records": [{"id": "partial-agitation-coverage"}],
                "limitations": ["Some days were not observed."],
            }
        },
    )
    assert partial["baseline"]["status"] == "provisional_only"
    assert partial["behavioural_findings"][0]["personal_history_reference"]["stable_personal_baseline_established"] is False


def test_behavioral_coverage_for_one_category_does_not_establish_another():
    from app.services.behavioral_intelligence import apply_subject_specific_observation_coverage

    rows = [
        row(index, day=day, passage=passage)
        for index, (day, passage) in enumerate((
            (1, "Mum became agitated and paced around the room."),
            (5, "Mum became agitated and paced around the room."),
            (10, "Mum became agitated and paced around the room."),
            (15, "Mum became agitated and paced around the room."),
            (20, "Mum became agitated and paced around the room."),
            (2, "Mum became distressed and cried."),
            (6, "Mum became distressed and cried."),
            (11, "Mum became distressed and cried."),
            (16, "Mum became distressed and cried."),
            (21, "Mum became distressed and cried."),
        ), start=1)
    ]
    projection = build_behavioral_intelligence(rows, person_id=PERSON, as_of=NOW)
    result = apply_subject_specific_observation_coverage(
        projection,
        {
            "agitation": {
                "coverage_status": "covered",
                "coverage_fraction": 1.0,
                "records": [{"id": "agitation-only"}],
                "limitations": [],
            }
        },
    )
    by_category = {item["category"]: item for item in result["behavioural_findings"]}
    assert by_category["agitation"]["personal_history_reference"]["stable_personal_baseline_established"] is True
    assert by_category["distress"]["personal_history_reference"]["observation_coverage"] == "unknown"
    assert by_category["distress"]["personal_history_reference"]["stable_personal_baseline_established"] is False
