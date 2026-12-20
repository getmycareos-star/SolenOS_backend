from __future__ import annotations

import pytest

from app.services.conversation_orchestrator import (
    classify_turn_intent,
    decide_dialogue,
    execute_conversation_turn,
)
from app.services.conversation_orchestrator import TurnIntent


def test_intent_classifier_prioritizes_explicit_corrections():
    result = classify_turn_intent("I need to correct what I said yesterday.")
    assert result.category == "correction"
    assert result.requires_review is True
    assert result.conversational_only is True


def test_intent_classifier_distinguishes_history_summary_and_observation():
    assert classify_turn_intent("What was recorded about the fall?").category == "historical_question"
    assert classify_turn_intent("Can you summarize the last month?").category == "summary_request"
    observation = classify_turn_intent("I noticed she was unsteady this morning.")
    assert observation.category == "observation"
    assert observation.requires_review is True


def test_ambiguous_text_is_not_forced_into_a_care_intent():
    result = classify_turn_intent("Okay, thanks.")
    assert result.category == "general"
    assert result.confidence == "low"


def test_dialogue_decision_never_authorizes_lcr_writes():
    for intent in (
        classify_turn_intent("I noticed she was more tired today."),
        classify_turn_intent("I need to correct yesterday's entry."),
        classify_turn_intent("What happened last week?"),
    ):
        decision = decide_dialogue(intent, evidence_count=0, retrieval_complete=False)
        assert decision.lcr_write_permitted is False


def test_active_retrieved_conflicts_drive_conflict_posture_without_treating_resolved_rows_as_open():
    from app.services.conversation_orchestrator import has_active_retrieved_conflict

    assert has_active_retrieved_conflict({
        "sources": {
            "contradictions": {
                "status": "available",
                "items": [{"resolution_status": "unresolved"}],
            }
        }
    }) is True
    # A partial resolution remains active even when legacy data omitted the
    # explicit remainder; missing detail is not evidence of full resolution.
    assert has_active_retrieved_conflict({
        "sources": {
            "contradictions": {
                "status": "available",
                "items": [{"resolution_status": "partially_resolved"}],
            }
        }
    }) is True
    assert has_active_retrieved_conflict({
        "sources": {
            "contradictions": {
                "status": "available",
                "items": [{"resolution_status": "resolved"}],
            }
        }
    }) is False
    assert has_active_retrieved_conflict({
        "sources": {
            "contradictions": {
                "status": "unsearchable",
                "items": [{"resolution_status": "unresolved"}],
            }
        }
    }) is False


def test_dialogue_decision_prioritizes_saved_question_and_conflict():
    intent = TurnIntent("general", "low", "no_specific_signal")
    saved = decide_dialogue(
        intent, evidence_count=1, retrieval_complete=True, required_question_pending=True
    )
    assert saved.action == "ask_saved_question"
    conflict = decide_dialogue(
        intent, evidence_count=2, retrieval_complete=True, has_conflicts=True
    )
    assert conflict.action == "explain_conflict"
    assert conflict.preserve_uncertainty is True


def test_dialogue_decision_does_not_turn_missing_history_into_negative_finding():
    intent = classify_turn_intent("What happened last Tuesday?")
    decision = decide_dialogue(intent, evidence_count=0, retrieval_complete=True)
    assert decision.action == "state_not_found"
    assert decision.preserve_uncertainty is True


def test_orchestrator_normalizes_provider_result(monkeypatch):
    from app.services import conversation_orchestrator as orchestrator
    from app.services.conversation_provider import ModelResponse

    observed = {}

    class FakeProvider:
        provider_id = "test-provider"
        solenos_policy_handling = "orchestrator"
        capabilities = orchestrator.get_conversation_provider().capabilities

        def complete(self, request):
            observed["request"] = request
            return ModelResponse(
                content="  A grounded answer.  ",
                provider="test-provider",
                model="test-model",
                usage={"input_tokens": 10, "output_tokens": 5},
                finish_reason="stop",
            )

    monkeypatch.setattr(orchestrator, "get_conversation_provider", lambda: FakeProvider())
    result = execute_conversation_turn(
        messages=[{"role": "user", "content": "Question"}],
        audit_context={"person_id": "person-1"},
        options={"temperature": 0.1},
    )
    assert result.content == "A grounded answer."
    assert result.provider == "test-provider"
    assert result.usage == {"input_tokens": 10, "output_tokens": 5}
    assert observed["request"].audit_context == {"person_id": "person-1"}
    system_prompt = observed["request"].messages[0]["content"]
    assert "SOLENOS OPERATING CONTRACT VERSION" in system_prompt
    assert "Identity constitution:" in system_prompt
    assert "INFORMATION STEWARDSHIP" in system_prompt


