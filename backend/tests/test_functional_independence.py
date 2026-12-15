from datetime import datetime, timedelta, timezone

from app.services.functional_independence import (
    build_functional_independence_intelligence,
    LEVELS,
)
from app.services.functional_independence_retrieval import load_functional_independence_baselines


def _row(*, obs_id, evidence_id, attribute="bathing.assistance_level",
         value="independent", occurred=None, person_id="person-1",
         status="reported", context=None, value_text=None, negated=False,
         source_span_start=None, source_span_end=None, observer_caregiver_id=None):
    now = occurred or datetime(2026, 1, 1, tzinfo=timezone.utc)
    return {
        "id": obs_id, "person_id": person_id, "evidence_id": evidence_id,
        "epistemic_status": status, "attribute": attribute,
        "normalized_value": value, "value_text": value_text,
        "occurred_at": now, "occurred_at_precision": "exact", "recorded_at": now,
        "context": context or {}, "source_passage": "caregiver source statement",
        "observer_label": "Family caregiver", "observer_caregiver_id": observer_caregiver_id, "negated": negated,
        "source_span_start": source_span_start, "source_span_end": source_span_end,
    }


def test_detects_increased_assistance_against_first_observed_reference():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        _row(obs_id="o1", evidence_id="e1", occurred=start, value="independent"),
        _row(obs_id="o2", evidence_id="e2", occurred=start + timedelta(days=30),
             value="partial physical assistance"),
    ]
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    profile = result["profiles"][0]
    assert profile["activity"] == "bathing"
    assert profile["baseline"]["level"] == "independent"
    assert profile["current"]["assistance_required"] == "partial_physical_assistance"
    assert profile["change"] == "increased_assistance"
    assert profile["review_flags"] == []
    assert profile["evidence_ids"] == ["e1", "e2"]
    assert profile["baseline"]["provisional"] is True
    assert profile["current"]["observer_label"] == "Family caregiver"
    assert profile["current"]["recorded_at"] is not None


def test_separates_demonstrated_ability_from_assistance_received():
    row = _row(
        obs_id="o1", evidence_id="e1", attribute="mobility",
        value=None, context={
            "demonstrated_ability": "independent",
            "assistance_received": "supervision",
        },
    )
    result = build_functional_independence_intelligence([row], person_id="person-1")
    current = result["profiles"][0]["current"]
    assert current["demonstrated_ability"] == "independent"
    assert current["assistance_received"] == "supervision"
    assert current["assistance_required"] is None


def test_silence_and_unstructured_activity_mentions_do_not_mean_decline():
    row = _row(
        obs_id="o1", evidence_id="e1", attribute="bathing",
        value=None, value_text="did not bathe today",
    )
    result = build_functional_independence_intelligence([row], person_id="person-1")
    assert result["profiles"] == []
    assert result["overall_interpretation"]["unobserved_activities_are_unknown"] is True
    assert result["overall_interpretation"]["status"] == "insufficient_evidence"


def test_excludes_inferred_negated_future_and_cross_person_records():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        _row(obs_id="i", evidence_id="ei", status="inferred", occurred=now),
        _row(obs_id="n", evidence_id="en", negated=True, occurred=now),
        _row(obs_id="f", evidence_id="ef", occurred=now + timedelta(days=1)),
        _row(obs_id="x", evidence_id="ex", person_id="person-2", occurred=now),
    ]
    result = build_functional_independence_intelligence(
        rows, person_id="person-1", as_of=now,
    )
    assert result["profiles"] == []
    assert result["excluded_counts"]["uncertain_or_inferred"] == 1
    assert result["excluded_counts"]["negated_or_ambiguous"] == 1
    assert result["excluded_counts"]["future_dated"] == 1


def test_deduplicates_same_source_occurrence_but_not_separate_events():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        _row(obs_id="o1", evidence_id="e1", occurred=now, value="independent"),
        _row(obs_id="o2", evidence_id="e1", occurred=now, value="independent"),
        _row(obs_id="o3", evidence_id="e1", occurred=now + timedelta(days=2), value="independent"),
    ]
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    assert result["profiles"][0]["observation_count"] == 2
    assert result["excluded_counts"]["duplicate_source_occurrence"] == 1


def test_assistance_scale_is_monotonic_and_complete():
    assert list(LEVELS.values()) == sorted(LEVELS.values())
    assert len(LEVELS) == 7


