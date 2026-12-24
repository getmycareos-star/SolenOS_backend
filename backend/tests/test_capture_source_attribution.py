from datetime import datetime, timezone

from app.services.capture_source_attribution import build_source_attribution_suggestions


def test_reporter_suggestion_is_source_grounded_and_not_a_caregiver_identity():
    result = build_source_attribution_suggestions(
        "My sister noticed Mum was more confused yesterday.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="America/New_York",
        timezone_configured=True,
    )
    assert result["reporter_suggestion"] == "My sister"
    assert result["reporter_source_phrase"] == "My sister noticed"
    assert result["reporter_requires_confirmation"] is True


def test_yesterday_is_resolved_against_saved_recording_time_and_configured_timezone():
    result = build_source_attribution_suggestions(
        "Mum slept poorly yesterday.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="America/Los_Angeles",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] == "2026-12-23"
    assert result["event_time_precision"] == "date"
    assert result["event_time_requires_confirmation"] is True


def test_last_night_resolves_to_previous_local_date_without_inventing_time():
    result = build_source_attribution_suggestions(
        "Mum was awake last night.",
        reference_at=datetime(2026, 12, 24, 20, tzinfo=timezone.utc),
        caregiver_timezone="America/Los_Angeles",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] == "2026-12-23"
    assert result["event_time_precision"] == "date"
    assert result["event_time_requires_confirmation"] is True


def test_relative_date_is_not_resolved_without_configured_timezone():
    result = build_source_attribution_suggestions(
        "She fell yesterday.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=False,
    )
    assert result["suggested_event_date"] is None
    assert result["event_time_requires_confirmation"] is True


def test_invalid_explicit_date_is_not_suggested():
    result = build_source_attribution_suggestions(
        "The note says 2026-02-31.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] is None


def test_multiple_date_references_are_not_resolved_by_first_match():
    result = build_source_attribution_suggestions(
        "Mum was confused yesterday, not today.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="America/Los_Angeles",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] is None
    assert "more than one date reference" in result["event_time_note"]


def test_negated_relative_date_is_not_suggested():
    result = build_source_attribution_suggestions(
        "Mum did not fall yesterday.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="America/Los_Angeles",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] is None
    assert "negate" in result["event_time_note"]


def test_uncertain_relative_date_is_not_auto_suggested():
    result = build_source_attribution_suggestions(
        "I think Mum may have fallen yesterday, but I cannot remember.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="America/Los_Angeles",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] is None
    assert "uncertain" in result["event_time_note"]


def test_reported_by_nurse_is_extracted_as_a_suggestion_not_identity():
    result = build_source_attribution_suggestions(
        "Reported by the nurse: Mum refused lunch.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["reporter_suggestion"] == "The nurse"
    assert result["reporter_requires_confirmation"] is True


def test_according_to_relative_is_extracted_as_reporter():
    result = build_source_attribution_suggestions(
        "According to my brother, Mum slept through the night.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["reporter_suggestion"] == "My brother"
    assert result["reporter_requires_confirmation"] is True


def test_two_days_ago_uses_saved_recording_time_in_caregiver_timezone():
    result = build_source_attribution_suggestions(
        "Mum was unsettled two days ago.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="America/Los_Angeles",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] == "2026-12-22"
    assert result["event_time_precision"] == "date"


def test_relative_week_offset_is_date_only_and_requires_confirmation():
    result = build_source_attribution_suggestions(
        "The nurse called three weeks ago.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] == "2026-12-03"
    assert result["event_time_precision"] == "date"


def test_according_to_the_nurse_is_extracted_as_reporter():
    result = build_source_attribution_suggestions(
        "According to the nurse, Mum refused lunch.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["reporter_suggestion"] == "The nurse"
    assert result["reporter_requires_confirmation"] is True


def test_multiple_different_reporters_are_not_collapsed_to_one():
    result = build_source_attribution_suggestions(
        "My sister noticed Mum was confused. The nurse reported she was calmer later.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["reporter_suggestion"] is None
    assert result["reporter_requires_confirmation"] is False


def test_uncertainty_after_relative_date_prevents_automatic_date_proposal():
    result = build_source_attribution_suggestions(
        "Mum may have fallen yesterday, I think.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] is None
    assert "uncertain" in result["event_time_note"]


def test_neutral_no_change_wording_does_not_trigger_negation_guard():
    result = build_source_attribution_suggestions(
        "No change since yesterday.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] == "2026-12-23"


def test_named_reporter_is_preserved_without_assigning_a_caregiver_identity():
    result = build_source_attribution_suggestions(
        "Reported by Jane Smith: Mum refused lunch.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["reporter_suggestion"] == "Jane Smith"
    assert result["reporter_requires_confirmation"] is True


def test_named_family_reporter_is_preserved():
    result = build_source_attribution_suggestions(
        "My sister Sarah noticed Mum was unsettled.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["reporter_suggestion"] == "My sister Sarah"


def test_multiple_distinct_reporters_are_not_arbitrarily_selected():
    result = build_source_attribution_suggestions(
        "My sister noticed Mum was confused. The nurse reported that she slept poorly.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["reporter_suggestion"] is None
    assert result["reporter_requires_confirmation"] is False
    assert "more than one reporter" in result["reporter_ambiguity_note"]


def test_tomorrow_is_never_proposed_as_an_already_occurred_event():
    result = build_source_attribution_suggestions(
        "Mum has an appointment tomorrow.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] is None
    assert "future or planned" in result["event_time_note"]


def test_explicit_future_calendar_date_is_not_proposed_as_past_event():
    result = build_source_attribution_suggestions(
        "Mum's appointment is on 2027-01-03.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] is None
    assert "after this update was recorded" in result["event_time_note"]


def test_this_evening_is_not_suggested_before_evening_has_started():
    result = build_source_attribution_suggestions(
        "Mum became agitated this evening.",
        reference_at=datetime(2026, 12, 24, 12, tzinfo=timezone.utc),
        caregiver_timezone="America/Los_Angeles",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] is None
    assert "may not have happened yet" in result["event_time_note"]


def test_last_weekday_resolves_to_most_recent_past_occurrence():
    result = build_source_attribution_suggestions(
        "Mum was unsettled last Monday.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] == "2026-12-21"
    assert result["event_time_precision"] == "date"


def test_unqualified_weekday_is_not_guessed():
    result = build_source_attribution_suggestions(
        "Mum was unsettled on Monday.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] is None
    assert "weekday without 'last'" in result["event_time_note"]


def test_iso_date_conflicting_with_weekday_is_not_auto_selected():
    result = build_source_attribution_suggestions(
        "Mum was unsettled on 2026-12-21 or Monday.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] is None
    assert "more than one date reference" in result["event_time_note"]


def test_last_weekday_phrase_is_not_confused_with_unqualified_weekday():
    result = build_source_attribution_suggestions(
        "Mum was unsettled last Monday.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] == "2026-12-21"


def test_this_morning_is_not_suggested_before_morning_has_elapsed():
    result = build_source_attribution_suggestions(
        "Mum became agitated this morning.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="America/Los_Angeles",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] is None
    assert "may not have happened yet" in result["event_time_note"]


def test_earlier_today_uses_the_recording_date():
    result = build_source_attribution_suggestions(
        "Mum was restless earlier today.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="America/Los_Angeles",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] == "2026-12-24"
    assert result["event_time_phrase"] == "earlier today"


def test_two_nights_ago_resolves_to_date_only():
    result = build_source_attribution_suggestions(
        "Mum was awake two nights ago.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] == "2026-12-22"
    assert result["event_time_precision"] == "date"


def test_this_morning_before_dawn_is_not_assumed_to_have_happened():
    result = build_source_attribution_suggestions(
        "Mum was restless this morning.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="America/Los_Angeles",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] is None
    assert "may not have happened yet" in result["event_time_note"]


def test_extended_family_relationship_is_supported_as_a_reporter():
    result = build_source_attribution_suggestions(
        "My cousin noticed Mum was less steady today.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["reporter_suggestion"] == "My cousin"


def test_home_health_aide_is_supported_as_a_reporter():
    result = build_source_attribution_suggestions(
        "The home health aide reported that Mum refused lunch.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["reporter_suggestion"] == "The home health aide"


def test_caregiver_reporting_by_phone_call_is_detected():
    result = build_source_attribution_suggestions(
        "My daughter called and said Mum was more confused.",
        reference_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        caregiver_timezone="UTC",
        timezone_configured=True,
    )
    assert result["reporter_suggestion"] == "My daughter"
    assert result["reporter_source_phrase"] == "My daughter called"