def test_dialogue_state_persists_message_pointer_not_message_text():
    from app.services.conversation_orchestrator import (
        advance_dialogue_state,
        load_dialogue_state,
    )

    intent = classify_turn_intent("What happened after the appointment?")
    decision = decide_dialogue(intent, evidence_count=0, retrieval_complete=True)
    state = advance_dialogue_state(
        None,
        intent=intent,
        decision=decision,
        user_message_id="message-123",
        timestamp="2026-12-16T08:00:00+00:00",
    )
    assert state["active_topic_message_id"] == "message-123"
    assert state["last_turn"]["user_message_id"] == "message-123"
    assert "What happened" not in str(state)
    assert state["last_turn"]["lcr_write_permitted"] is False
    assert load_dialogue_state(__import__("json").dumps(state)) == state


def test_follow_up_retains_previous_active_topic_pointer():
    from app.services.conversation_orchestrator import advance_dialogue_state

    previous = {
        "schema_version": 1,
        "active_topic_message_id": "older-topic",
        "last_turn": {"user_message_id": "older-topic"},
    }
    intent = classify_turn_intent("And what about that?")
    state = advance_dialogue_state(
        previous,
        intent=intent,
        decision=decide_dialogue(intent, evidence_count=0, retrieval_complete=False),
        user_message_id="follow-up-message",
        timestamp="2026-12-16T08:01:00+00:00",
    )
    assert state["active_topic_message_id"] == "older-topic"
    assert state["last_turn"]["user_message_id"] == "follow-up-message"


def test_courtesy_turn_does_not_replace_active_topic():
    from app.services.conversation_orchestrator import advance_dialogue_state

    previous = {
        "schema_version": 1,
        "active_topic_message_id": "care-topic",
        "last_turn": {"user_message_id": "care-topic"},
    }
    intent = classify_turn_intent("Thanks.")
    state = advance_dialogue_state(
        previous,
        intent=intent,
        decision=decide_dialogue(intent, evidence_count=0, retrieval_complete=True),
        user_message_id="thanks-message",
        timestamp="2026-12-16T08:02:00+00:00",
        track_topic=False,
    )
    assert state["active_topic_message_id"] == "care-topic"


def test_incomplete_history_retrieval_never_produces_not_found_decision():
    intent = classify_turn_intent("What happened last Tuesday?")
    decision = decide_dialogue(intent, evidence_count=0, retrieval_complete=False)
    assert decision.action == "qualified_answer"
    assert decision.preserve_uncertainty is True


def test_hosted_provider_receives_solenos_workflow_specialist_instructions(monkeypatch):
    from app.services import conversation_orchestrator as orchestrator
    from app.services.conversation_provider import ModelResponse

    captured = {}

    class FakeOpenAIProvider:
        provider_id = "openai"
        solenos_policy_handling = "orchestrator"
        capabilities = orchestrator.get_conversation_provider().capabilities

        def complete(self, request):
            captured["messages"] = request.messages
            return ModelResponse(
                content="SolenOS response",
                provider="openai",
                model="test-model",
            )

    monkeypatch.setattr(orchestrator, "get_conversation_provider", lambda: FakeOpenAIProvider())
    result = execute_conversation_turn(
        messages=[
            {"role": "system", "content": "SOLENOS_WORKFLOW_ID: companion\nAnswer the caregiver."},
            {"role": "user", "content": "What is recorded?"},
        ]
    )
    assert result.provider == "openai"
    system_prompt = captured["messages"][0]["content"]
    assert "SOLENOS OPERATING CONTRACT VERSION" in system_prompt
    assert "ACTIVE SOLENOS SPECIALIST RESPONSIBILITIES" in system_prompt
    assert "SPECIALIST: LCR RETRIEVAL AND CONTEXT INTELLIGENCE" in system_prompt
    assert "SPECIALIST: CAREGIVER COMPANION" in system_prompt
    assert "HOW SOLENOS SPEAKS" in system_prompt
    assert "Never say LCR or Living Care Record to caregivers" in system_prompt


