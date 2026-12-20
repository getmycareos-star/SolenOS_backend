from app.services.response_length_policy import (
    count_response_words,
    is_critical_safety_message,
    is_acute_change_safety_message,
    is_self_harm_safety_message,
    is_greeting_message,
    resolve_response_length_policy,
    resolve_workflow_response_length_policy,
    response_exceeds_hard_maximum,
)


def test_first_time_and_returning_greetings_have_distinct_targets_and_maxima():
    first = resolve_response_length_policy("Hello", caregiver_stage="new")
    returning = resolve_response_length_policy("Hello", caregiver_stage="returning")
    assert (first.target_words, first.max_words) == (25, 40)
    assert (returning.target_words, returning.max_words) == (30, 55)
    assert resolve_response_length_policy("Hello again", caregiver_stage="returning").intent == "returning_greeting"


def test_explicit_caregiver_capacity_signals_use_low_capacity_response_budget():
    for message in (
        "I'm overwhelmed by everything today.",
        "I'm exhausted and can't keep up.",
        "I'm really angry and exhausted.",
        "I'm angry, frightened, and overwhelmed.",
        "I feel sad and tired.",
        "I can't cope with all of this.",
        "I can't continue right now.",
        "I need a break.",
        "I just want a break.",
    ):
        policy = resolve_response_length_policy(message)
        assert policy.intent == "low_capacity_support", message
        assert (policy.target_words, policy.max_words) == (35, 60), message


def test_emotion_alone_does_not_override_a_caregiver_request_for_detail():
    detailed = resolve_response_length_policy(
        "I'm sad about how things are going. Please explain the full care history and timeline."
    )
    assert detailed.intent == "complex_care_history"
    assert (detailed.target_words, detailed.max_words) == (150, 250)

    for message in (
        "I'm lonely. What did the caregiver record about Mum's sleep?",
        "I'm frightened about the future. What was recorded at the last appointment?",
        "I'm angry about this. Explain what changed over time.",
        "I've been crying this morning.",
        "I feel sad but not overwhelmed.",
        "I think Mum is exhausted.",
        "I'm worried Mum is exhausted.",
    ):
        policy = resolve_response_length_policy(message)
        assert policy.intent != "low_capacity_support", message


def test_inability_to_continue_and_explicit_pause_use_low_capacity_budget():
    for message in (
        "I can't continue right now.",
        "I cannot keep doing this.",
        "I need a pause.",
        "I don't want to talk about this anymore.",
        "Please stop for now.",
    ):
        policy = resolve_response_length_policy(message)
        assert policy.intent == "low_capacity_support", message
        assert (policy.target_words, policy.max_words) == (35, 60), message


def test_patient_emotion_is_not_mistaken_for_caregiver_distress():
    policy = resolve_response_length_policy("Mum has seemed sad and withdrawn this week.")
    assert policy.intent != "low_capacity_support"


def test_emotional_context_is_not_classified_as_a_greeting_or_acknowledgement():
    policy = resolve_response_length_policy("Hi. I'm exhausted. Mum has been awake all night again.")
    assert policy.intent == "low_capacity_support"
    assert (policy.target_words, policy.max_words) == (35, 60)


def test_complex_care_history_gets_a_larger_bounded_budget():
    policy = resolve_response_length_policy("Please explain the full care history and timeline.")
    assert policy.intent == "complex_care_history"
    assert (policy.target_words, policy.max_words) == (150, 250)
    assert policy.token_budget > resolve_response_length_policy("When was the last visit?").token_budget


def test_critical_safety_has_no_generic_word_ceiling():
    policy = resolve_response_length_policy("Mum is unresponsive and not breathing.")
    assert policy.intent == "critical_safety"
    assert policy.max_words is None
    assert not response_exceeds_hard_maximum("Call emergency services now. " + "Important detail. " * 80, policy)


