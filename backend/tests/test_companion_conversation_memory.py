"""Cross-session Companion memory retrieval and prompt-selection contracts."""
from types import SimpleNamespace
import json

from app.models.collaboration import ConversationMessage, ConversationSession
from app.services.conversation_dialogue_manager import (
    carry_forward_cross_session_topic,
    load_latest_cross_session_referential_topic,
)
from app.services.companion_phase4 import summarize_person_voice_expressions

from app.api.collaboration import (
    _build_companion_conversation_context_line,
    _context_query_with_history,
    _companion_conversation_retrieval_query,
    _prioritize_active_topic_query,
    _context_record_refs,
    _humanize_model_context_line,
    _fit_model_context_lines_across_sources,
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
    assert "care evidence" in rendered
    assert "Archive coverage is partial" not in rendered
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
    assert len(rendered) <= 2700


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

    result = load_latest_cross_session_referential_topic(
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

def test_person_voice_summary_keeps_more_than_six_distinct_recorded_expressions():
    records = [
        {
            "source_id": f"voice-source-{index}",
            "record": {"person_voice_expression": f"Recorded preference {index}"},
        }
        for index in range(1, 11)
    ]

    summary = summarize_person_voice_expressions(records)

    assert len(summary) == 1
    assert len(summary[0]["distinct_recorded_expressions"]) == 10
    assert summary[0]["distinct_expression_count"] == 10
    assert summary[0]["expressions_truncated"] is False
    assert len(summary[0]["source_ids"]) == 10


def test_person_voice_prompt_renders_more_than_six_attributed_records():
    records = [
        {
            "source_type": "person_voice_assertion",
            "source_id": f"voice-source-{index}",
            "person_voice_status": "recorded",
            "preference_currentness": "historical_currentness_not_established",
            "category": "daily_routine",
            "contributor_label": "Caregiver 1",
            "explicit_speaker_expression": f"I prefer tea in the morning {index}.",
            "occurred_at": f"2026-12-{index:02d}T09:00:00+00:00",
            "recorded_at": f"2026-12-{index:02d}T09:05:00+00:00",
        }
        for index in range(1, 11)
    ]
    line = "Person's Voice retrieval boundary: " + json.dumps({
        "source_type": "person_voice_context",
        "record": {
            "question_intent": "person_preferences",
            "status": "available",
            "records": records,
            "interpretation_limit": "Historical expressions do not establish current wishes.",
        },
    })

    rendered = _humanize_model_context_line(line)

    assert rendered.count("person's recorded words") == 10
    assert "historical currentness not established" in rendered
    assert "10 of 10" not in rendered

def test_new_session_can_recall_a_recently_resolved_topic_as_historical_context():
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

    prior_session = SimpleNamespace(
        id="resolved-session",
        dialogue_state_json=json.dumps({
            "schema_version": 2,
            "active_topic_message_id": "resolved-topic",
            "active_topic_status": "resolved",
            "active_topic_started_at": "2026-12-10T09:00:00+00:00",
            "active_topic_last_seen_at": "2026-12-12T09:00:00+00:00",
        }),
    )
    prior_message = SimpleNamespace(
        id="resolved-topic",
        session_id="resolved-session",
        role="user",
        content="Earlier caregiver discussion about repeated night waking.",
    )

    class FakeDB:
        def query(self, model):
            if model is ConversationSession:
                return FakeQuery([prior_session])
            if model is ConversationMessage:
                return FakeQuery([prior_message])
            raise AssertionError(f"Unexpected model query: {model}")

    result = load_latest_cross_session_referential_topic(
        FakeDB(),
        current_session_id="new-session",
        person_id="person-1",
        caregiver_id="caregiver-1",
        now="2026-12-20T12:00:00+00:00",
    )

    assert result is not None
    assert result["message"].id == "resolved-topic"
    assert result["topic_status"] == "resolved"
    assert result["is_care_evidence"] is False

def test_person_voice_context_precedes_optional_dialogue_when_prompt_budget_is_tight():
    voice_line = "Person's Voice retrieval: " + json.dumps({
        "source_type": "person_voice_context",
        "record": {
            "question_intent": "person_preferences",
            "status": "available",
            "records": [{
                "source_id": "voice-1",
                "category": "daily routine",
                "preference_currentness": "historical",
                "contributor_label": "Caregiver 1",
                "explicit_speaker_expression": "I prefer tea in the morning.",
                "occurred_at": "2026-12-18T09:00:00+00:00",
            }],
        },
    })
    dialogue_line = "Cross-session dialogue: " + json.dumps({
        "source_type": "companion_conversation",
        "record": {
            "messages": [{
                "id": "dialogue-1",
                "recorded_at": "2026-12-18T09:00:00+00:00",
                "prompt_excerpt": "Earlier discussion about the morning routine.",
            }],
        },
    })
    voice_length = len(_humanize_model_context_line(voice_line))
    dialogue_length = len(_humanize_model_context_line(dialogue_line))
    budget = max(voice_length, dialogue_length) + 1

    selected, _, _, _ = _fit_model_context_lines_across_sources(
        [dialogue_line, voice_line],
        budget,
    )

    assert voice_line in selected
    assert dialogue_line not in selected

def test_active_prior_session_topic_pointer_is_carried_into_new_session_state():
    current_state = {
        "schema_version": 2,
        "topic_history": [{"message_id": "older-topic", "status": "resolved"}],
    }
    prior_topic = {
        "message": SimpleNamespace(id="prior-active-topic"),
        "topic_status": "active",
        "state": {
            "active_topic_started_at": "2026-12-18T09:00:00+00:00",
            "active_topic_last_seen_at": "2026-12-19T09:00:00+00:00",
        },
    }

    state = carry_forward_cross_session_topic(current_state, prior_topic)

    assert state["active_topic_message_id"] == "prior-active-topic"
    assert state["active_topic_status"] == "active"
    assert state["active_topic_started_at"] == "2026-12-18T09:00:00+00:00"
    assert state["active_topic_last_seen_at"] == "2026-12-19T09:00:00+00:00"
    assert state["topic_history"] == current_state["topic_history"]


def test_resolved_prior_session_topic_is_not_reactivated_in_new_session():
    current_state = {"schema_version": 2}
    prior_topic = {
        "message": SimpleNamespace(id="prior-resolved-topic"),
        "topic_status": "resolved",
        "state": {"active_topic_last_seen_at": "2026-12-19T09:00:00+00:00"},
    }

    state = carry_forward_cross_session_topic(current_state, prior_topic)

    assert state.get("active_topic_message_id") is None
    assert state["active_topic_status"] == "none"

def test_companion_dialogue_digest_deduplicates_and_spreads_context_across_sessions():
    items = [
        {
            "id": f"session-a-{index}",
            "session_id": "session-a",
            "role": "user",
            "content": f"Distinct caregiver memory item {index} about appetite changes.",
            "recorded_at": f"2026-12-{index:02d}T09:00:00+00:00",
            "retrieval_score": 100 - index,
            "matched_query_terms": ["appetite"],
            "matched_expansion_terms": [],
        }
        for index in range(1, 7)
    ]
    items.extend([
        {
            "id": "session-b-1",
            "session_id": "session-b",
            "role": "user",
            "content": "A separate conversation about appetite and sleep.",
            "recorded_at": "2026-11-01T09:00:00+00:00",
            "retrieval_score": 80,
            "matched_query_terms": ["appetite"],
            "matched_expansion_terms": [],
        },
        {
            "id": "session-b-duplicate",
            "session_id": "session-b",
            "role": "user",
            "content": "  A separate conversation about appetite and sleep. ",
            "recorded_at": "2026-11-02T09:00:00+00:00",
            "retrieval_score": 79,
            "matched_query_terms": ["appetite"],
            "matched_expansion_terms": [],
        },
        {
            "id": "session-c-repeat",
            "session_id": "session-c",
            "role": "user",
            "content": "A separate conversation about appetite and sleep.",
            "recorded_at": "2026-10-01T09:00:00+00:00",
            "retrieval_score": 78,
            "matched_query_terms": ["appetite"],
            "matched_expansion_terms": [],
        },
    ])

    line, included_count = _build_companion_conversation_context_line(items)

    assert line is not None
    payload = json.loads(line[line.index("{"):])
    record = payload["record"]
    assert included_count == 8
    assert record["coverage"]["eligible_distinct_messages"] == 8
    assert record["coverage"]["duplicate_messages_skipped"] == 1
    assert record["coverage"]["distinct_sessions_selected"] == 3
    assert sum(item["session_id"] == "session-a" for item in record["messages"][:4]) <= 3
    assert all(item["is_lcr_assertion"] is False for item in record["messages"])
    assert all(item["is_care_evidence"] is False for item in record["messages"])

def test_emotional_continuity_uses_full_bounded_retrieval_not_only_prompt_selected_messages():
    items = [
        {
            "id": f"unrelated-{index}",
            "session_id": f"unrelated-session-{index}",
            "role": "user",
            "content": f"Unrelated caregiver question about transport option {index}.",
            "recorded_at": f"2026-12-{(index % 28) + 1:02d}T09:00:00+00:00",
            "retrieval_score": 100 - index,
            "matched_query_terms": ["transport"],
            "matched_expansion_terms": [],
        }
        for index in range(1, 29)
    ]
    items.extend([
        {
            "id": "low-ranked-capacity-1",
            "session_id": "capacity-session-1",
            "role": "user",
            "content": "I am exhausted and have no energy.",
            "recorded_at": "2026-11-01T09:00:00+00:00",
            "retrieval_score": 1,
            "matched_query_terms": [],
            "matched_expansion_terms": [],
        },
        {
            "id": "low-ranked-capacity-2",
            "session_id": "capacity-session-2",
            "role": "user",
            "content": "I am overwhelmed and cannot cope.",
            "recorded_at": "2026-11-10T09:00:00+00:00",
            "retrieval_score": 0,
            "matched_query_terms": [],
            "matched_expansion_terms": [],
        },
    ])

    line, selected_count = _build_companion_conversation_context_line(items)
    assert line is not None
    payload = json.loads(line[line.index("{"):])
    record = payload["record"]
    themes = record["repeated_explicit_themes"]

    assert selected_count == 24
    assert all(item["id"] not in {"low-ranked-capacity-1", "low-ranked-capacity-2"} for item in record["messages"])
    assert themes["themes"][0]["theme"] == "low_capacity"
    assert themes["themes"][0]["distinct_session_count"] == 2
    assert themes["retrieval_coverage"]["retrieved_caregiver_messages"] == 30
    assert themes["retrieval_coverage"]["archive_complete"] is None
    assert "not necessarily the complete conversation archive" in themes["retrieval_coverage"]["interpretation_limit"]


def test_retrieval_query_prioritizes_newest_prior_caregiver_topics():
    prior = [
        SimpleNamespace(role="user", content=f"Older topic {index}: sleep and appetite")
        for index in range(20, 0, -1)
    ]
    query = _context_query_with_history("What about that?", prior)
    lines = query.splitlines()

    assert lines[0] == "What about that?"
    assert lines[1].startswith("Older topic 20:")
    assert lines[-1].startswith("Older topic 1:")


def test_durable_active_topic_is_prioritized_before_recent_query_terms():
    query = _context_query_with_history(
        "What about that?",
        [
            SimpleNamespace(role="user", content="Newest unrelated note about transport"),
            SimpleNamespace(role="user", content="Another unrelated note about shopping"),
        ],
    )
    prioritized = _prioritize_active_topic_query(
        "What about that?",
        query,
        "The caregiver previously discussed repeated nighttime wandering and door safety.",
    )
    lines = prioritized.splitlines()

    assert lines[0] == "What about that?"
    assert lines[1].startswith("The caregiver previously discussed repeated nighttime wandering")
    assert "transport" in prioritized
    assert "shopping" in prioritized



def test_dialogue_digest_discloses_incomplete_archive_coverage():
    line, count = _build_companion_conversation_context_line(
        [{
            "id": "partial-archive-message",
            "session_id": "archive-session",
            "role": "user",
            "content": "The caregiver previously described repeated nighttime waking.",
            "recorded_at": "2026-12-01T09:00:00+00:00",
            "retrieval_score": 10,
            "matched_query_terms": ["nighttime", "waking"],
            "matched_expansion_terms": [],
        }],
        retrieval_metadata={
            "candidate_count": 110,
            "returned_count": 96,
            "candidate_scan_complete": True,
            "has_more": True,
            "caregiver_candidate_count": 110,
            "caregiver_returned_count": 96,
            "caregiver_has_more": True,
        },
    )

    assert count == 1
    payload = json.loads(line[line.index("{"):])
    assert payload["record"]["archive_coverage"]["has_more"] is True
    rendered = _humanize_model_context_line(line)
    assert "Archive coverage is partial" in rendered
    assert "Do not infer that an event or topic was absent" in rendered



def test_broad_dialogue_recall_spreads_unanchored_messages_across_time():
    items = [
        {
            "id": f"timeline-message-{index}",
            "session_id": f"timeline-session-{index // 5}",
            "role": "user",
            "content": f"Caregiver observation {index}.",
            "recorded_at": f"{2025 + index // 12}-{(index % 12) + 1:02d}-01T09:00:00+00:00",
            "retrieval_score": 0,
            "matched_query_terms": [],
            "matched_expansion_terms": [],
        }
        for index in range(24)
    ]

    line, count = _build_companion_conversation_context_line(items)
    payload = json.loads(line[line.index("{"):])
    record = payload["record"]

    assert count == 12
    assert record["coverage"]["selection_strategy"] == "temporal_spread"
    dates = [item["recorded_at"][:7] for item in record["messages"]]
    assert dates[0] == "2025-01"
    assert dates[-1] == "2026-12"
    assert len(set(dates)) == 12



def test_prompt_excerpt_truncation_is_disclosed_without_inventing_archive_status():
    line, count = _build_companion_conversation_context_line([
        {
            "id": f"budget-message-{index}",
            "session_id": f"budget-session-{index}",
            "role": "user",
            "content": f"Caregiver report {index}: " + ("A detailed historical observation. " * 12),
            "recorded_at": f"2026-12-{index + 1:02d}T09:00:00+00:00",
            "retrieval_score": 100 - index,
            "matched_query_terms": ["historical"],
            "matched_expansion_terms": [],
        }
        for index in range(20)
    ])

    assert count < 20
    rendered = _humanize_model_context_line(line)
    assert "Only selected caregiver-dialogue excerpts fit this response context" in rendered
    assert "Archive coverage is partial" not in rendered


def test_prompt_includes_repeated_explicit_caregiver_themes_with_historical_limits():
    items = [
        {
            "id": "capacity-message-1",
            "session_id": "capacity-session-1",
            "role": "user",
            "content": "I am exhausted from caring for Dad.",
            "recorded_at": "2026-12-01T09:00:00+00:00",
            "retrieval_score": 20,
            "matched_query_terms": ["exhausted"],
            "matched_expansion_terms": [],
        },
        {
            "id": "capacity-message-2",
            "session_id": "capacity-session-2",
            "role": "user",
            "content": "I am exhausted and have no energy.",
            "recorded_at": "2026-12-03T09:00:00+00:00",
            "retrieval_score": 10,
            "matched_query_terms": ["exhausted"],
            "matched_expansion_terms": [],
        },
    ]

    line, count = _build_companion_conversation_context_line(items)
    payload = json.loads(line[line.index("{"):])
    record = payload["record"]

    assert count == 2
    assert record["repeated_explicit_themes"]["status"] == "available"
    assert record["repeated_explicit_themes"]["themes"][0]["theme"] == "low_capacity"
    rendered = _humanize_model_context_line(line)
    assert "Repeated caregiver-stated themes across separate sessions" in rendered
    assert "not a current emotional assessment" in rendered
    assert "Do not infer the caregiver's current emotion or capacity" in rendered
    assert "let the current message and explicit caregiver preferences take precedence" in rendered
    assert "Repeated historical reports do not establish a continuous or current state." in rendered


def test_dialogue_digest_does_not_promote_negated_or_third_person_emotions():
    items = [
        {
            "id": "negated-1",
            "session_id": "negated-session-1",
            "role": "user",
            "content": "I am not overwhelmed anymore.",
            "recorded_at": "2026-12-01T09:00:00+00:00",
            "retrieval_score": 20,
        },
        {
            "id": "third-person-2",
            "session_id": "third-person-session-2",
            "role": "user",
            "content": "Dad is overwhelmed and exhausted.",
            "recorded_at": "2026-12-03T09:00:00+00:00",
            "retrieval_score": 10,
        },
    ]
    line, _ = _build_companion_conversation_context_line(items)
    payload = json.loads(line[line.index("{"):])
    assert payload["record"]["repeated_explicit_themes"]["themes"] == []


def test_dialogue_digest_does_not_treat_hypothetical_or_past_state_as_current():
    items = [
        {
            "id": "past-1",
            "session_id": "past-session-1",
            "role": "user",
            "content": "I used to feel lonely.",
            "recorded_at": "2026-12-01T09:00:00+00:00",
            "retrieval_score": 20,
        },
        {
            "id": "hypothetical-2",
            "session_id": "hypothetical-session-2",
            "role": "user",
            "content": "I might be overwhelmed if things get worse.",
            "recorded_at": "2026-12-03T09:00:00+00:00",
            "retrieval_score": 10,
        },
    ]
    line, _ = _build_companion_conversation_context_line(items)
    payload = json.loads(line[line.index("{"):])
    assert payload["record"]["repeated_explicit_themes"]["themes"] == []


def test_dialogue_digest_reports_historical_span_without_claiming_persistence():
    items = [
        {
            "id": "span-1",
            "session_id": "span-session-1",
            "role": "user",
            "content": "I am exhausted from caring for Dad.",
            "recorded_at": "2026-12-01T09:00:00+00:00",
            "retrieval_score": 20,
        },
        {
            "id": "span-2",
            "session_id": "span-session-2",
            "role": "user",
            "content": "I am exhausted again.",
            "recorded_at": "2026-12-11T09:00:00+00:00",
            "retrieval_score": 10,
        },
    ]
    line, _ = _build_companion_conversation_context_line(items)
    payload = json.loads(line[line.index("{"):])
    theme = payload["record"]["repeated_explicit_themes"]["themes"][0]
    assert theme["reported_span_days"] == 10
    rendered = _humanize_model_context_line(line)
    assert "does not establish a continuous or current state" in rendered
