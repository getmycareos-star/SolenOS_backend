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
        [(event, "Mum slept poorly and woke several times overnight again.")],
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


def test_duplicate_candidates_return_only_a_bounded_original_note_preview():
    event = SimpleNamespace(id="event-preview", recorded_at=None)
    note = "Mum slept poorly and woke several times overnight. " + ("Additional detail. " * 30)
    matches = find_daily_care_duplicate_candidates(note, [(event, note)])
    assert len(matches) == 1
    assert len(matches[0]["preview"]) == 180
    assert matches[0]["preview"] == " ".join(note.split())[:180]


def test_duplicate_preview_extraction_never_returns_unrecognized_evidence_json():
    from app.services.daily_capture_duplicates import extract_original_daily_note

    event = SimpleNamespace(evidence_ids=["evidence-1"], description=None)
    evidence = SimpleNamespace(source_text='{"model_summary":"internal metadata","status":"processed"}')
    assert extract_original_daily_note(event, {"evidence-1": evidence}) is None


def test_duplicate_preview_extraction_returns_plain_original_note():
    from app.services.daily_capture_duplicates import extract_original_daily_note

    event = SimpleNamespace(evidence_ids=["evidence-1"], description=None)
    evidence = SimpleNamespace(source_text="Mum slept poorly overnight.")
    assert extract_original_daily_note(event, {"evidence-1": evidence}) == "Mum slept poorly overnight."


def test_deleted_or_unavailable_evidence_is_not_recovered_from_event_description():
    event = SimpleNamespace(
        id="event-deleted-source",
        recorded_at=None,
        evidence_ids=["deleted-evidence"],
        description='{"original_capture":{"notes":"Mum fell yesterday."}}',
    )
    assert extract_original_daily_note(event, {}) is None