def test_explicit_and_indirect_self_harm_language_is_critical_safety():
    for message in (
        "I want to die.",
        "I don't want to live anymore.",
        "I wish I were dead.",
        "Everyone would be better off without me.",
        "I can't keep myself safe tonight.",
        "I'm afraid I might hurt myself.",
        "Mum says she would be better off dead.",
    ):
        assert is_self_harm_safety_message(message), message
        assert is_critical_safety_message(message), message
        assert resolve_response_length_policy(message).intent == "critical_safety", message

    assert not is_self_harm_safety_message("I'm exhausted and need a break.")
    assert not is_self_harm_safety_message("I'm worried Mum may fall again.")


def test_word_counter_handles_apostrophes_and_punctuation():
    assert count_response_words("Mum's care record—today, not yesterday.") == 6


def test_hard_maximum_rejects_without_truncating():
    policy = resolve_response_length_policy("What does this document mean?")
    assert policy.max_words == 180
    assert response_exceeds_hard_maximum("word " * 181, policy)



def test_acknowledgement_is_not_misclassified_as_first_time_orientation():
    policy = resolve_response_length_policy("Thanks", caregiver_stage="new")
    assert policy.intent == "simple_acknowledgement"
    assert (policy.target_words, policy.max_words) == (10, 15)


def test_all_longer_caregiver_workflows_have_explicit_contracts():
    assert (resolve_response_length_policy("Prepare for Mum's appointment").target_words,
            resolve_response_length_policy("Prepare for Mum's appointment").max_words) == (150, 250)
    assert (resolve_response_length_policy("Prepare a care handoff").target_words,
            resolve_response_length_policy("Prepare a care handoff").max_words) == (150, 250)
    assert (resolve_response_length_policy("What does this document mean?").target_words,
            resolve_response_length_policy("What does this document mean?").max_words) == (100, 180)
    assert (resolve_response_length_policy("Has her sleep worsened over time?").target_words,
            resolve_response_length_policy("Has her sleep worsened over time?").max_words) == (120, 200)



def test_goodbye_and_thanks_are_acknowledgements_not_orientation_greetings():
    assert resolve_response_length_policy("Goodbye").intent == "simple_acknowledgement"
    assert resolve_response_length_policy("Good night").intent == "simple_acknowledgement"
    assert resolve_response_length_policy("Thanks", caregiver_stage="new").intent == "simple_acknowledgement"


def test_emergency_override_can_use_existing_deterministic_urgency_result():
    policy = resolve_response_length_policy(
        "Mum fell and is confused",
        critical_safety=True,
    )
    assert policy.intent == "critical_safety"
    assert policy.max_words is None


def test_explicit_workflow_hint_wins_over_ambiguous_prompt_wording():
    policy = resolve_response_length_policy(
        "Please help with this",
        intent_hint="care_handoff",
    )
    assert (policy.target_words, policy.max_words) == (150, 250)


def test_greeting_with_emotional_content_uses_low_capacity_support():
    policy = resolve_response_length_policy("Hello. I am overwhelmed and cannot cope.")
    assert policy.intent == "low_capacity_support"
    assert (policy.target_words, policy.max_words) == (35, 60)


def test_critical_terms_are_recognized_after_policy_regex_refactor():
    assert resolve_response_length_policy("She is unresponsive").intent == "critical_safety"
    assert resolve_response_length_policy("He is having a seizure").intent == "critical_safety"


def test_good_night_is_a_bounded_acknowledgement_not_a_greeting():
    policy = resolve_response_length_policy("Good night!")
    assert policy.intent == "simple_acknowledgement"
    assert (policy.target_words, policy.max_words) == (10, 15)


def test_greeting_with_there_is_classified_as_greeting():
    policy = resolve_response_length_policy("Hi there.")
    assert policy.intent == "first_time_greeting"



def test_shared_greeting_detector_matches_orientation_and_companion_boundaries():
    assert is_greeting_message("Hi!")
    assert is_greeting_message("Good morning, SolenOS")
    assert is_greeting_message("How are you today?")
    assert is_greeting_message("Hello again")
    assert is_greeting_message("Hello there SolenOS again")
    assert not is_greeting_message("Thanks")
    assert not is_greeting_message("Goodbye")
    assert not is_greeting_message("Good night")
    assert not is_greeting_message("Hi, I am exhausted.")



