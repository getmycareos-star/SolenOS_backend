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
    """A broad LCR scan must still retrieve older matching dialogue plus recent context."""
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
    conversation_requests = []

    def fake_build_lcr_context(db, person_id, **kwargs):
        lcr_request.update(kwargs)
        return {"sources": {}, "history_coverage": "empty"}

    def fake_conversation_context(db, **kwargs):
        conversation_requests.append(dict(kwargs))
        if kwargs.get("query") is None:
            return {
                "status": "available",
                "items": [{
                    "id": "recent-caregiver-message",
                    "role": "user",
                    "content": "A recent update unrelated to appetite.",
                    "recorded_at": "2026-12-17T10:00:00+00:00",
                    "information_status": "conversation_context_only",
                    "is_lcr_assertion": False,
                    "is_care_evidence": False,
                }],
                "candidate_count": 25,
                "candidate_scan_complete": False,
                "has_more": True,
                "limit": kwargs["limit"],
            }
        return {
            "status": "available",
            "items": [{
                "id": "older-appetite-message",
                "role": "user",
                "content": "We discussed her appetite after the clinic visit.",
                "recorded_at": "2026-11-20T10:00:00+00:00",
                "information_status": "conversation_context_only",
                "is_lcr_assertion": False,
                "is_care_evidence": False,
            }],
            "candidate_count": 3,
            "candidate_scan_complete": True,
            "has_more": True,
            "limit": kwargs["limit"],
        }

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
        include_recent_conversation_context=True,
    )

    assert lcr_request["query"] is None
    assert [request["query"] for request in conversation_requests] == [None, question]
    assert [request["limit"] for request in conversation_requests] == [24, 12]
    dialogue = result["sources"]["companion_conversation"]
    assert {item["id"] for item in dialogue["items"]} == {
        "recent-caregiver-message", "older-appetite-message",
    }
    assert {item["id"] for item in dialogue["caregiver_items"]} == {
        "recent-caregiver-message", "older-appetite-message",
    }
    assert dialogue["caregiver_returned_count"] == 2
    assert dialogue["caregiver_candidate_scan_complete"] is True
    assert dialogue["retrieval_strategy"] == "recent_plus_relevant_cross_session_dialogue"
    assert dialogue["candidate_scan_complete"] is True
    assert dialogue["has_more"] is True
    assert all(item["is_lcr_assertion"] is False for item in dialogue["items"])
    assert all(item["is_care_evidence"] is False for item in dialogue["items"])
    assert result["retrieval_contract"]["full_source_scan_requested"] is True

def test_zero_conversation_limit_disables_recent_and_relevant_dialogue_retrieval(monkeypatch):
    from app.services import unified_lcr_retrieval as retrieval

    class FakeQuery:
        def filter(self, *args, **kwargs):
            return self

        def first(self):
            return ("UTC", False)

    class FakeDB:
        def query(self, *args, **kwargs):
            return FakeQuery()

    calls = []

    def fake_build_lcr_context(db, person_id, **kwargs):
        return {"sources": {}, "history_coverage": "empty"}

    def fake_conversation_context(db, **kwargs):
        calls.append(dict(kwargs))
        return {
            "status": "not_requested",
            "items": [],
            "returned_count": 0,
            "has_more": False,
            "limit": 0,
        }

    monkeypatch.setattr(retrieval, "build_lcr_context", fake_build_lcr_context)
    monkeypatch.setattr(retrieval, "_conversation_context", fake_conversation_context)

    result = retrieval.build_unified_lcr_context(
        FakeDB(),
        "person-1",
        "caregiver-1",
        query=None,
        conversation_query="Mum has been sleeping more.",
        conversation_limit=0,
        include_recent_conversation_context=True,
    )

    assert len(calls) == 1
    assert calls[0]["limit"] == 0
    assert result["sources"]["companion_conversation"]["status"] == "not_requested"