def test_no_profile_claims_a_clinical_diagnosis_or_causation():
    result = build_functional_independence_intelligence([], person_id="person-1")
    assert result["overall_interpretation"]["causation_assessed"] is False
    assert result["overall_interpretation"]["clinical_diagnosis_made"] is False



def test_unverified_event_time_cannot_establish_a_functional_baseline():
    row = _row(obs_id="o1", evidence_id="e1")
    row["occurred_at_precision"] = "legacy_unverified"
    result = build_functional_independence_intelligence([row], person_id="person-1")
    assert result["profiles"] == []
    assert result["excluded_counts"]["missing_event_time_or_source"] == 1


def test_preserved_ability_and_potential_support_gap_are_reported_separately():
    row = _row(
        obs_id="o1", evidence_id="e1", attribute="bathing.assistance_level",
        value="substantial assistance",
        context={
            "demonstrated_ability": "independent",
            "assistance_received": "partial physical assistance",
        },
    )
    result = build_functional_independence_intelligence([row], person_id="person-1")
    profile = result["profiles"][0]
    assert profile["preserved_ability_observed"] is True
    assert profile["potential_support_gap"] == "potential_support_gap"
    assert result["support_implications"]["caregiver_burden_measured"] is False



def test_does_not_compare_assistance_required_with_demonstrated_ability():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        _row(
            obs_id="required-1",
            evidence_id="e1",
            attribute="bathing.assistance_level",
            value="independent",
            occurred=start,
        ),
        _row(
            obs_id="ability-2",
            evidence_id="e2",
            attribute="bathing.ability_level",
            value="fully dependent",
            occurred=start + timedelta(days=30),
        ),
    ]
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    profile = result["profiles"][0]
    assert profile["change"] == "insufficient_history"
    assert profile["change_basis"] == "insufficient_distinct_occasions"
    assert profile["measure_profiles"]["assistance_required"]["change"] == "insufficient_history"
    assert profile["measure_profiles"]["demonstrated_ability"]["change"] == "insufficient_history"


def test_unspecified_assistance_levels_never_crash_or_create_false_support_gap():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        _row(
            obs_id="unspecified-1",
            evidence_id="e1",
            attribute="bathing.assistance_level",
            value="assistance unspecified",
            occurred=start,
        ),
        _row(
            obs_id="specified-2",
            evidence_id="e2",
            attribute="bathing.assistance_level",
            value="partial physical assistance",
            occurred=start + timedelta(days=30),
            context={"assistance_received": "assistance unspecified"},
        ),
    ]
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    profile = result["profiles"][0]
    assert profile["change"] == "not_comparable_levels"
    assert profile["potential_support_gap"] == "not_assessable_from_recorded_levels"



def test_variable_assistance_history_is_not_reduced_to_endpoint_direction():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        _row(
            obs_id="variable-1",
            evidence_id="e1",
            attribute="bathing.assistance_level",
            value="independent",
            occurred=start,
        ),
        _row(
            obs_id="variable-2",
            evidence_id="e2",
            attribute="bathing.assistance_level",
            value="total assistance",
            occurred=start + timedelta(days=15),
        ),
        _row(
            obs_id="variable-3",
            evidence_id="e3",
            attribute="bathing.assistance_level",
            value="verbal prompting",
            occurred=start + timedelta(days=30),
        ),
    ]
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    profile = result["profiles"][0]
    assert profile["change"] == "variable_assistance"
    assert profile["change_basis"] == "same_measure_observation_sequence"
    assert profile["observations_compared"] == 3
    assert profile["observations_compared"] == 3



def test_same_day_distinct_source_spans_are_not_collapsed_as_duplicate_observations():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        _row(
            obs_id="morning", evidence_id="same-document", occurred=start,
            value="independent", source_span_start=0, source_span_end=42,
        ),
        _row(
            obs_id="evening", evidence_id="same-document", occurred=start,
            value="partial physical assistance", source_span_start=100, source_span_end=160,
        ),
    ]
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    profile = result["profiles"][0]
    assert profile["observation_count"] == 2
    assert profile["change"] == "conflicting_reports"
    assert profile["current"] is None
    assert profile["same_time_disagreements"][0]["conflict_type"] == "same_time_reports_differ"



def test_help_received_alone_is_preserved_without_becoming_an_ability_or_need_measure():
    row = _row(
        obs_id="help-received-only",
        evidence_id="e-help-received",
        attribute="bathing.assistance_received",
        value="assistance_unspecified",
        context={"assistance_received": "assistance_unspecified"},
    )
    result = build_functional_independence_intelligence([row], person_id="person-1")
    profile = result["profiles"][0]
    assert profile["baseline"] is None
    assert profile["current"] is None
    assert profile["change"] == "insufficient_structured_assistance_evidence"
    assert profile["latest_help_received"]["level"] == "assistance_unspecified"
    assert profile["potential_support_gap"] is None