def test_appointment_keyword_alone_does_not_trigger_long_preparation_contract():
    policy = resolve_response_length_policy("Was the appointment on Tuesday?")
    assert policy.intent == "simple_factual_answer"
    assert (policy.target_words, policy.max_words) == (35, 60)


def test_invalid_explicit_workflow_hint_fails_loudly():
    import pytest

    with pytest.raises(ValueError, match="Unsupported response-length intent hint"):
        resolve_response_length_policy("anything", intent_hint="unknown_workflow")


def test_explicit_appointment_preparation_phrase_uses_longer_briefing_contract():
    policy = resolve_response_length_policy("Please create an appointment preparation summary.")
    assert policy.intent == "appointment_preparation"
    assert (policy.target_words, policy.max_words) == (150, 250)


def test_questions_for_the_doctor_use_appointment_preparation_contract():
    policy = resolve_response_length_policy("What questions should I bring for the doctor?")
    assert policy.intent == "appointment_preparation"
    assert (policy.target_words, policy.max_words) == (150, 250)

def test_word_count_matches_whitespace_delimited_frontend_semantics():
    assert count_response_words("Mum's well-being is improving.") == 4
    assert count_response_words("  one\ntwo\nthree  ") == 3



def test_critical_safety_classifier_is_shared_and_covers_emergency_language():
    for message in (
        "Mum is having a stroke.",
        "He may be having a heart attack.",
        "She is choking.",
        "He is suicidal.",
        "There is severe bleeding.",
        "She is not waking up.",
    ):
        assert is_critical_safety_message(message), message
        policy = resolve_response_length_policy(message)
        assert policy.intent == "critical_safety"
        assert policy.max_words is None
        assert policy.token_budget == 1024


def test_historical_diagnosis_mentions_do_not_disable_ordinary_length_contracts():
    for message in (
        "What does Mum's history of stroke mean for her care?",
        "The record mentions a seizure in 2019.",
        "Can you summarize the previous heart attack admission?",
    ):
        assert not is_critical_safety_message(message), message
        assert resolve_response_length_policy(message).max_words is not None



def test_every_response_intent_has_a_bounded_generation_budget():
    cases = (
        ("Hello", "new", None, 112),
        ("Hello", "returning", None, 160),
        ("Thanks", None, None, 64),
        ("When was the last visit?", None, None, 192),
        ("Explain what this means.", None, None, 448),
        ("Please show the full care history and timeline.", None, None, 768),
        ("Has her sleep worsened over time?", None, None, 640),
        ("What does this document mean?", None, None, 512),
        ("Prepare an appointment briefing.", None, None, 768),
        ("Prepare a care handoff.", None, None, 768),
        ("I'm exhausted and overwhelmed.", None, None, 192),
        ("Mum is not breathing.", None, None, 1024),
    )
    for message, stage, hint, expected_budget in cases:
        policy = resolve_response_length_policy(message, caregiver_stage=stage, intent_hint=hint)
        assert policy.token_budget == expected_budget, message



def test_every_enabled_qwen_workflow_has_an_explicit_response_contract():
    from app.services.qwen_workflows import ENABLED_WORKFLOWS

    for workflow in ENABLED_WORKFLOWS:
        policy = resolve_workflow_response_length_policy(workflow, "Please help with this.")
        assert policy.token_budget >= 48, workflow
        assert policy.token_budget <= 1024, workflow
        assert policy.max_words is None or policy.max_words >= 15, workflow


def test_qwen_workflow_contracts_select_the_expected_caregiver_detail_level():
    expected = {
        "document": (100, 180),
        "living_care_record": (150, 250),
        "uncertainty_contradictions": (150, 250),
        "care_situation_change": (120, 200),
        "returning_caregiver": (120, 200),
        "appointment": (150, 250),
        "handoff": (150, 250),
        "reminders_notifications": (35, 60),
        "caregiver_strain_support": (35, 60),
        "critical_information_completeness": (150, 250),
    }
    for workflow, limits in expected.items():
        policy = resolve_workflow_response_length_policy(workflow, "Please help with this.")
        assert (policy.target_words, policy.max_words) == limits, workflow


