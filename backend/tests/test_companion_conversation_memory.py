"""Cross-session Companion memory retrieval and prompt-selection contracts."""
from types import SimpleNamespace
import json

from app.models.collaboration import ConversationMessage, ConversationSession
from app.services.conversation_dialogue_manager import load_latest_cross_session_active_topic

from app.api.collaboration import (
    _build_companion_conversation_context_line,
    _context_query_with_history,
    _companion_conversation_retrieval_query,
    _context_record_refs,
    _humanize_model_context_line,
)
from app.services.unified_lcr_retrieval import (
    _conversation_match_excerpt,
    _merge_recent_and_relevant_conversation_context,
)


def test_retrieval_query_uses_more_than_eight_prior_caregiver_messages():
    prior = [
        SimpleNamespace(role="user", content=f"Earlier caregiver topic {index}: sleep and appetite")
        for index in range(20, 0, -1)
    ]
    prior.insert(3, SimpleNamespace(role="assistant", content="ASSISTANT_ONLY_WORDING"))
    query = _context_query_with_history("What about that?", prior)

    assert "Earlier caregiver topic 20" in query
    assert "Earlier caregiver topic 9" in query
    assert "ASSISTANT_ONLY_WORDING" not in query
    assert query.count("Earlier caregiver topic") == 20


def test_companion_digest_includes_more_than_six_relevant_caregiver_messages():
    items = [
        {
            "id": f"caregiver-message-{index}",
            "role": "user",
            "content": f"Caregiver discussion {index}: appetite and sleep context.",
            "recorded_at": f"2026-12-{index:02d}T09:00:00+00:00",
            "retrieval_score": 100 - index if index < 4 else 1,
            "matched_query_terms": ["appetite"],
            "matched_expansion_terms": [],
            "retrieval_reasons": ["cross_session_lexical_match"],
        }
        for index in range(1, 13)
    ]

    line, included_count = _build_companion_conversation_context_line(items)

    assert line is not None
    assert included_count > 6
    rendered = _humanize_model_context_line(line)
    assert rendered.count("Caregiver discussion") == included_count
    assert "historical context only" in rendered
    assert "not current instructions" in rendered
    assert "not care evidence" in rendered
    assert _context_record_refs([line]) == []


def test_conversation_digest_preserves_query_match_inside_long_message():
    content = "Opening context that is not the requested topic. " * 12
    content += "The caregiver specifically said appetite has been lower after lunch. "
    content += "Closing context that should not replace the relevant excerpt."

    line, count = _build_companion_conversation_context_line([{
        "id": "long-message",
        "role": "user",
        "content": content,
        "recorded_at": "2026-12-18T10:00:00+00:00",
        "retrieval_score": 10,
        "matched_query_terms": ["appetite"],
        "matched_expansion_terms": [],
    }])

    assert count == 1
    rendered = _humanize_model_context_line(line)
    assert "appetite has been lower" in rendered
    assert rendered.startswith("Earlier caregiver dialogue")
    assert len(rendered) <= 2100


def test_longitudinal_prompt_renders_more_than_six_historical_caregiver_reports():
    evidence = [
        {
            "source_type": "events",
            "content": f"Caregiver historical report number {index}.",
            "event_day": f"2026-12-{index:02d}",
            "epistemic_status": "reported",
            "information_status": "caregiver_report",
            "reporter_attributed": True,
        }
        for index in range(1, 13)
    ]
    line = "Longitudinal care understanding: " + json.dumps({
        "source_type": "longitudinal_care_understanding",
        "record": {
            "retrieved_historical_evidence": evidence,
            "projection_status": "available",
            "current_message_is_lcr_evidence": False,
        },
    })

    rendered = _humanize_model_context_line(line)

    assert rendered.count("Caregiver historical report number") == 12
    assert "caregiver-attributed" in rendered
    assert "2026-12-12" in rendered