def test_dialogue_state_preserves_open_question_pointers_until_backend_confirms_resolution():
    from app.services.conversation_orchestrator import advance_dialogue_state, load_dialogue_state

    intent = classify_turn_intent("What happened last Tuesday?")
    decision = decide_dialogue(intent, evidence_count=0, retrieval_complete=True)
    first = advance_dialogue_state(
        None,
        intent=intent,
        decision=decision,
        user_message_id="message-a",
        timestamp="2026-12-16T09:00:00+00:00",
        pending_question_ids=["open-question-1"],
    )
    assert load_dialogue_state(__import__("json").dumps(first))["pending_question_ids"] == ["open-question-1"]

    unavailable = advance_dialogue_state(
        first,
        intent=intent,
        decision=decision,
        user_message_id="message-b",
        timestamp="2026-12-16T09:01:00+00:00",
        pending_question_ids=None,
    )
    assert unavailable["pending_question_ids"] == ["open-question-1"]

    confirmed_empty = advance_dialogue_state(
        unavailable,
        intent=intent,
        decision=decision,
        user_message_id="message-c",
        timestamp="2026-12-16T09:02:00+00:00",
        pending_question_ids=[],
    )
    assert confirmed_empty["pending_question_ids"] == []


def test_retrieval_completeness_requires_complete_canonical_receipt_and_no_truncation():
    from app.services.conversation_orchestrator import retrieval_is_complete

    complete = {
        "retrieval_completeness": "complete_for_retrieval_scope",
        "context_truncated": False,
        "missing_required_sources": [],
        "failed_sources": [],
        "more_available_sources": [],
        "selection_truncated_sources": [],
    }
    assert retrieval_is_complete(complete) is True
    for key, value in (
        ("context_truncated", True),
        ("missing_required_sources", ["appointments"]),
        ("failed_sources", ["documents"]),
        ("more_available_sources", ["care_events"]),
        ("selection_truncated_sources", ["evidence"]),
        ("retrieval_completeness", "partial_or_unknown"),
    ):
        candidate = {**complete, key: value}
        assert retrieval_is_complete(candidate) is False
    assert retrieval_is_complete(None) is False
    assert retrieval_is_complete(None, bypass=True) is True


def test_intent_classifier_distinguishes_uncertain_reports_from_caregiver_preferences():
    uncertain = classify_turn_intent("I am not sure whether she took breakfast.")
    assert uncertain.category == "uncertain_report"
    assert uncertain.requires_review is True
    caregiver_preference = classify_turn_intent("I prefer to receive updates in the evening.")
    assert caregiver_preference.category == "caregiver_preference"
    assert caregiver_preference.requires_review is False
    decision = decide_dialogue(caregiver_preference, evidence_count=0, retrieval_complete=False)
    assert decision.action == "conversational_acknowledgement"
    assert decision.lcr_write_permitted is False



def test_explicit_topic_switch_supersedes_previous_topic_and_closes_pending_question():
    from app.services.conversation_orchestrator import advance_dialogue_state

    state = {
        "schema_version": 2,
        "active_topic_message_id": "topic-old",
        "active_topic_status": "active",
        "pending_clarification": {
            "message_id": "assistant-question",
            "topic_message_id": "topic-old",
            "asked_at": "2026-12-16T09:00:00Z",
            "status": "awaiting_response",
        },
    }
    intent = classify_turn_intent("I have a different question about the appointment.")
    assert intent.category == "topic_switch"
    next_state = advance_dialogue_state(
        state,
        intent=intent,
        decision=decide_dialogue(intent, evidence_count=0, retrieval_complete=False),
        user_message_id="topic-new",
        timestamp="2026-12-16T10:00:00Z",
    )
    assert next_state["active_topic_message_id"] == "topic-new"
    assert next_state["active_topic_status"] == "active"
    assert next_state["topic_history"][-1]["message_id"] == "topic-old"
    assert next_state["topic_history"][-1]["status"] == "superseded"
    assert next_state["pending_clarification"]["status"] == "superseded"


