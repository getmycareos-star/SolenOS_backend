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


def test_last_night_is_not_guessed_when_recorded_later_in_the_day():
    result = build_source_attribution_suggestions(
        "Mum was awake last night.",
        reference_at=datetime(2026, 12, 24, 20, tzinfo=timezone.utc),
        caregiver_timezone="America/Los_Angeles",
        timezone_configured=True,
    )
    assert result["suggested_event_date"] is None
    assert "more than one calendar date" in result["event_time_note"]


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