def test_workflow_policy_still_prioritizes_critical_safety_and_caregiver_distress():
    critical = resolve_workflow_response_length_policy("appointment", "Mum is not breathing.")
    overwhelmed = resolve_workflow_response_length_policy(
        "professional_summary",
        "I'm exhausted and overwhelmed.",
    )
    assert critical.intent == "critical_safety"
    assert critical.max_words is None
    assert overwhelmed.intent == "low_capacity_support"
    assert (overwhelmed.target_words, overwhelmed.max_words) == (35, 60)


def test_patient_emotion_does_not_trigger_caregiver_low_capacity_response():
    for message in (
        "Mum was overwhelmed after lunch.",
        "My dad has been exhausted all week.",
        "Mum is tired after lunch.",
        "She seems drained after the appointment.",
        "She seems frightened at night.",
        "Mum was panicking before the appointment.",
        "He is terrified about the move.",
        "The care recipient felt lonely yesterday.",
    ):
        policy = resolve_response_length_policy(message)
        assert policy.intent != "low_capacity_support", message


def test_caregiver_distress_still_wins_when_patient_emotion_is_also_reported():
    for message in (
        "Mum was overwhelmed after lunch, and I'm exhausted from trying to help.",
        "Mum has seemed sad this week, and I've been crying.",
        "She is frightened at night, and I just want a break.",
        "Mum was overwhelmed, and I am too.",
        "My dad is exhausted, and I feel the same.",
    ):
        policy = resolve_response_length_policy(message)
        assert policy.intent == "low_capacity_support", message


def test_indirect_self_harm_language_uses_unbounded_critical_safety_policy():
    for message in (
        "I wish I were dead.",
        "I wish I was dead.",
        "Everyone would be better off without me.",
        "There is no reason to live.",
        "Life isn't worth living.",
        "I do not want to live.",
        "I can't keep myself safe.",
        "I cannot keep myself safe.",
        "I'm thinking about suicide.",
        "I might hurt myself.",
        "I'm afraid I might hurt someone.",
        "Mum wants to die.",
        "Dad wants to kill himself.",
        "She told me she wants to die.",
        "He wishes he were dead.",
        "Mum is hurting herself.",
        "They cannot keep themselves safe.",
    ):
        assert is_critical_safety_message(message), message
        policy = resolve_response_length_policy(message)
        assert policy.intent == "critical_safety", message
        assert policy.max_words is None, message


def test_single_word_caregiver_emotions_use_low_capacity_support():
    for message in ("Sad", "Angry.", "Frustrated", "Overwhelmed", "Furious!", "Tired", "Drained"):
        policy = resolve_response_length_policy(message)
        assert policy.intent == "low_capacity_support", message



def test_recent_baseline_departure_with_cognitive_and_mobility_changes_is_urgent_not_emergency():
    message = (
        "Mum was not herself again yesterday. I think it was Tuesday, but my brother says it started Monday night. "
        "She barely slept and kept asking where Dad was, even though he died years ago. Around 2 or 3 in the morning "
        "she got out of bed and was trying to go outside. I found her near the front door. She said she needed to "
        "catch the bus to work. She hasn't worked in over 20 years. This morning she seemed better and recognised me, "
        "but she was still asking about going to work. She was walking more slowly too. I don't know if that's because "
        "she was tired or something else. My brother says this is just her dementia getting worse, but this seems "
        "different to me. She was fine last week, apart from forgetting things like usual."
    )
    assert is_acute_change_safety_message(message)
    assert not is_critical_safety_message(message)
    policy = resolve_response_length_policy(message)
    assert policy.intent == "critical_safety"
    assert policy.max_words is None


def test_acute_change_detector_requires_recent_baseline_and_concrete_change_signals():
    assert not is_acute_change_safety_message(
        "Mum has asked where Dad is for years and sometimes walks slowly."
    )
    assert not is_acute_change_safety_message(
        "Mum was tired yesterday after a long walk, but this is normal for her."
    )
    assert not is_acute_change_safety_message(
        "Mum was not herself last year and had trouble walking then."
    )