def test_clarification_pointer_is_persisted_and_marked_after_user_responds():
    from app.services.conversation_orchestrator import advance_dialogue_state, load_dialogue_state

    intent = classify_turn_intent("What happened after the appointment?")
    first = advance_dialogue_state(
        None,
        intent=intent,
        decision=decide_dialogue(intent, evidence_count=0, retrieval_complete=True),
        user_message_id="user-1",
        timestamp="2026-12-16T09:00:00Z",
        assistant_message_id="assistant-1",
        assistant_asked_clarification=True,
    )
    persisted = load_dialogue_state(__import__("json").dumps(first))
    assert persisted["pending_clarification"] == {
        "message_id": "assistant-1",
        "topic_message_id": "user-1",
        "asked_at": "2026-12-16T09:00:00Z",
        "status": "awaiting_response",
    }

    follow_up = classify_turn_intent("It was the appointment on Monday.")
    second = advance_dialogue_state(
        persisted,
        intent=follow_up,
        decision=decide_dialogue(follow_up, evidence_count=0, retrieval_complete=False),
        user_message_id="user-2",
        timestamp="2026-12-16T09:05:00Z",
        assistant_message_id="assistant-2",
        assistant_asked_clarification=False,
    )
    assert second["active_topic_message_id"] == "user-1"
    assert second["pending_clarification"]["status"] == "response_received"


def test_explicit_topic_resolution_closes_active_topic_without_lcr_write():
    from app.services.conversation_orchestrator import advance_dialogue_state

    intent = classify_turn_intent("That answers my question; we can close this.")
    assert intent.category == "topic_resolution"
    state = advance_dialogue_state(
        {"schema_version": 2, "active_topic_message_id": "topic-1", "active_topic_status": "active"},
        intent=intent,
        decision=decide_dialogue(intent, evidence_count=0, retrieval_complete=True),
        user_message_id="resolution-message",
        timestamp="2026-12-16T11:00:00Z",
    )
    assert state["active_topic_message_id"] == "topic-1"
    assert state["active_topic_status"] == "resolved"
    assert state["topic_history"][-1]["status"] == "resolved"
    assert state["last_turn"]["lcr_write_permitted"] is False


def test_explicit_topic_closure_takes_priority_over_saved_question_queue():
    intent = classify_turn_intent("That answers my question; we can close this.")
    decision = decide_dialogue(
        intent, evidence_count=0, retrieval_complete=False, required_question_pending=True
    )
    assert decision.action == "acknowledge_topic_closure"
    assert decision.ask_saved_question is False
    assert decision.lcr_write_permitted is False


def test_orchestrator_rejects_provider_identity_mismatch(monkeypatch):
    from app.services import conversation_orchestrator as orchestrator
    from app.services.conversation_provider import ModelResponse
    import pytest
    from fastapi import HTTPException

    class MismatchedProvider:
        provider_id = "openai"
        solenos_policy_handling = "orchestrator"
        capabilities = orchestrator.get_conversation_provider().capabilities

        def complete(self, request):
            return ModelResponse(
                content="A response",
                provider="anthropic",
                model="claude-model",
            )

    monkeypatch.setattr(orchestrator, "get_conversation_provider", lambda: MismatchedProvider())
    with pytest.raises(HTTPException) as error:
        execute_conversation_turn(messages=[{"role": "user", "content": "Question"}])
    assert error.value.status_code == 502
    assert error.value.detail["code"] == "conversation_invalid_provider_envelope"



def test_follow_up_after_closed_topic_starts_a_new_topic():
    from app.services.conversation_dialogue_manager import advance_dialogue_state

    prior = {
        "schema_version": 2,
        "active_topic_message_id": "closed-topic",
        "active_topic_status": "resolved",
        "active_topic_started_at": "2026-12-16T09:00:00Z",
    }
    intent = classify_turn_intent("And what about the next appointment?")
    assert intent.category == "follow_up"
    state = advance_dialogue_state(
        prior,
        intent=intent,
        decision=decide_dialogue(intent, evidence_count=0, retrieval_complete=False),
        user_message_id="new-topic",
        timestamp="2026-12-17T09:00:00Z",
    )
    assert state["active_topic_message_id"] == "new-topic"
    assert state["active_topic_status"] == "active"
    assert state["active_topic_started_at"] == "2026-12-17T09:00:00Z"


def test_repeating_topic_closure_does_not_duplicate_resolved_history():
    from app.services.conversation_dialogue_manager import advance_dialogue_state

    prior = {
        "schema_version": 2,
        "active_topic_message_id": "closed-topic",
        "active_topic_status": "resolved",
        "topic_history": [{
            "message_id": "closed-topic",
            "status": "resolved",
            "started_at": "2026-12-16T09:00:00Z",
            "ended_at": "2026-12-16T09:10:00Z",
        }],
    }
    intent = classify_turn_intent("That answers my question.")
    state = advance_dialogue_state(
        prior,
        intent=intent,
        decision=decide_dialogue(intent, evidence_count=0, retrieval_complete=True),
        user_message_id="closure-again",
        timestamp="2026-12-17T09:00:00Z",
    )
    assert len([item for item in state["topic_history"] if item["message_id"] == "closed-topic"]) == 1