def test_corrected_reviewed_statements_without_original_source_span_remain_distinct():
    occurred = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        _row(
            obs_id="reviewed-correction-one",
            evidence_id="same-daily-entry",
            attribute="bathing.assistance_received",
            value="assistance_unspecified",
            occurred=occurred,
            context={"assistance_received": "assistance_unspecified", "source_kind": "caregiver_reviewed_daily_capture"},
        ),
        _row(
            obs_id="reviewed-correction-two",
            evidence_id="same-daily-entry",
            attribute="bathing.assistance_received",
            value="assistance_unspecified",
            occurred=occurred,
            context={"assistance_received": "assistance_unspecified", "source_kind": "caregiver_reviewed_daily_capture"},
        ),
    ]
    for row in rows:
        row["source_kind"] = "caregiver_reviewed_daily_capture"
        row["source_span_start"] = None
        row["source_span_end"] = None
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    profile = result["profiles"][0]
    assert profile["observation_count"] == 2
    assert profile["current"] is None
    assert profile["latest_help_received"] is not None



def test_same_time_conflicting_caregiver_reports_are_not_fabricated_into_a_trend():
    occurred = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
    rows = [
        _row(
            obs_id="caregiver-a", evidence_id="evidence-a",
            occurred=occurred, value="verbal prompting",
        ),
        _row(
            obs_id="caregiver-b", evidence_id="evidence-b",
            occurred=occurred, value="substantial assistance",
        ),
    ]
    rows[0]["observer_caregiver_id"] = "caregiver-a"
    rows[1]["observer_caregiver_id"] = "caregiver-b"
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    profile = result["profiles"][0]
    assert profile["change"] == "conflicting_reports"
    assert profile["baseline"] is None
    assert profile["current"] is None
    assert profile["has_unresolved_same_time_disagreement"] is True
    assert profile["same_time_disagreements"][0]["evidence_ids"] == [
        "evidence-a", "evidence-b"
    ]
    assert set(profile["evidence_ids"]) == {"evidence-a", "evidence-b"}


def test_same_time_corroboration_is_one_occasion_not_a_longitudinal_no_change():
    occurred = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
    rows = [
        _row(obs_id="caregiver-a", evidence_id="evidence-a", occurred=occurred),
        _row(obs_id="caregiver-b", evidence_id="evidence-b", occurred=occurred),
    ]
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    profile = result["profiles"][0]
    assert profile["change"] == "insufficient_history"
    assert profile["observations_compared"] == 1
    assert profile["same_time_disagreements"] == []



def test_ability_and_assistance_required_have_independent_longitudinal_timelines():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        _row(obs_id="need-1", evidence_id="e1", attribute="bathing.assistance_level",
             value="independent", occurred=start),
        _row(obs_id="ability-2", evidence_id="e2", attribute="bathing.ability_level",
             value="fully dependent", occurred=start + timedelta(days=30)),
        _row(obs_id="need-3", evidence_id="e3", attribute="bathing.assistance_level",
             value="verbal prompting", occurred=start + timedelta(days=60)),
    ]
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    profile = result["profiles"][0]
    assert profile["change"] == "increased_assistance"
    assert profile["measure_profiles"]["assistance_required"]["change"] == "increased_assistance"
    assert profile["measure_profiles"]["demonstrated_ability"]["change"] == "insufficient_history"
    assert profile["measure_profiles"]["assistance_required"]["observations_compared"] == 2


def test_same_exact_time_different_levels_are_conflicts_not_an_ordered_same_day_trend():
    start = datetime(2026, 1, 1, 9, tzinfo=timezone.utc)
    rows = [
        _row(obs_id="morning-a", evidence_id="source-a", occurred=start,
             value="independent", source_span_start=0, source_span_end=30),
        _row(obs_id="morning-b", evidence_id="source-b", occurred=start,
             value="partial physical assistance", source_span_start=0, source_span_end=40),
    ]
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    profile = result["profiles"][0]
    assert profile["change"] == "conflicting_reports"
    assert profile["current"] is None
    assert profile["same_time_disagreements"][0]["conflict_type"] == "same_time_reports_differ"