def test_new_confusion_routes_to_prompt_assessment_but_sudden_confusion_remains_emergency():
    assert is_acute_change_safety_message("There is new confusion and she is asking where she is.")
    assert not is_critical_safety_message("There is new confusion and she is asking where she is.")
    policy = resolve_response_length_policy("There is new confusion and she is asking where she is.")
    assert policy.intent == "critical_safety"
    assert policy.max_words is None

    assert is_critical_safety_message("She became suddenly confused.")
    assert not is_acute_change_safety_message("She became suddenly confused.")


def test_companion_response_strategy_honors_short_and_reduced_interaction_preferences():
    from app.services.response_length_policy import resolve_companion_response_strategy, response_strategy_violations

    base = resolve_response_length_policy("Explain the full care history and timeline.")
    strategy = resolve_companion_response_strategy(
        base,
        {
            "caregiver_selected_preferences": {"response_length": "short", "interaction_density": "reduced"},
            "response_adaptation": {"interaction_mode": "reduced_load", "response_length": "short"},
            "structured_capacity_report": {"source": "caregiver_report", "capacity": "limited"},
        },
    )
    assert strategy["length_policy"].max_words == 110
    assert strategy["max_questions"] == 1
    assert strategy["max_sentences"] == 2
    assert response_strategy_violations(
        "That sounds difficult. You have done a lot. We can keep this simple.",
        strategy,
    ) == ["sentence_budget_exceeded"]
    assert strategy["max_list_items"] == 2
    assert strategy["max_optional_steps"] == 1
    assert strategy["no_forced_workflow"] is True


def test_expanded_preference_increases_only_complex_answer_budget():
    from app.services.response_length_policy import resolve_companion_response_strategy

    base = resolve_response_length_policy("Explain the full care history and timeline.")
    expanded = resolve_companion_response_strategy(
        base, {"caregiver_selected_preferences": {"response_length": "expanded"}}
    )
    assert expanded["length_policy"].max_words == 250 or expanded["length_policy"].max_words == 300
    assert expanded["length_policy"].token_budget >= 768

    simple = resolve_response_length_policy("When was the last appointment?")
    unchanged = resolve_companion_response_strategy(
        simple, {"caregiver_selected_preferences": {"response_length": "expanded"}}
    )
    assert unchanged["length_policy"] == simple


def test_current_pause_overrides_expanded_preference_and_forbids_questions_and_lists():
    from app.services.response_length_policy import resolve_companion_response_strategy, response_strategy_violations

    base = resolve_response_length_policy("Please stop for now.")
    strategy = resolve_companion_response_strategy(
        base, {"caregiver_selected_preferences": {"response_length": "expanded"}},
        interaction_signals=("pause", "low_capacity"), interaction_mode="pause",
    )
    assert strategy["length_policy"].max_words == 60
    assert strategy["max_questions"] == 0
    assert strategy["max_list_items"] == 0
    assert strategy["max_optional_steps"] == 0
    assert response_strategy_violations("Would you like a checklist?", strategy) == ["question_budget_exceeded"]
    assert response_strategy_violations("- First step\n- Second step", strategy) == ["list_density_exceeded"]


def test_critical_safety_response_budget_is_immutable_under_preferences():
    from app.services.response_length_policy import resolve_companion_response_strategy

    base = resolve_response_length_policy("Mum is not breathing.")
    strategy = resolve_companion_response_strategy(
        base,
        {"caregiver_selected_preferences": {"response_length": "short", "interaction_density": "reduced"}},
        interaction_signals=("critical_safety",), interaction_mode="emergency",
    )
    assert strategy["length_policy"] == base
    assert strategy["critical_safety_budget_immutable"] is True