def test_anthropic_and_openai_receive_the_same_solenos_owned_system_contract(monkeypatch):
    from app.services import conversation_orchestrator as orchestrator
    from app.services.conversation_provider import ModelResponse, ProviderCapabilities

    for provider_id in ("openai", "anthropic"):
        observed = {}

        class HostedProvider:
            solenos_policy_handling = "orchestrator"
            capabilities = ProviderCapabilities()

            def __init__(self, selected_provider_id):
                self.provider_id = selected_provider_id

            def complete(self, request):
                observed["system"] = next(
                    message["content"] for message in request.messages if message["role"] == "system"
                )
                return ModelResponse(
                    content="I can help with that.",
                    provider=provider_id,
                    model=f"{provider_id}-test-model",
                )

        monkeypatch.setattr(orchestrator, "get_conversation_provider", lambda: HostedProvider(provider_id))
        result = execute_conversation_turn(messages=[{"role": "user", "content": "What do we know?"}])
        assert result.provider == provider_id
        assert "HOW SOLENOS SPEAKS" in observed["system"]
        assert "Never say LCR or Living Care Record to caregivers" in observed["system"]
        assert "NON-OVERRIDABLE SHARED EVIDENCE" in observed["system"]



def test_selected_model_is_carried_into_provider_request(monkeypatch):
    from app.services import conversation_orchestrator as orchestrator
    from app.services.conversation_provider import ModelResponse, ProviderCapabilities

    observed = {}

    class ModelAwareProvider:
        provider_id = "openai"
        solenos_policy_handling = "orchestrator"
        capabilities = ProviderCapabilities()

        def complete(self, request):
            observed["requested_model"] = request.requested_model
            return ModelResponse(
                content="I can help.",
                provider="openai",
                model="gpt-configured",
            )

    monkeypatch.setattr(orchestrator, "get_conversation_provider", lambda: ModelAwareProvider())
    result = execute_conversation_turn(
        messages=[{"role": "user", "content": "Can you help?"}],
        requested_model="gpt-requested",
    )
    assert observed["requested_model"] == "gpt-requested"
    assert result.model == "gpt-configured"



def test_answered_clarification_is_cleared_after_assistant_handles_the_answer():
    from types import SimpleNamespace
    from app.services.conversation_dialogue_manager import advance_dialogue_state

    prior = {
        "schema_version": 2,
        "active_topic_message_id": "topic-1",
        "active_topic_status": "active",
        "pending_clarification": {
            "message_id": "assistant-question",
            "topic_message_id": "topic-1",
            "asked_at": "2026-12-17T08:00:00Z",
            "status": "awaiting_response",
        },
    }
    answer_intent = classify_turn_intent("The Monday appointment.")
    answer_state = advance_dialogue_state(
        prior,
        intent=answer_intent,
        decision=decide_dialogue(answer_intent, evidence_count=0, retrieval_complete=False),
        user_message_id="caregiver-answer",
        assistant_message_id="assistant-answer",
        timestamp="2026-12-17T08:01:00Z",
        assistant_asked_clarification=False,
    )
    assert answer_state["pending_clarification"] is None

    replacement_state = advance_dialogue_state(
        prior,
        intent=answer_intent,
        decision=decide_dialogue(answer_intent, evidence_count=0, retrieval_complete=False),
        user_message_id="caregiver-answer-2",
        assistant_message_id="assistant-follow-up-question",
        timestamp="2026-12-17T08:02:00Z",
        assistant_asked_clarification=True,
    )
    assert replacement_state["pending_clarification"]["message_id"] == "assistant-follow-up-question"
    assert replacement_state["pending_clarification"]["status"] == "awaiting_response"


def test_only_essential_information_questions_become_pending_clarifications():
    from app.services.conversation_dialogue_manager import is_essential_clarification_question

    assert is_essential_clarification_question(
        "Which appointment do you mean—the one on Monday or Wednesday?"
    )
    assert is_essential_clarification_question(
        "Could you tell me when she last had that appointment?"
    )
    assert not is_essential_clarification_question(
        "Would you like me to explain anything else?"
    )
    assert not is_essential_clarification_question(
        "That sounds difficult. Does that help?"
    )
    assert not is_essential_clarification_question(
        "I can help with that."
    )


