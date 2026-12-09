from app.core.personal_baseline_taxonomy import (
    MONITORING_DIMENSIONS,
    monitoring_dimensions_for_subject,
    monitoring_dimension_for_subject,
)


def test_all_canonical_dimensions_have_exact_aliases():
    expected = {
        "physical_condition": "physical_condition",
        "cognitive_memory": "cognitive_memory",
        "mood_behaviour": "mood_behaviour",
        "mobility": "mobility",
        "daily_function_independence": "daily_function_independence",
        "treatment_health": "treatment_health",
        "lived_experience": "lived_experience",
    }
    assert set(expected) == set(MONITORING_DIMENSIONS)
    for subject_type, dimension in expected.items():
        assert monitoring_dimension_for_subject(subject_type) == dimension


def test_structured_event_types_can_map_to_multiple_dimensions():
    assert monitoring_dimension_for_subject("daily_activity") == "daily_function_independence"
    assert monitoring_dimension_for_subject("functional") == "daily_function_independence"
    assert monitoring_dimensions_for_subject("mobility_assistance_required") == [
        "mobility", "daily_function_independence"
    ]
    assert monitoring_dimensions_for_subject("unsafe_wandering") == [
        "mood_behaviour", "mobility"
    ]


def test_quick_check_in_and_assertion_aliases_are_normalized():
    assert monitoring_dimension_for_subject("assertion:daily_routine") == "daily_function_independence"
    assert monitoring_dimension_for_subject("eating_and_drinking") == "physical_condition"
    assert monitoring_dimension_for_subject("medication_refusal") == "treatment_health"


def test_unknown_subject_types_are_not_guessed():
    assert monitoring_dimensions_for_subject("unmapped_future_category") == []
    assert monitoring_dimension_for_subject(None) is None



def test_physical_wellbeing_attributes_are_available_for_personal_baselines():
    for attribute in (
        "body_weight", "fluid_intake", "food_intake", "chewing_difficulty",
        "constipation", "abdominal_discomfort", "daily_energy",
        "sleep_duration", "night_waking",
    ):
        assert monitoring_dimension_for_subject(attribute) == "physical_condition"



def test_namespaced_multiword_fields_match_exact_semantic_suffixes():
    assert monitoring_dimension_for_subject("care_plan.medication_refusal") == "treatment_health"
    assert monitoring_dimension_for_subject("person_profile.identity_individuality") == "lived_experience"
    assert monitoring_dimension_for_subject("persons_voice.choice_and_expression") == "lived_experience"
    assert monitoring_dimensions_for_subject("custom.inactivity") == []