def test_date_only_same_day_reports_are_not_sorted_into_a_false_trend():
    day = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        _row(obs_id="date-a", evidence_id="source-a", occurred=day, value="independent"),
        _row(obs_id="date-b", evidence_id="source-b", occurred=day, value="substantial assistance"),
    ]
    for row in rows:
        row["occurred_at_precision"] = "date"
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    profile = result["profiles"][0]
    assert profile["change"] == "conflicting_reports"
    assert profile["current"] is None
    assert profile["same_time_disagreements"][0]["conflict_type"] == "same_date_reports_differ"


def test_date_only_observations_on_different_days_can_be_compared_without_intraday_order():
    first = datetime(2026, 1, 1, tzinfo=timezone.utc)
    second = datetime(2026, 2, 1, tzinfo=timezone.utc)
    rows = [
        _row(obs_id="date-first", evidence_id="source-a", occurred=first, value="independent"),
        _row(obs_id="date-second", evidence_id="source-b", occurred=second, value="verbal prompting"),
    ]
    for row in rows:
        row["occurred_at_precision"] = "date"
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    profile = result["profiles"][0]
    assert profile["change"] == "increased_assistance"
    assert profile["measure_profiles"]["assistance_required"]["coverage"]["recorded_observation_days"] == 2
    assert profile["measure_profiles"]["assistance_required"]["coverage"]["coverage_fraction"] is None


def test_single_large_increase_does_not_create_prompt_urgency_or_claim_persistence():
    first = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        _row(obs_id="base", evidence_id="e1", occurred=first, value="independent"),
        _row(obs_id="latest", evidence_id="e2", occurred=first + timedelta(days=1),
             value="fully dependent"),
    ]
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    profile = result["profiles"][0]
    assert profile["change"] == "increased_assistance"
    assert profile["review_flags"] == []
    trend = profile["measure_profiles"]["assistance_required"]["trend_assessment"]
    assert trend["persistence_established"] is False
    assert trend["repeated_increase_days"] == 1


def test_recorded_coverage_is_not_misrepresented_as_observation_coverage():
    first = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        _row(obs_id="one", evidence_id="e1", occurred=first, value="independent"),
        _row(obs_id="two", evidence_id="e2", occurred=first + timedelta(days=60),
             value="independent"),
    ]
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    coverage = result["profiles"][0]["coverage"]["measures"]["assistance_required"]
    assert coverage["recorded_observation_days"] == 2
    assert coverage["span_days"] == 60
    assert coverage["observation_frequency_known"] is False
    assert coverage["coverage_fraction"] is None



def test_conflicting_functional_reports_produce_optional_source_linked_question_not_a_task():
    occurred = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
    rows = [
        _row(obs_id="a", evidence_id="e-a", occurred=occurred, value="verbal prompting"),
        _row(obs_id="b", evidence_id="e-b", occurred=occurred, value="substantial assistance"),
    ]
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    candidates = result["caregiver_follow_up_candidates"]
    assert len(candidates) == 1
    assert "same occasion" in candidates[0]["question"].lower()
    assert candidates[0]["evidence_ids"] == ["e-a", "e-b"]
    assert candidates[0]["conversation_only"] is True
    assert candidates[0]["persisted_question"] is False
    assert candidates[0]["creates_task"] is False
    assert result["follow_up_policy"]["maximum_questions_per_companion_turn"] == 1


def test_single_increased_assistance_change_offers_temporal_question_without_claiming_cause():
    first = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        _row(obs_id="base", evidence_id="e1", occurred=first, value="independent"),
        _row(obs_id="later", evidence_id="e2", occurred=first + timedelta(days=30),
             value="partial physical assistance"),
    ]
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    question = result["caregiver_follow_up_candidates"][0]
    assert "suddenly" in question["question"].lower()
    assert "cause" not in question["question"].lower()
    assert question["creates_task"] is False



