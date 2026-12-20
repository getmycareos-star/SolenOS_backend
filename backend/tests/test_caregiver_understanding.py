from app.services.caregiver_understanding import build_caregiver_understanding


def test_understanding_keeps_structured_capacity_and_dialogue_as_separate_sources():
    result = build_caregiver_understanding(
        {
            "caregiver_capacity": {
                "kind": "capacity_report",
                "capacity": "limited",
                "available_time": "limited",
                "source": "caregiver_report",
                "reported_at": "2026-12-01T09:00:00+00:00",
            },
            "caregiver_capacity_assessment": {
                "state": "emerging_pressure",
                "state_is_diagnostic": False,
                "thresholds_validated": False,
                "reason_codes": ["sleep_disruption_reported"],
                "pressure_dimensions": ["sleep"],
                "persistent_pressure_dimensions": [],
                "severe_pressure_dimensions": [],
                "dimensions": {
                    "sleep": {
                        "status": "reported",
                        "latest_value": "disrupted",
                        "occurred_at": "2026-12-01T09:00:00+00:00",
                        "persistent_pressure_reported": False,
                    }
                },
                "evidence": {"partial": False, "sample_truncated": False},
                "source_policy": "explicit_caregiver_reports_only",
            },
            "adaptation_preferences": {"response_length": "short", "interaction_density": "reduced"},
            "caregiver_demand_reconciliation": {
                "state": "partial",
                "partial": True,
                "scope": "caregiver_scoped",
                "responsibility_gaps_or_rejections": 2,
                "limitations": ["No rows does not prove no care work."],
            },
        },
        historical_dialogue_themes={
            "status": "available",
            "themes": [{
                "theme": "low_capacity",
                "report_count": 3,
                "distinct_session_count": 2,
                "reported_span_days": 10,
            }],
        },
    )

    assert result["structured_capacity_report"]["capacity"] == "limited"
    assert result["structured_capacity_assessment"]["state"] == "emerging_pressure"
    assert result["structured_capacity_assessment"]["dimensions"]["sleep"]["reported_at"] == "2026-12-01T09:00:00+00:00"
    assert result["caregiving_demand_reconciliation"]["status"] == "partial"
    assert result["caregiving_demand_reconciliation"]["responsibility_gaps_or_rejections"] == 2
    assert result["historical_dialogue_patterns"]["themes"][0]["theme"] == "low_capacity"
    assert result["historical_dialogue_patterns"]["current_state_established"] is False
    assert result["historical_dialogue_patterns"]["status"] == "separate_context_channel"
    assert result["response_adaptation"]["interaction_mode"] == "reduced_load"
    assert result["response_adaptation"]["max_follow_up_questions"] == 1
    assert result["response_adaptation"]["consider_optional_practical_support"] is True
    assert result["response_adaptation"]["not_a_diagnosis"] is True
    assert result["composite_wellbeing_score"] is None
    assert result["lcr_write"] is False


def test_no_reports_are_not_converted_to_wellbeing_or_zero_workload():
    result = build_caregiver_understanding({})
    assert result["status"] == "insufficient_information"
    assert result["structured_capacity_assessment"]["state"] == "insufficient_information"
    assert result["caregiving_demand_reconciliation"]["partial"] is True
    assert result["structured_capacity_report"]["source"] == "not_reported"


def test_dialogue_themes_are_metadata_only_and_never_copy_sensitive_excerpts():
    result = build_caregiver_understanding(
        {},
        historical_dialogue_themes={
            "status": "available",
            "themes": [{
                "theme": "grief_or_loss",
                "report_count": 2,
                "distinct_session_count": 2,
                "reported_span_days": 3,
                "examples": [{"excerpt": "Private caregiver statement"}],
            }],
        },
    )
    theme = result["historical_dialogue_patterns"]["themes"][0]
    assert "examples" not in theme
    assert "Private caregiver statement" not in str(result)


def test_information_need_adapts_explanation_without_misclassifying_capacity():
    result = build_caregiver_understanding({
        "caregiver_capacity_assessment": {
            "state": "support_or_information_need_reported",
            "dimensions": {
                "condition_understanding": {
                    "status": "reported",
                    "latest_value": "needs_explanation",
                    "occurred_at": "2026-12-01T09:00:00+00:00",
                }
            },
            "evidence": {"partial": False, "sample_truncated": False},
        }
    })
    adaptation = result["response_adaptation"]
    assert adaptation["offer_explanation_when_information_need_reported"] is True
    assert adaptation["consider_optional_practical_support"] is False
    assert adaptation["not_a_diagnosis"] is True


def test_explicit_limited_capacity_and_reported_pressure_select_short_response_length():
    limited = build_caregiver_understanding({
        "caregiver_capacity": {
            "kind": "capacity_report",
            "capacity": "limited",
            "source": "caregiver_report",
        }
    })
    pressure = build_caregiver_understanding({
        "caregiver_capacity": {
            "kind": "burden_report",
            "burden_signal_active": True,
            "source": "caregiver_report",
        },
        "caregiver_capacity_assessment": {
            "state": "increasing_strain",
            "dimensions": {},
            "evidence": {"partial": False, "sample_truncated": False},
        },
    })

    assert limited["response_adaptation"]["interaction_mode"] == "reduced_load"
    assert limited["response_adaptation"]["response_length"] == "short"
    assert pressure["response_adaptation"]["interaction_mode"] == "reduced_load"
    assert pressure["response_adaptation"]["response_length"] == "short"
    assert pressure["response_adaptation"]["safety_information_must_not_be_omitted"] is True

    from app.services.response_length_policy import (
        resolve_companion_response_strategy,
        resolve_response_length_policy,
    )

    ordinary_policy = resolve_response_length_policy("Explain the care history.")
    adapted = resolve_companion_response_strategy(
        ordinary_policy,
        limited,
    )
    assert adapted["length_policy"].max_words == 110
    assert adapted["interaction_density"] == "reduced"

    emergency_policy = resolve_response_length_policy("Mum is not breathing.")
    emergency = resolve_companion_response_strategy(
        emergency_policy,
        limited,
        interaction_signals=("critical_safety",),
        interaction_mode="emergency",
    )
    assert emergency["length_policy"] == emergency_policy
    assert emergency["critical_safety_budget_immutable"] is True


def test_explicit_reduced_interaction_preference_is_preserved_without_capacity_report():
    result = build_caregiver_understanding({
        "adaptation_preferences": {"interaction_density": "reduced"}
    })
    adaptation = result["response_adaptation"]
    assert adaptation["interaction_mode"] == "reduced_load"
    assert adaptation["basis"] == ["caregiver_selected_interaction_preference"]
    assert adaptation["safety_information_must_not_be_omitted"] is True