def test_standalone_courtesy_does_not_consume_pending_clarification_or_replace_topic():
    from app.services.conversation_dialogue_manager import advance_dialogue_state

    prior = {
        "schema_version": 2,
        "active_topic_message_id": "topic-1",
        "active_topic_status": "active",
        "active_topic_started_at": "2026-12-17T08:00:00Z",
        "pending_clarification": {
            "message_id": "assistant-question",
            "topic_message_id": "topic-1",
            "asked_at": "2026-12-17T08:01:00Z",
            "status": "awaiting_response",
        },
    }
    intent = classify_turn_intent("Thanks.")
    assert intent.category == "courtesy"
    decision = decide_dialogue(intent, evidence_count=0, retrieval_complete=False)
    assert decision.action == "conversational_acknowledgement"
    state = advance_dialogue_state(
        prior,
        intent=intent,
        decision=decision,
        user_message_id="thanks-message",
        assistant_message_id="assistant-thanks",
        timestamp="2026-12-17T08:02:00Z",
    )
    assert state["active_topic_message_id"] == "topic-1"
    assert state["active_topic_status"] == "active"
    assert state["pending_clarification"]["message_id"] == "assistant-question"
    assert state["pending_clarification"]["status"] == "awaiting_response"


def test_courtesy_prefix_does_not_hide_a_real_topic_switch():
    result = classify_turn_intent("Thanks, I have a different question about the appointment.")
    assert result.category == "topic_switch"



def test_stale_pending_clarification_expires_without_erasing_the_conversation():
    from app.services.conversation_dialogue_manager import expire_stale_dialogue_state

    state = expire_stale_dialogue_state(
        {
            "schema_version": 2,
            "active_topic_message_id": "topic-1",
            "active_topic_status": "active",
            "active_topic_started_at": "2026-11-01T09:00:00+00:00",
            "active_topic_last_seen_at": "2026-12-10T09:00:00+00:00",
            "pending_clarification": {
                "message_id": "assistant-question-1",
                "topic_message_id": "topic-1",
                "asked_at": "2026-11-01T09:00:00+00:00",
                "status": "awaiting_response",
            },
        },
        now="2026-12-17T09:00:00+00:00",
    )
    assert state["active_topic_message_id"] == "topic-1"
    assert state["active_topic_status"] == "active"
    assert state["pending_clarification"]["status"] == "expired"
    assert state["pending_clarification"]["message_id"] == "assistant-question-1"


def test_long_idle_topic_expires_and_a_later_follow_up_starts_fresh():
    from app.services.conversation_dialogue_manager import advance_dialogue_state

    previous = {
        "schema_version": 2,
        "active_topic_message_id": "old-topic",
        "active_topic_status": "active",
        "active_topic_started_at": "2026-10-01T09:00:00+00:00",
        "active_topic_last_seen_at": "2026-10-01T09:00:00+00:00",
        "pending_clarification": {
            "message_id": "old-question",
            "topic_message_id": "old-topic",
            "asked_at": "2026-10-01T09:00:00+00:00",
            "status": "awaiting_response",
        },
    }
    intent = classify_turn_intent("And what about that?")
    state = advance_dialogue_state(
        previous,
        intent=intent,
        decision=decide_dialogue(intent, evidence_count=0, retrieval_complete=False),
        user_message_id="new-follow-up",
        timestamp="2026-12-17T09:00:00+00:00",
    )
    assert state["active_topic_message_id"] == "new-follow-up"
    assert state["active_topic_status"] == "active"
    assert state["topic_history"][-1]["message_id"] == "old-topic"
    assert state["topic_history"][-1]["status"] == "expired"
    assert state["pending_clarification"]["status"] == "expired"


def test_recent_dialogue_is_not_expired_by_the_idle_policy():
    from app.services.conversation_dialogue_manager import expire_stale_dialogue_state

    state = expire_stale_dialogue_state(
        {
            "schema_version": 2,
            "active_topic_message_id": "recent-topic",
            "active_topic_status": "active",
            "active_topic_started_at": "2026-12-16T09:00:00+00:00",
            "active_topic_last_seen_at": "2026-12-16T09:00:00+00:00",
            "pending_clarification": {
                "message_id": "recent-question",
                "topic_message_id": "recent-topic",
                "asked_at": "2026-12-16T09:00:00+00:00",
                "status": "awaiting_response",
            },
        },
        now="2026-12-17T09:00:00+00:00",
    )
    assert state["active_topic_message_id"] == "recent-topic"
    assert state["pending_clarification"]["status"] == "awaiting_response"



