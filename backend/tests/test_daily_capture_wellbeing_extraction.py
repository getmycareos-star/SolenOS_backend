from app.services.capture_review import normalize_source_grounded_wellbeing_detail


def test_daily_capture_extracts_explicit_appetite_and_eating_difficulty():
    appetite = normalize_source_grounded_wellbeing_detail(
        source_text="Mum had a poor appetite and struggled to swallow her food.",
        observation_text="Mum had a poor appetite",
    )
    swallowing = normalize_source_grounded_wellbeing_detail(
        source_text="Mum had a poor appetite and struggled to swallow her food.",
        observation_text="struggled to swallow her food",
    )
    assert appetite["attribute"] == "nutrition"
    assert swallowing["attribute"] == "eating_difficulty"


def test_daily_capture_extracts_explicit_fluid_measurement_and_unit():
    result = normalize_source_grounded_wellbeing_detail(
        source_text="She drank 500 ml of water this morning.",
        observation_text="She drank 500 ml of water this morning",
    )
    assert result["attribute"] == "fluid_intake"
    assert result["normalized_value"] == "500"
    assert result["units"] == "ml"


def test_daily_capture_extracts_weight_and_sleep_measurements():
    weight = normalize_source_grounded_wellbeing_detail(
        source_text="He weighed 72 kg yesterday.",
        observation_text="He weighed 72 kg yesterday",
    )
    sleep = normalize_source_grounded_wellbeing_detail(
        source_text="She slept 6 hours last night.",
        observation_text="She slept 6 hours last night",
    )
    assert (weight["attribute"], weight["normalized_value"], weight["units"]) == ("weight", "72", "kg")
    assert (sleep["attribute"], sleep["normalized_value"], sleep["units"]) == ("sleep_duration", "6", "hours")


def test_daily_capture_preserves_negation_and_hedging_without_promoting_it():
    negative = normalize_source_grounded_wellbeing_detail(
        source_text="He did not eat breakfast.",
        observation_text="He did not eat breakfast",
    )
    uncertain = normalize_source_grounded_wellbeing_detail(
        source_text="She may be feeling tired today.",
        observation_text="She may be feeling tired today",
    )
    assert negative["attribute"] == "nutrition"
    assert negative["negated"] is True
    assert uncertain["attribute"] == "energy_fatigue"
    assert uncertain["epistemic_status"] == "uncertain"
    assert uncertain["hedge_marker"]


def test_daily_capture_does_not_classify_paraphrases_not_present_in_source():
    assert normalize_source_grounded_wellbeing_detail(
        source_text="She seemed unwell.",
        observation_text="She has dehydration",
    ) is None


def test_daily_capture_does_not_invent_quantities_or_clinical_diagnoses():
    result = normalize_source_grounded_wellbeing_detail(
        source_text="He has been drinking less than usual.",
        observation_text="He has been drinking less than usual",
    )
    assert result["attribute"] == "hydration"
    assert result["normalized_value"] is None
    assert result["units"] is None



def test_daily_capture_extracts_qualitative_states_without_inventing_measurements():
    reduced = normalize_source_grounded_wellbeing_detail(
        source_text="She has been eating less than usual.",
        observation_text="She has been eating less than usual",
    )
    better = normalize_source_grounded_wellbeing_detail(
        source_text="She had a good appetite today.",
        observation_text="She had a good appetite today",
    )
    assert reduced["attribute"] == "nutrition"
    assert reduced["normalized_value"] == "reduced_appetite_or_intake"
    assert better["normalized_value"] == "usual_or_good_appetite"
    assert reduced["units"] is None



def test_negated_difficulty_and_reduced_intake_are_not_confused():
    reduced_intake = normalize_source_grounded_wellbeing_detail(
        source_text="She is not eating much this week.",
        observation_text="She is not eating much this week",
    )
    no_pain = normalize_source_grounded_wellbeing_detail(
        source_text="He has no pain today.",
        observation_text="He has no pain today",
    )
    assert reduced_intake["attribute"] == "nutrition"
    assert reduced_intake["negated"] is False
    assert reduced_intake["normalized_value"] == "reduced_appetite_or_intake"
    assert no_pain["attribute"] == "physical_discomfort"
    assert no_pain["negated"] is True



def test_daily_capture_extracts_explicit_meal_completion_as_a_percentage():
    half = normalize_source_grounded_wellbeing_detail(
        source_text="She ate half of her lunch.",
        observation_text="She ate half of her lunch",
    )
    exact = normalize_source_grounded_wellbeing_detail(
        source_text="He finished 75% of breakfast.",
        observation_text="He finished 75% of breakfast",
    )
    vague = normalize_source_grounded_wellbeing_detail(
        source_text="She ate most of lunch.",
        observation_text="She ate most of lunch",
    )
    assert (half["attribute"], half["normalized_value"], half["units"]) == ("meal_completion", "50", "percent")
    assert (exact["attribute"], exact["normalized_value"], exact["units"]) == ("meal_completion", "75", "percent")
    assert vague["attribute"] == "nutrition"
    assert vague["normalized_value"] is None


def test_daily_capture_recognizes_eating_assistance_without_inventing_dysphagia():
    result = normalize_source_grounded_wellbeing_detail(
        source_text="He needed help with eating at dinner.",
        observation_text="He needed help with eating at dinner",
    )
    assert result["attribute"] == "eating_difficulty"
    assert result["normalized_value"] is None



def test_daily_capture_distinguishes_chewing_swallowing_and_eating_assistance():
    chewing = normalize_source_grounded_wellbeing_detail(
        source_text="She struggled to chew dinner.",
        observation_text="She struggled to chew dinner",
    )
    swallowing = normalize_source_grounded_wellbeing_detail(
        source_text="She struggled to swallow her tablets.",
        observation_text="She struggled to swallow her tablets",
    )
    assistance = normalize_source_grounded_wellbeing_detail(
        source_text="She needed help with eating.",
        observation_text="She needed help with eating",
    )
    assert chewing["normalized_value"] == "chewing_difficulty_reported"
    assert swallowing["normalized_value"] == "swallowing_difficulty_reported"
    assert assistance["normalized_value"] == "eating_assistance_reported"



def test_daily_capture_normalizes_fluid_ounce_and_decimal_sleep_units_without_rounding():
    fluid = normalize_source_grounded_wellbeing_detail(
        source_text="He drank 8 fl oz of water.",
        observation_text="He drank 8 fl oz of water",
    )
    sleep = normalize_source_grounded_wellbeing_detail(
        source_text="She slept for 1.5 hours.",
        observation_text="She slept for 1.5 hours",
    )
    assert (fluid["attribute"], fluid["normalized_value"], fluid["units"]) == ("fluid_intake", "8", "fl_oz")
    assert (sleep["attribute"], sleep["normalized_value"], sleep["units"]) == ("sleep_duration", "1.5", "hours")
