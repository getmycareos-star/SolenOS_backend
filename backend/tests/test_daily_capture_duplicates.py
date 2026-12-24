from types import SimpleNamespace

from app.services.daily_capture_duplicates import find_daily_care_duplicate_candidates, normalize_daily_care_text


def test_daily_care_duplicate_detection_identifies_exact_original_wording():
    event = SimpleNamespace(id="event-1", recorded_at=None)
    matches = find_daily_care_duplicate_candidates(
        "Mum slept poorly and woke several times overnight.",
        [(event, "Mum slept poorly and woke several times overnight.")],
    )
    assert len(matches) == 1
    assert matches[0]["match_type"] == "same_wording"


def test_daily_care_duplicate_detection_is_a_candidate_not_a_blocking_write():
    event = SimpleNamespace(id="event-2", recorded_at=None)
    matches = find_daily_care_duplicate_candidates(
        "Mum slept poorly and woke several times overnight.",
        [(event, "Mum slept poorly and woke several times during the night.")],
    )
    assert matches
    assert matches[0]["match_type"] == "similar_wording"


def test_short_notes_are_only_flagged_when_the_wording_is_exact():
    event = SimpleNamespace(id="event-3", recorded_at=None)
    assert find_daily_care_duplicate_candidates("Mum fell today", [(event, "Mum fell")]) == []
    assert find_daily_care_duplicate_candidates("Mum fell today", [(event, "Mum fell today")])


def test_normalization_ignores_case_and_repeated_whitespace():
    left, left_tokens = normalize_daily_care_text("MUM   slept poorly")
    right, right_tokens = normalize_daily_care_text("mum slept poorly")
    assert left == right
    assert left_tokens == right_tokens
