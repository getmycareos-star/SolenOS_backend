from app.api.change import _validate_cide_outcome


def test_safety_status_is_only_recordable_for_an_immediate_safety_decision():
    assert _validate_cide_outcome(
        "immediate_safety_concern", "safety_status_checked", "happening_now",
    ) is None
    assert _validate_cide_outcome(
        "immediate_safety_concern", "safety_status_checked", "not_happening_now",
    ) is None
    assert _validate_cide_outcome(
        "immediate_safety_concern", "safety_status_checked", "emergency_services_contacted",
    ) is None
    assert _validate_cide_outcome(
        "immediate_safety_concern", "safety_status_checked", "unknown",
    ) is None
    assert _validate_cide_outcome(
        "prompt_professional_attention", "safety_status_checked", "happening_now",
    ) == "A safety status can only be recorded for an immediate safety concern"


def test_decision_outcome_event_and_status_pairs_are_semantically_bounded():
    assert _validate_cide_outcome(
        "immediate_safety_concern", "caregiver_response", "acknowledged",
    ) is None
    assert _validate_cide_outcome(
        "immediate_safety_concern", "caregiver_response", "happening_now",
    ) == "This outcome does not match the selected update type"
    assert _validate_cide_outcome(
        "positive_change", "outcome_observed", "improved",
    ) is None
    assert _validate_cide_outcome(
        "positive_change", "outcome_observed", "completed",
    ) == "This outcome does not match the selected update type"
    assert _validate_cide_outcome(
        "immediate_safety_concern", "unknown_event", "unknown",
    ) == "Unsupported decision outcome event"