def test_essential_clarification_detection_handles_a_short_preamble():
    from app.services.conversation_dialogue_manager import is_essential_clarification_question

    assert is_essential_clarification_question(
        "I can help with that. Which day did you mean?"
    )
    assert not is_essential_clarification_question(
        "I can help with that. How can I help?"
    )
    assert not is_essential_clarification_question(
        "I can help with that. Would you like me to explain?"
    )


def test_dialogue_state_persists_only_the_explicitly_selected_clarification():
    from app.services.conversation_dialogue_manager import advance_dialogue_state

    intent = classify_turn_intent("What happened yesterday?")
    decision = decide_dialogue(intent, evidence_count=0, retrieval_complete=False)
    state = advance_dialogue_state(
        {},
        intent=intent,
        decision=decision,
        user_message_id="user-1",
        assistant_message_id="assistant-1",
        timestamp="2026-12-17T09:00:00+00:00",
        assistant_asked_clarification=True,
    )
    assert state["pending_clarification"]["message_id"] == "assistant-1"
    assert state["pending_clarification"]["status"] == "awaiting_response"

    no_question_state = advance_dialogue_state(
        {},
        intent=intent,
        decision=decision,
        user_message_id="user-2",
        assistant_message_id="assistant-2",
        timestamp="2026-12-17T09:01:00+00:00",
        assistant_asked_clarification=False,
    )
    assert no_question_state["pending_clarification"] is None



def test_answering_a_pending_clarification_refreshes_the_active_topic_timestamp():
    from app.services.conversation_dialogue_manager import advance_dialogue_state

    intent = classify_turn_intent("Tuesday")
    decision = decide_dialogue(intent, evidence_count=0, retrieval_complete=False)
    state = advance_dialogue_state(
        {
            "schema_version": 2,
            "active_topic_message_id": "topic-1",
            "active_topic_status": "active",
            "active_topic_started_at": "2026-12-01T09:00:00+00:00",
            "active_topic_last_seen_at": "2026-12-01T09:00:00+00:00",
            "pending_clarification": {
                "message_id": "assistant-question-1",
                "topic_message_id": "topic-1",
                "asked_at": "2026-12-01T09:00:00+00:00",
                "status": "awaiting_response",
            },
        },
        intent=intent,
        decision=decision,
        user_message_id="user-answer-1",
        timestamp="2026-12-17T09:00:00+00:00",
    )
    assert state["pending_clarification"]["status"] == "response_received"
    assert state["active_topic_last_seen_at"] == "2026-12-17T09:00:00+00:00"


def test_pending_clarification_with_missing_timestamp_expires_safely():
    from app.services.conversation_dialogue_manager import expire_stale_dialogue_state

    state = expire_stale_dialogue_state(
        {
            "schema_version": 2,
            "active_topic_message_id": "topic-1",
            "active_topic_status": "active",
            "active_topic_started_at": "2026-12-16T09:00:00+00:00",
            "active_topic_last_seen_at": "2026-12-16T09:00:00+00:00",
            "pending_clarification": {
                "message_id": "assistant-question-1",
                "topic_message_id": "topic-1",
                "asked_at": "not-a-timestamp",
                "status": "awaiting_response",
            },
        },
        now="2026-12-17T09:00:00+00:00",
    )
    assert state["pending_clarification"]["status"] == "expired"
    assert state["active_topic_message_id"] == "topic-1"



@pytest.mark.parametrize(
    "message",
    [
        "By the way, can you help me with Dad's appointment?",
        "On a separate note, I have a question about respite care.",
        "Let's move on to the transport arrangements.",
        "Let's switch topics and talk about the home assessment.",
    ],
)
def test_natural_topic_switch_phrases_close_the_previous_topic(message):
    assert classify_turn_intent(message).category == "topic_switch"



