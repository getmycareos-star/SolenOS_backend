from __future__ import annotations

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

    def complete(request):
        observed["request"] = request
        return ModelResponse(
            content="  A grounded answer.  ",
            provider="test-provider",
            model="test-model",
            usage={"input_tokens": 10, "output_tokens": 5},
            finish_reason="stop",
        )

    monkeypatch.setattr(orchestrator, "complete_conversation_request", complete)
    result = execute_conversation_turn(
        messages=[{"role": "user", "content": "Question"}],
        audit_context={"person_id": "person-1"},
        options={"temperature": 0.1},
    )
    assert result.content == "A grounded answer."
    assert result.provider == "test-provider"
    assert result.usage == {"input_tokens": 10, "output_tokens": 5}
    assert observed["request"].audit_context == {"person_id": "person-1"}
