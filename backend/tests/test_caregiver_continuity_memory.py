from app.services.caregiver_continuity_memory import summarize_repeated_caregiver_themes


def message(message_id, session_id, content, recorded_at):
    return {
        "id": message_id,
        "session_id": session_id,
        "role": "user",
        "prompt_excerpt": content,
        "recorded_at": recorded_at,
    }


def test_repeated_explicit_theme_requires_distinct_sessions_and_preserves_sources():
    result = summarize_repeated_caregiver_themes([
        message("m1", "s1", "I am exhausted and have no energy.", "2026-12-01T09:00:00Z"),
        message("m2", "s1", "I am exhausted again.", "2026-12-01T10:00:00Z"),
        message("m3", "s2", "I am exhausted from caring for Dad.", "2026-12-03T09:00:00Z"),
    ])

    assert result["status"] == "available"
    assert len(result["themes"]) == 1
    theme = result["themes"][0]
    assert theme["theme"] == "low_capacity"
    assert theme["report_count"] == 3
    assert theme["distinct_session_count"] == 2
    assert theme["latest_reported_at"] == "2026-12-03T09:00:00Z"
    assert len(theme["examples"]) == 2
    assert "not evidence of the caregiver's current state" in theme["interpretation_limit"]


def test_repetition_within_one_session_does_not_establish_continuity():
    result = summarize_repeated_caregiver_themes([
        message("m1", "s1", "I feel lonely.", "2026-12-01T09:00:00Z"),
        message("m2", "s1", "I still feel lonely.", "2026-12-01T10:00:00Z"),
    ])

    assert result["status"] == "no_repeated_theme_established"
    assert result["themes"] == []


def test_missing_session_or_message_identity_cannot_establish_recurrence():
    result = summarize_repeated_caregiver_themes([
        message("m1", "", "I am exhausted.", "2026-12-01T09:00:00Z"),
        message("", "s2", "I am exhausted.", "2026-12-02T09:00:00Z"),
        message("m3", "s3", "I am exhausted.", "2026-12-03T09:00:00Z"),
    ])

    assert result["themes"] == []
    assert result["source_message_count"] == 1


def test_duplicate_message_ids_are_counted_once():
    duplicate = message("m1", "s1", "I am exhausted.", "2026-12-01T09:00:00Z")
    result = summarize_repeated_caregiver_themes([
        duplicate,
        duplicate,
        message("m2", "s2", "I am exhausted.", "2026-12-02T09:00:00Z"),
    ])

    assert result["themes"][0]["report_count"] == 2
    assert result["source_message_count"] == 2


def test_non_user_messages_are_never_used_as_caregiver_reports():
    result = summarize_repeated_caregiver_themes([
        message("m1", "s1", "I am exhausted.", "2026-12-01T09:00:00Z"),
        {
            "id": "m2",
            "session_id": "s2",
            "role": "assistant",
            "content": "You said you are exhausted.",
            "recorded_at": "2026-12-02T09:00:00Z",
        },
    ])

    assert result["themes"] == []