def test_session_dialogue_loader_persists_expiry_before_returning_pending_question():
    import json
    from types import SimpleNamespace

    from app.services.conversation_dialogue_manager import load_session_dialogue_state

    session = SimpleNamespace(
        id="session-1",
        dialogue_state_json=json.dumps({
            "schema_version": 2,
            "active_topic_message_id": "topic-1",
            "active_topic_status": "active",
            "active_topic_started_at": "2026-10-01T09:00:00+00:00",
            "active_topic_last_seen_at": "2026-10-01T09:00:00+00:00",
            "pending_clarification": {
                "message_id": "assistant-question-1",
                "topic_message_id": "topic-1",
                "asked_at": "2026-10-01T09:00:00+00:00",
                "status": "awaiting_response",
            },
        }),
    )
    state, pending_text = load_session_dialogue_state(
        object(),
        session,
        person_id="person-1",
        caregiver_id="caregiver-1",
    )
    assert pending_text is None
    assert state["active_topic_status"] == "expired"
    assert state["pending_clarification"]["status"] == "expired"
    assert json.loads(session.dialogue_state_json)["pending_clarification"]["status"] == "expired"


def test_mixed_caregiver_signals_resolve_to_a_bounded_provider_neutral_interaction_policy():
    from app.services.conversation_dialogue_manager import build_dialogue_policy_envelope
    from app.services.companion_phase4 import (
        is_vague_longitudinal_recall_request,
        phase4_intent_requires_historical_scan,
    )

    cases = [
        (
            "I'm exhausted. You keep asking me to repeat myself. Please stop for now.",
            "pause", {"pause", "low_capacity", "continuity_repair"}, 0, 2, False, True,
            "respect_pause",
        ),
        (
            "Mum is not breathing. Please stop asking questions.",
            "emergency", {"critical_safety", "pause"}, 0, None, False, False,
            "prioritize_immediate_safety",
        ),
        (
            "I'm exhausted and grieving the person Dad used to be.",
            "listen", {"low_capacity", "grief"}, 1, 2, False, True, None,
        ),
        (
            "You forgot what I told you. I meant Wednesday, not Tuesday.",
            "continuity_repair", {"continuity_repair", "correction"}, 1, None, True, False, None,
        ),
        (
            "Something feels different.",
            "clarify", {"vague_concern"}, 1, None, True, False, None,
        ),
        (
            "Mum had a good day and I'm relieved.",
            "acknowledge_positive", {"positive_moment"}, 1, None, False, True, None,
        ),
        (
            "What does the saved record say about her last appointment?",
            "answer", set(), 1, None, False, False, "ask_saved_question",
        ),
    ]

    for message, mode, expected_signals, question_budget, sentence_limit, retrieve, no_workflow, expected_action in cases:
        intent = classify_turn_intent(message)
        assert intent.interaction_mode == mode, message
        assert expected_signals.issubset(set(intent.interaction_signals)), message
        assert intent.interaction_question_budget == question_budget, message
        assert intent.interaction_sentence_limit == sentence_limit, message
        assert intent.interaction_history_retrieval_required is retrieve, message
        assert intent.interaction_do_not_force_workflow is no_workflow, message
        assert intent.interaction_critical_safety is (mode == "emergency"), message
        if retrieve:
            assert is_vague_longitudinal_recall_request(message), message
            assert phase4_intent_requires_historical_scan(message), message

        decision = decide_dialogue(
            intent, evidence_count=0, retrieval_complete=False,
            required_question_pending=True,
        )
        if expected_action is not None:
            assert decision.action == expected_action, message
        elif no_workflow or retrieve:
            assert decision.action != "ask_saved_question", message

        envelope = build_dialogue_policy_envelope(intent, decision, {}, None)
        policy = envelope["interaction_policy"]
        assert policy["mode"] == mode
        assert set(policy["signals"]) == set(intent.interaction_signals)
        assert policy["turn_local"] is True
        assert policy["diagnostic"] is False
        assert envelope["lcr_write_permitted"] is False
        assert message not in str(envelope)


def test_dialogue_envelope_carries_response_strategy_without_serializing_length_policy():
    import json
    from app.services.conversation_dialogue_manager import build_dialogue_policy_envelope

    intent = classify_turn_intent("I'm exhausted and overwhelmed.")
    decision = decide_dialogue(
        intent, evidence_count=0, retrieval_complete=True,
        required_question_pending=False,
    )
    envelope = build_dialogue_policy_envelope(
        intent,
        decision,
        {},
        None,
        response_strategy={
            "mode": "low_demand_support",
            "max_questions": 1,
            "max_sentences": 2,
            "max_list_items": 2,
            "lcr_write_permitted": False,
            "length_policy": object(),
        },
    )
    assert envelope["response_strategy"] == {
        "mode": "low_demand_support",
        "max_questions": 1,
        "max_sentences": 2,
        "max_list_items": 2,
        "lcr_write_permitted": False,
    }
    json.dumps(envelope)
