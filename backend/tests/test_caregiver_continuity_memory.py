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


def test_negated_self_report_is_not_counted_as_current_theme():
    result = summarize_repeated_caregiver_themes([
        message("m1", "s1", "I am not overwhelmed anymore.", "2026-12-01T09:00:00Z"),
        message("m2", "s2", "I don't feel overwhelmed now.", "2026-12-03T09:00:00Z"),
    ])
    assert result["themes"] == []


def test_negated_or_past_first_mention_does_not_hide_later_current_self_report():
    messages = [
        {
            "id": "mixed-1",
            "session_id": "mixed-session-1",
            "role": "user",
            "content": "I don't think I'm exhausted, but I am overwhelmed.",
            "recorded_at": "2026-12-01T09:00:00+00:00",
        },
        {
            "id": "mixed-2",
            "session_id": "mixed-session-2",
            "role": "user",
            "content": "I used to feel overwhelmed, but I am exhausted now.",
            "recorded_at": "2026-12-03T09:00:00+00:00",
        },
    ]

    result = summarize_repeated_caregiver_themes(messages)
    themes = {item["theme"]: item for item in result["themes"]}

    assert themes["low_capacity"]["report_count"] == 2
    assert themes["low_capacity"]["distinct_session_count"] == 2


def test_third_person_care_recipient_state_is_not_caregiver_state():
    result = summarize_repeated_caregiver_themes([
        message("m1", "s1", "Dad is exhausted and overwhelmed.", "2026-12-01T09:00:00Z"),
        message("m2", "s2", "Mum feels lonely and scared.", "2026-12-03T09:00:00Z"),
    ])
    assert result["themes"] == []


def test_past_tense_and_hypothetical_language_do_not_establish_current_theme():
    result = summarize_repeated_caregiver_themes([
        message("m1", "s1", "I was exhausted last year.", "2026-12-01T09:00:00Z"),
        message("m2", "s2", "I used to feel lonely.", "2026-12-03T09:00:00Z"),
        message("m3", "s3", "I might be overwhelmed if things get worse.", "2026-12-04T09:00:00Z"),
    ])
    assert result["themes"] == []


def test_repeated_explicit_reports_include_time_span_without_claiming_continuity():
    result = summarize_repeated_caregiver_themes([
        message("m1", "s1", "I'm exhausted from caring for Mum.", "2026-12-01T09:00:00Z"),
        message("m2", "s2", "I am exhausted again.", "2026-12-11T09:00:00Z"),
    ])
    theme = result["themes"][0]
    assert theme["reported_span_days"] == 10
    assert theme["first_reported_at"] == "2026-12-01T09:00:00Z"
    assert theme["latest_reported_at"] == "2026-12-11T09:00:00Z"
    assert "does not establish a continuous or current state" in theme["interpretation_limit"]


def test_unparseable_or_timezone_naive_dates_do_not_create_fake_span():
    result = summarize_repeated_caregiver_themes([
        message("m1", "s1", "I'm exhausted.", "2026-12-01T09:00:00"),
        message("m2", "s2", "I'm exhausted again.", "date unknown"),
    ])
    assert result["themes"][0]["reported_span_days"] is None


def test_qualified_self_doubt_is_not_misread_as_a_positive_emotional_assertion():
    result = summarize_repeated_caregiver_themes([
        message("m1", "s1", "I don't think I'm exhausted.", "2026-12-01T09:00:00Z"),
        message("m2", "s2", "I am not sure I am overwhelmed.", "2026-12-03T09:00:00Z"),
    ])
    assert result["themes"] == []


def test_explicit_sleep_disruption_variants_are_recognized():
    result = summarize_repeated_caregiver_themes([
        message("m1", "s1", "I haven't been sleeping properly.", "2026-12-01T09:00:00Z"),
        message("m2", "s2", "I have not slept properly for days.", "2026-12-03T09:00:00Z"),
    ])
    assert result["themes"][0]["theme"] == "low_capacity"