def test_relevant_cross_session_messages_are_ranked_before_recent_filler():
    relevant = [
        {
            "id": "old-high-relevance",
            "role": "user",
            "content": "Earlier appetite discussion",
            "recorded_at": "2026-01-01T09:00:00+00:00",
            "retrieval_score": 90,
        },
        {
            "id": "middle-relevance",
            "role": "user",
            "content": "Another appetite note",
            "recorded_at": "2026-05-01T09:00:00+00:00",
            "retrieval_score": 40,
        },
        {
            "id": "weak-relevance",
            "role": "user",
            "content": "Incidental appetite mention",
            "recorded_at": "2026-11-01T09:00:00+00:00",
            "retrieval_score": 1,
        },
    ]
    merged = _merge_recent_and_relevant_conversation_context(
        {"items": [], "caregiver_items": [], "has_more": False},
        {
            "items": relevant,
            "caregiver_items": relevant,
            "candidate_count": 3,
            "candidate_scan_complete": True,
            "caregiver_candidate_count": 3,
            "caregiver_candidate_scan_complete": True,
            "search_mode": "postgres_full_text",
        },
        limit=4,
    )

    selected = {item["id"] for item in merged["caregiver_items"]}
    assert "old-high-relevance" in selected
    assert "middle-relevance" in selected
    assert "weak-relevance" not in selected

def test_vague_follow_up_uses_prior_caregiver_topic_for_cross_session_search():
    query = _companion_conversation_retrieval_query(
        "The same problem is happening again.",
        "The same problem is happening again.\nEarlier caregiver question about appetite and lunch.",
    )

    assert query is not None
    assert "appetite" in query
    assert "lunch" in query


def test_vague_follow_up_without_prior_topic_keeps_unfiltered_retrieval():
    assert _companion_conversation_retrieval_query(
        "The same problem is happening again.",
        "The same problem is happening again.",
    ) is None

def test_long_message_retrieval_excerpt_keeps_a_match_beyond_the_initial_text_window():
    source = ("Opening unrelated conversation context. " * 120)
    source += "The caregiver said appetite has been lower after lunch."
    excerpt = _conversation_match_excerpt(source, ["appetite"], max_chars=480)

    assert "appetite has been lower" in excerpt
    assert excerpt.startswith("…")
    assert len(excerpt) <= 482


def test_prompt_digest_prefers_the_full_text_match_excerpt_over_truncated_message_prefix():
    line, count = _build_companion_conversation_context_line([{
        "id": "long-source",
        "role": "user",
        "content": "Opening unrelated prefix only.",
        "retrieval_excerpt": "…caregiver said appetite has been lower after lunch.",
        "recorded_at": "2026-12-18T10:00:00+00:00",
        "retrieval_score": 10,
        "matched_query_terms": ["appetite"],
        "matched_expansion_terms": [],
    }])

    assert count == 1
    assert "appetite has been lower" in _humanize_model_context_line(line)

def test_new_session_recovers_only_a_still_active_prior_session_topic():
    class FakeQuery:
        def __init__(self, rows):
            self.rows = rows

        def filter(self, *args, **kwargs):
            return self

        def order_by(self, *args, **kwargs):
            return self

        def limit(self, value):
            return self

        def all(self):
            return self.rows

        def first(self):
            return self.rows[0] if self.rows else None

    now = "2026-12-20T12:00:00+00:00"
    expired_session = SimpleNamespace(
        id="expired-session",
        dialogue_state_json=json.dumps({
            "schema_version": 2,
            "active_topic_message_id": "expired-topic",
            "active_topic_status": "active",
            "active_topic_started_at": "2026-10-01T09:00:00+00:00",
            "active_topic_last_seen_at": "2026-10-01T09:00:00+00:00",
        }),
    )
    valid_session = SimpleNamespace(
        id="valid-session",
        dialogue_state_json=json.dumps({
            "schema_version": 2,
            "active_topic_message_id": "prior-topic",
            "active_topic_status": "active",
            "active_topic_started_at": "2026-12-18T09:00:00+00:00",
            "active_topic_last_seen_at": "2026-12-19T09:00:00+00:00",
        }),
    )
    prior_message = SimpleNamespace(
        id="prior-topic",
        session_id="valid-session",
        role="user",
        content="Earlier caregiver topic about appetite and lunch.",
    )

    class FakeDB:
        def query(self, model):
            if model is ConversationSession:
                return FakeQuery([expired_session, valid_session])
            if model is ConversationMessage:
                return FakeQuery([prior_message])
            raise AssertionError(f"Unexpected model query: {model}")

    result = load_latest_cross_session_active_topic(
        FakeDB(),
        current_session_id="new-session",
        person_id="person-1",
        caregiver_id="caregiver-1",
        now=now,
    )

    assert result is not None
    assert result["message"].id == "prior-topic"
    assert result["source_session_id"] == "valid-session"
    assert result["information_status"] == "conversation_context_only"
    assert result["is_lcr_assertion"] is False
    assert result["is_care_evidence"] is False
