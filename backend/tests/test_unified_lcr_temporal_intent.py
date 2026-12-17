"""Temporal intent tests: date-bearing care reports must not be treated as lookups."""

from app.services.unified_lcr_retrieval import _is_temporal_lookup_request


def test_relative_dates_in_caregiver_statements_do_not_require_timezone():
    assert not _is_temporal_lookup_request("She did not finish lunch yesterday.")
    assert not _is_temporal_lookup_request("Her sleep has been worse since last Friday.")
    assert not _is_temporal_lookup_request("Last Friday she refused lunch.")
    assert not _is_temporal_lookup_request("Mum fell yesterday.")
    assert _is_temporal_lookup_request("sleep yesterday")


def test_relative_dates_in_history_questions_and_requests_are_lookups():
    assert _is_temporal_lookup_request("What happened yesterday?")
    assert _is_temporal_lookup_request("Show me changes since last Friday.")
    assert _is_temporal_lookup_request("I want to know what changed last week.")
    assert _is_temporal_lookup_request("Can you compare her sleep this month?")


def test_relative_date_resolution_uses_injected_reference_time_and_timezone():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from app.services.unified_lcr_retrieval import _temporal_window

    reference = datetime(2026, 11, 26, 1, 30, tzinfo=ZoneInfo("UTC"))
    window = _temporal_window(
        "What happened yesterday?",
        now=reference,
        timezone_name="America/Los_Angeles",
    )

    assert window is not None
    assert window["timezone"] == "America/Los_Angeles"
    # At 01:30 UTC it is still November 25 in Los Angeles.
    assert window["basis"] == "explicit_user_temporal_expression"
    assert window["start"].startswith("2026-11-24T08:00:00")
    assert window["end"].startswith("2026-11-25T07:59:59")


def test_relative_date_resolution_does_not_depend_on_wall_clock_when_injected():
    from datetime import datetime, timezone

    from app.services.unified_lcr_retrieval import _temporal_window

    reference = datetime(2024, 3, 1, 12, 0, tzinfo=timezone.utc)
    window = _temporal_window(
        "Show me the last week",
        now=reference,
        timezone_name="UTC",
    )

    assert window is not None
    assert window["start"].startswith("2024-02-19T00:00:00")
    assert window["end"].startswith("2024-02-25T23:59:59")


def test_prior_companion_date_phrase_does_not_become_current_calendar_filter(monkeypatch):
    """Relevance may include prior turns; only the current question sets a date window."""
    from app.services import unified_lcr_retrieval as retrieval

    class FakeQuery:
        def filter(self, *args, **kwargs):
            return self

        def first(self):
            return ("UTC", False)

    class FakeDB:
        def query(self, *args, **kwargs):
            return FakeQuery()

    captured = {}

    def fake_build_lcr_context(db, person_id, **kwargs):
        captured.update(kwargs)
        return {"sources": {}, "history_coverage": "empty"}

    monkeypatch.setattr(retrieval, "build_lcr_context", fake_build_lcr_context)
    monkeypatch.setattr(
        retrieval,
        "_conversation_context",
        lambda *args, **kwargs: {"status": "empty", "items": []},
    )

    current_question = "What have I told you about her sleep?"
    relevance_query = current_question + " Her sleep has been worse since last Friday."
    result = retrieval.build_unified_lcr_context(
        FakeDB(),
        "person-1",
        "caregiver-1",
        query=relevance_query,
        temporal_query=current_question,
    )

    assert result["retrieval_contract"]["caregiver_timezone_status"] == "not_configured"
    assert captured["temporal_window"] is None
    assert captured["query"] == relevance_query


def test_care_update_retrieves_recent_cross_session_dialogue_without_lexical_filter(monkeypatch):
    from app.services import unified_lcr_retrieval as retrieval

    class FakeQuery:
        def filter(self, *args, **kwargs):
            return self

        def first(self):
            return ("UTC", False)

    class FakeDB:
        def query(self, *args, **kwargs):
            return FakeQuery()

    lcr_request = {}
    conversation_request = {}

    def fake_build_lcr_context(db, person_id, **kwargs):
        lcr_request.update(kwargs)
        return {"sources": {}, "history_coverage": "empty"}

    def fake_conversation_context(db, **kwargs):
        conversation_request.update(kwargs)
        return {
            "status": "available",
            "items": [{
                "id": "older-topic-message",
                "role": "user",
                "content": "Mum has been sleeping much more than usual.",
                "information_status": "conversation_context_only",
                "is_care_evidence": False,
                "is_lcr_assertion": False,
            }],
        }

    monkeypatch.setattr(retrieval, "build_lcr_context", fake_build_lcr_context)
    monkeypatch.setattr(retrieval, "_conversation_context", fake_conversation_context)

    result = retrieval.build_unified_lcr_context(
        FakeDB(),
        "person-1",
        "caregiver-1",
        query="Mum is not well today.",
        include_all_history=True,
        include_recent_conversation_context=True,
    )

    assert lcr_request["query"] == "Mum is not well today."
    assert conversation_request["query"] is None
    assert conversation_request["temporal_window"] is None
    assert result["retrieval_contract"]["recent_conversation_context_requested"] is True
    prior = result["sources"]["companion_conversation"]["items"][0]
    assert prior["information_status"] == "conversation_context_only"
    assert prior["is_care_evidence"] is False
    assert prior["is_lcr_assertion"] is False


def test_generic_recording_verbs_do_not_broaden_topic_retrieval():
    from app.services.lcr_context import _query_search_terms

    terms = _query_search_terms("What was recorded about waking overnight?")
    assert terms == ["waking", "overnight"]

def test_broad_lcr_history_scan_keeps_question_for_cross_session_dialogue_search(monkeypatch):
    """Disabling LCR lexical filters must not disable historical dialogue search."""
    from app.services import unified_lcr_retrieval as retrieval

    class FakeQuery:
        def filter(self, *args, **kwargs):
            return self

        def first(self):
            return ("UTC", False)

    class FakeDB:
        def query(self, *args, **kwargs):
            return FakeQuery()

    lcr_request = {}
    conversation_request = {}

    def fake_build_lcr_context(db, person_id, **kwargs):
        lcr_request.update(kwargs)
        return {"sources": {}, "history_coverage": "empty"}

    def fake_conversation_context(db, **kwargs):
        conversation_request.update(kwargs)
        return {"status": "empty", "items": []}

    monkeypatch.setattr(retrieval, "build_lcr_context", fake_build_lcr_context)
    monkeypatch.setattr(retrieval, "_conversation_context", fake_conversation_context)

    question = "What have we discussed about her appetite and sleep?"
    result = retrieval.build_unified_lcr_context(
        FakeDB(),
        "person-1",
        "caregiver-1",
        query=None,
        conversation_query=question,
        temporal_query=question,
        include_all_history=True,
    )

    assert lcr_request["query"] is None
    assert conversation_request["query"] == question
    assert conversation_request["temporal_window"] is None
    assert result["retrieval_contract"]["full_source_scan_requested"] is True