def test_qualified_activity_baseline_replaces_first_observation_as_comparison_anchor():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    baseline_end = start + timedelta(days=30)
    rows = [
        _row(obs_id="before-baseline", evidence_id="e-before", occurred=start,
             value="fully dependent"),
        _row(obs_id="after-one", evidence_id="e-after-one", occurred=baseline_end + timedelta(days=1),
             value="verbal prompting"),
        _row(obs_id="after-two", evidence_id="e-after-two", occurred=baseline_end + timedelta(days=15),
             value="partial physical assistance"),
    ]
    baseline = {
        "baseline_id": "qualified-bathing-baseline",
        "activity": "bathing",
        "measure": "assistance_required",
        "level": "independent",
        "window_start": start,
        "window_end": baseline_end,
        "event_count": 8,
        "evidence_ids": ["baseline-evidence"],
        "qualification": "coverage_qualified_personal_historical_baseline",
        "baseline_source": "persisted_personal_historical_baseline",
        "provisional": False,
        "documentation_bias_assessed": True,
    }
    result = build_functional_independence_intelligence(
        rows, person_id="person-1", activity_baselines=[baseline],
    )
    profile = result["profiles"][0]
    track = profile["measure_profiles"]["assistance_required"]
    assert profile["baseline"]["level"] == "independent"
    assert profile["baseline"]["provisional"] is False
    assert profile["baseline"]["baseline_id"] == "qualified-bathing-baseline"
    assert profile["current"]["assistance_required"] == "partial_physical_assistance"
    assert profile["change"] == "increased_assistance"
    assert track["baseline_qualification"] == "coverage_qualified_personal_historical_baseline"
    assert track["observations_compared"] == 3
    assert "e-before" not in profile["current"]["evidence_ids"]


def test_qualified_activity_baseline_is_never_reused_for_another_activity_or_measure():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        _row(obs_id="bathing", evidence_id="e1", attribute="bathing.assistance_level",
             value="partial physical assistance", occurred=start + timedelta(days=30)),
        _row(obs_id="dressing", evidence_id="e2", attribute="dressing.assistance_level",
             value="partial physical assistance", occurred=start + timedelta(days=30)),
    ]
    baseline = {
        "baseline_id": "bathing-only",
        "activity": "bathing",
        "measure": "assistance_required",
        "level": "independent",
        "window_end": start,
        "event_count": 5,
        "evidence_ids": ["baseline-evidence"],
        "qualification": "coverage_qualified_personal_historical_baseline",
        "baseline_source": "persisted_personal_historical_baseline",
        "provisional": False,
        "documentation_bias_assessed": True,
    }
    result = build_functional_independence_intelligence(
        rows, person_id="person-1", activity_baselines=[baseline],
    )
    bathing = next(item for item in result["profiles"] if item["activity"] == "bathing")
    dressing = next(item for item in result["profiles"] if item["activity"] == "dressing")
    assert bathing["baseline"]["provisional"] is False
    assert dressing["baseline"]["provisional"] is True



def test_repeated_increase_review_flag_requires_more_than_one_later_observation_day():
    first = datetime(2026, 1, 1, 9, tzinfo=timezone.utc)
    rows = [
        _row(obs_id="base", evidence_id="e1", occurred=first, value="independent"),
        _row(obs_id="later-1", evidence_id="e2", occurred=first + timedelta(days=7),
             value="partial physical assistance"),
        _row(obs_id="later-2", evidence_id="e3", occurred=first + timedelta(days=14),
             value="partial physical assistance"),
    ]
    baseline = {
        "baseline_id": "review-qualified-baseline",
        "activity": "bathing",
        "measure": "assistance_required",
        "level": "independent",
        "window_start": first - timedelta(days=30),
        "window_end": first - timedelta(days=1),
        "event_count": 8,
        "evidence_ids": ["baseline-evidence"],
        "qualification": "coverage_qualified_personal_historical_baseline",
        "provisional": False,
        "documentation_bias_assessed": True,
    }
    result = build_functional_independence_intelligence(
        rows, person_id="person-1", activity_baselines=[baseline],
    )
    profile = result["profiles"][0]
    assert profile["change"] == "increased_assistance"
    assert profile["measure_profiles"]["assistance_required"]["repeated_increase_days"] == 2
    assert profile["review_flags"][0]["type"] == "repeated_functional_change_review"
    assert profile["review_flags"][0]["clinical_urgency"] == "not_assessed"



def test_demonstrated_ability_change_uses_ability_language_not_help_language():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        _row(obs_id="ability-base", evidence_id="e1", attribute="bathing.ability_level",
             value="independent", occurred=start),
        _row(obs_id="ability-later", evidence_id="e2", attribute="bathing.ability_level",
             value="fully dependent", occurred=start + timedelta(days=30)),
    ]
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    profile = result["profiles"][0]
    ability = profile["measure_profiles"]["demonstrated_ability"]
    assert ability["change"] == "reduced_ability"
    assert ability["trend_assessment"]["direction"] == "less_ability_demonstrated"
    assert ability["trend_assessment"]["net_ability_level_change"] == -6
    assert profile["caregiver_follow_up_candidates"][0]["measure"] == "demonstrated_ability"
    assert "what changed in what the person could do" in profile["caregiver_follow_up_candidates"][0]["question"].lower()