def test_critical_safety_overrides_simultaneous_pause_and_low_capacity_presentation_limits():
    from app.services.response_length_policy import (
        render_companion_response_strategy,
        resolve_companion_response_strategy,
    )

    base = resolve_response_length_policy("Mum is not breathing.")
    strategy = resolve_companion_response_strategy(
        base,
        {
            "caregiver_selected_preferences": {
                "response_length": "short",
                "interaction_density": "reduced",
            },
            "structured_capacity_report": {"capacity": "very_limited", "source": "caregiver_report"},
        },
        interaction_signals=("critical_safety", "low_capacity", "pause"),
        interaction_mode="emergency",
        question_budget=0,
        sentence_limit=2,
    )
    assert strategy["critical_safety_budget_immutable"] is True
    assert strategy["interaction_density"] == "standard"
    assert strategy["max_sentences"] is None
    assert strategy["max_list_items"] is None
    assert strategy["max_optional_steps"] is None
    assert strategy["no_forced_workflow"] is False
    assert strategy["acknowledge_specific_expression_first"] is False
    instructions = render_companion_response_strategy(strategy)
    assert "Critical safety takes precedence" in instructions
    assert "Use no more than" not in instructions
    assert "Offer no more than" not in instructions


def test_information_need_changes_explanation_posture_not_capacity_classification():
    from app.services.response_length_policy import resolve_companion_response_strategy

    base = resolve_response_length_policy("Explain what this means.")
    strategy = resolve_companion_response_strategy(
        base,
        {"response_adaptation": {
            "offer_explanation_when_information_need_reported": True,
            "consider_optional_practical_support": False,
        }},
    )
    assert strategy["explain_known_unknown_before_next_steps"] is True
    assert strategy["consider_optional_practical_support"] is False
    assert strategy["capacity_assessment_is_diagnostic"] is False


def test_response_strategy_validator_enforces_question_and_list_limits():
    from app.services.response_length_policy import response_strategy_violations

    strategy = {"max_questions": 1, "max_list_items": 2}
    assert response_strategy_violations("One question? Fine.", strategy) == []
    assert response_strategy_violations("First? Second?", strategy) == ["question_budget_exceeded"]
    assert response_strategy_violations("- One\n- Two\n- Three", strategy) == ["list_density_exceeded"]


def test_low_capacity_response_strategy_enforces_sentence_limit_from_turn_policy():
    from app.services.conversation_orchestrator import classify_turn_intent
    from app.services.response_length_policy import resolve_companion_response_strategy, response_strategy_violations

    intent = classify_turn_intent("I'm exhausted. I can't do much more.")
    base = resolve_response_length_policy("I'm exhausted. I can't do much more.")
    strategy = resolve_companion_response_strategy(
        base,
        {},
        interaction_signals=intent.interaction_signals,
        interaction_mode=intent.interaction_mode,
        question_budget=intent.interaction_question_budget,
        sentence_limit=intent.interaction_sentence_limit,
    )
    assert strategy["max_sentences"] == 2
    assert response_strategy_violations("That sounds exhausting. We can keep this simple.", strategy) == []
    assert response_strategy_violations(
        "That sounds exhausting. You have done a lot. We can keep this simple.",
        strategy,
    ) == ["sentence_budget_exceeded"]


def test_sentence_budget_does_not_split_common_titles_or_abbreviations():
    from app.services.response_length_policy import response_strategy_violations

    strategy = {"max_questions": 1, "max_sentences": 2, "max_list_items": 5}
    assert response_strategy_violations("Dr. Lee can explain this. You can ask for clarification.", strategy) == []


def test_pause_response_cannot_reopen_a_workflow_or_offer_new_tasks():
    from app.services.response_length_policy import response_strategy_violations

    strategy = {
        "mode": "pause",
        "max_questions": 0,
        "max_sentences": 2,
        "max_list_items": 0,
    }
    assert response_strategy_violations("I hear you. We can stop here.", strategy) == []
    assert response_strategy_violations(
        "I hear you. I can make a plan when you're ready.",
        strategy,
    ) == ["pause_reopens_workflow"]
    assert response_strategy_violations(
        "I hear you. Would you like a checklist?",
        strategy,
    ) == ["question_budget_exceeded", "pause_reopens_workflow"]