def test_improved_demonstrated_ability_is_not_labelled_reduced_assistance():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        _row(obs_id="ability-base", evidence_id="e1", attribute="bathing.ability_level",
             value="fully dependent", occurred=start),
        _row(obs_id="ability-later", evidence_id="e2", attribute="bathing.ability_level",
             value="independent", occurred=start + timedelta(days=30)),
    ]
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    ability = result["profiles"][0]["measure_profiles"]["demonstrated_ability"]
    assert ability["change"] == "increased_ability"
    assert ability["trend_assessment"]["direction"] == "more_ability_demonstrated"



def test_independent_with_difficulty_is_preserved_as_an_ability_not_lost_independence():
    occurred = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
    row = _row(
        obs_id="difficulty",
        evidence_id="e-difficulty",
        attribute="bathing.ability_level",
        value="independent with difficulty",
        occurred=occurred,
    )
    result = build_functional_independence_intelligence([row], person_id="person-1")
    profile = result["profiles"][0]
    assert profile["preserved_ability_observed"] is True
    assert profile["measure_profiles"]["demonstrated_ability"]["current"]["level"] == "independent_with_difficulty"



def test_reporter_identity_counts_do_not_collapse_shared_display_labels():
    occurred = datetime(2026, 1, 1, 9, tzinfo=timezone.utc)
    rows = [
        _row(obs_id="o1", evidence_id="e1", occurred=occurred, value="verbal prompting",
             observer_caregiver_id="caregiver-1"),
        _row(obs_id="o2", evidence_id="e2", occurred=occurred, value="verbal prompting",
             observer_caregiver_id="caregiver-2"),
    ]
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    track = result["profiles"][0]["measure_profiles"]["assistance_required"]
    assert track["distinct_reporter_identity_count"] == 2
    assert track["reporter_identity_coverage"] == "complete"
    assert track["baseline"]["reporters"] == ["Family caregiver"]
    assert track["baseline"]["distinct_reporter_identity_count"] == 2


def test_repeated_reports_from_one_caregiver_are_not_counted_as_multiple_reporters():
    first = datetime(2026, 1, 1, 9, tzinfo=timezone.utc)
    second = first + timedelta(days=7)
    rows = [
        _row(obs_id="o1", evidence_id="e1", occurred=first, value="independent",
             observer_caregiver_id="caregiver-1"),
        _row(obs_id="o2", evidence_id="e2", occurred=second, value="verbal prompting",
             observer_caregiver_id="caregiver-1"),
    ]
    result = build_functional_independence_intelligence(rows, person_id="person-1")
    track = result["profiles"][0]["measure_profiles"]["assistance_required"]
    assert track["distinct_reporter_identity_count"] == 1
    assert track["reporter_identity_coverage"] == "complete"


def test_currentness_unavailable_is_not_misreported_as_history_truncation():
    occurred = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
    row = _row(
        obs_id="currentness-partial",
        evidence_id="currentness-evidence",
        attribute="bathing.ability_level",
        value="verbal prompting",
        occurred=occurred,
    )
    result = build_functional_independence_intelligence(
        [row],
        person_id="person-1",
        truncated=False,
        currentness_complete=False,
    )
    assert result["truncated"] is False
    assert result["currentness_check_complete"] is False
    assert result["retrieval_status"] == "partial_currentness_unavailable"
    assert result["overall_interpretation"]["status"] == "partial_currentness_unavailable"
    assert result["profiles"][0]["coverage"]["assertion_currentness_check_complete"] is False
    assert any("could not be checked for correction/currentness" in item for item in result["profiles"][0]["limitations"])
    assert any("functional conclusions are incomplete" in item for item in result["limitations"])


def test_currentness_complete_empty_history_remains_distinct_from_unavailable_history():
    result = build_functional_independence_intelligence(
        [],
        person_id="person-1",
        truncated=False,
        currentness_complete=True,
    )
    assert result["truncated"] is False
    assert result["currentness_check_complete"] is True
    assert result["retrieval_status"] == "empty"
    assert result["overall_interpretation"]["status"] == "insufficient_evidence"


def test_persisted_functional_baselines_are_withheld_when_currentness_cannot_be_checked():
    class QueryMustNotRun:
        def query(self, *_args, **_kwargs):
            raise AssertionError("Persisted baselines must not be loaded when currentness is unavailable.")

    assert load_functional_independence_baselines(
        QueryMustNotRun(),
        "person-1",
        currentness_complete=False,
    ) == []
