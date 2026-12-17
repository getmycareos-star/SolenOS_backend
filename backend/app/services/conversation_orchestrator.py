"""SolenOS-owned conversation turn policy and orchestration.

This module owns deterministic intent classification and the model-call lifecycle.
It never treats chat text as LCR evidence and never performs care-record writes.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from fastapi import HTTPException

from .conversation_provider import (
    ModelRequest,
    ModelResponse,
    get_conversation_provider,
    validate_provider_capabilities,
)
from app.services.solenos_communication_contract import (
    SOLENOS_OPERATING_CONTRACT_VERSION,
    apply_solenos_system_contract,
)
from app.services.solenos_workflow_instructions import apply_specialized_intelligence
from app.services.conversation_response_validator import validate_provider_output

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TurnIntent:
    category: str
    confidence: str
    matched_rule: str
    requires_review: bool = False
    historical_retrieval: bool = False
    conversational_only: bool = True


@dataclass(frozen=True)
class DialogueDecision:
    action: str
    rationale: str
    ask_saved_question: bool
    preserve_uncertainty: bool
    lcr_write_permitted: bool = False


@dataclass(frozen=True)
class ConversationTurnResult:
    content: str
    provider: str
    model: str
    usage: Mapping[str, int]
    finish_reason: str | None
    duration_ms: int


def classify_turn_intent(text: str) -> TurnIntent:
    """Classify explicit linguistic signals; ambiguous messages remain unknown."""
    value = (text or "").strip().casefold()
    if not value:
        return TurnIntent("unknown", "none", "empty_message")
    rules: tuple[tuple[str, str, str, bool, bool], ...] = (
        ("topic_switch", r"\b(?:new topic|different question|separate question|unrelated question|on another topic|switching topics|changing the subject|something else)\b", "explicit_topic_switch", False, False),
        ("topic_resolution", r"\b(?:that answers my question|that's resolved|that is resolved|we've settled that|no need to discuss this further|let's leave that|we can close this)\b", "explicit_topic_resolution", False, False),
        ("correction", r"\b(?:i need to correct|correction:|that's not right|that is not right|that\s+is\s+wrong|i meant|i said .* not|please change what i said|you got that wrong)\b", "explicit_correction", True, True),
        ("uncertain_report", r"\b(?:i'm not sure whether|i am not sure whether|i don't know if|i do not know if|might have|may have|possibly|perhaps|can't remember exactly|cannot remember exactly|not certain whether)\b", "uncertainty_language", True, False),
        ("historical_question", r"\b(?:what happened|what did (?:we|i|the caregiver|you) (?:say|record|note|save)|when did|who reported|what was recorded|remind me|do you remember|what do we know about|was there (?:a|any))\b", "historical_recall", False, True),
        ("summary_request", r"\b(?:summari[sz]e|give me (?:a )?summary|overview of|catch me up|where do things stand|what have we learned)\b", "summary_request", False, True),
        ("coordination_request", r"\b(?:who is (?:going to|supposed to)|who can (?:take|handle)|coordinate|arrange|schedule|handoff|handover|follow up with|remind .* to)\b", "coordination_language", False, True),
        ("preference", r"\b(?:the person prefers?|she prefers?|he prefers?|they prefer|mum prefers?|mom prefers?|dad prefers?|her preference|his preference)\b", "preference_language", True, False),
        ("caregiver_preference", r"\b(?:i prefer|i'd rather|i would rather|i feel more comfortable with|i find it easier when)\b", "caregiver_preference_language", False, False),
        ("concern", r"\b(?:i'm worried|i am worried|concerned about|i'm concerned|i am concerned|this worries me|i'm afraid|i am afraid|not sure what to do)\b", "concern_language", False, True),
        ("clarification", r"\b(?:what do you mean|can you clarify|i don't understand|i do not understand|which one|are you asking me|why are you asking)\b", "clarification_language", False, True),
        ("observation", r"\b(?:i noticed|i observed|today she|today he|this morning she|this morning he|last night she|last night he|she was|he was|they were|had a fall|nearly fell|almost fell|was wandering|seemed more)\b", "observation_language", True, False),
        ("follow_up", r"\b(?:also|and what about|what about|going back to|on that point|as i mentioned|as we discussed|following up|to continue|i already told you|i have already told you|i said this already|why do i have to repeat|you keep asking)\b", "continuation_language", False, True),
    )
    for category, pattern, rule, requires_review, historical in rules:
        if re.search(pattern, value, re.IGNORECASE):
            return TurnIntent(category, "rule_based", rule, requires_review, historical)
    return TurnIntent("general", "low", "no_specific_signal")


def has_active_retrieved_conflict(context: Mapping[str, Any] | None) -> bool:
    """Detect only retrieved contradictions that still have unresolved scope."""
    if not isinstance(context, Mapping):
        return False
    sources = context.get("sources")
    if not isinstance(sources, Mapping):
        return False
    source = sources.get("contradictions")
    if not isinstance(source, Mapping) or source.get("status") not in {"available", "partial", "empty"}:
        return False
    items = source.get("items")
    if not isinstance(items, list):
        return False
    active_states = {
        "unresolved", "open", "reopened", "qualified",
        "partially_resolved", "contested", "pending", "in_review",
    }
    for item in items:
        if not isinstance(item, Mapping):
            continue
        status = str(item.get("resolution_status") or "").strip().casefold()
        if status not in active_states:
            continue
        return True
    return False


def retrieval_is_complete(
    coverage: Mapping[str, Any] | None,
    *,
    bypass: bool = False,
) -> bool:
    """Trust only the canonical retrieval receipt's complete-for-scope status."""
    if bypass:
        return True
    if not isinstance(coverage, Mapping):
        return False
    return bool(
        coverage.get("retrieval_completeness") == "complete_for_retrieval_scope"
        and not coverage.get("context_truncated")
        and not coverage.get("missing_required_sources")
        and not coverage.get("failed_sources")
        and not coverage.get("more_available_sources")
        and not coverage.get("selection_truncated_sources")
    )


def decide_dialogue(
    intent: TurnIntent,
    *,
    evidence_count: int,
    retrieval_complete: bool,
    has_conflicts: bool = False,
    required_question_pending: bool = False,
) -> DialogueDecision:
    """Choose a bounded dialogue posture from backend-observed evidence state."""
    if required_question_pending:
        return DialogueDecision(
            "ask_saved_question",
            "A backend-approved question is pending for this caregiver.",
            ask_saved_question=True,
            preserve_uncertainty=True,
        )
    if has_conflicts:
        return DialogueDecision(
            "explain_conflict",
            "Relevant sources disagree; do not reconcile them without reviewed evidence.",
            ask_saved_question=False,
            preserve_uncertainty=True,
        )
    if intent.category == "correction":
        return DialogueDecision(
            "acknowledge_correction_for_review",
            "A correction is conversational input and requires the governed review path before changing care information.",
            ask_saved_question=False,
            preserve_uncertainty=True,
        )
    if intent.category in {"observation", "preference", "uncertain_report", "caregiver_preference"}:
        return DialogueDecision(
            "conversational_acknowledgement",
            "New observations, preferences, and uncertain reports remain conversational unless separately submitted through the governed care-record workflow.",
            ask_saved_question=False,
            preserve_uncertainty=True,
        )
    if not retrieval_complete:
        return DialogueDecision(
            "qualified_answer",
            "Retrieval is incomplete; absence of retrieved evidence is not evidence of absence.",
            ask_saved_question=False,
            preserve_uncertainty=True,
        )
    if intent.category == "historical_question" and evidence_count == 0:
        return DialogueDecision(
            "state_not_found",
            "No relevant authorized evidence was supplied to this turn.",
            ask_saved_question=False,
            preserve_uncertainty=True,
        )
    return DialogueDecision(
        "answer_or_clarify",
        "Answer from available authorized evidence; ask only if one essential detail is missing.",
        ask_saved_question=False,
        preserve_uncertainty=True,
    )


def load_dialogue_state(raw: str | None) -> dict[str, Any]:
    """Load and normalize durable dialogue state, including legacy v1 sessions."""
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        value = {}
    if not isinstance(value, dict) or value.get("schema_version") not in {1, 2}:
        value = {}
    active_id = value.get("active_topic_message_id")
    if not isinstance(active_id, str) or not 0 < len(active_id) <= 64:
        active_id = None
    active_status = value.get("active_topic_status")
    if active_status not in {"active", "resolved"}:
        active_status = "active" if active_id else "none"
    pending_ids = value.get("pending_question_ids")
    if not isinstance(pending_ids, list):
        pending_ids = []
    pending_ids = [item for item in pending_ids if isinstance(item, str) and 0 < len(item) <= 64][:10]
    pending = value.get("pending_clarification")
    if not isinstance(pending, dict):
        pending = None
    if pending is not None:
        message_id, topic_id, status = pending.get("message_id"), pending.get("topic_message_id"), pending.get("status")
        if (not isinstance(message_id, str) or not 0 < len(message_id) <= 64
            or not isinstance(topic_id, str) or not 0 < len(topic_id) <= 64
            or status not in {"awaiting_response", "response_received", "superseded", "resolved"}):
            pending = None
        else:
            pending = {"message_id": message_id, "topic_message_id": topic_id,
                       "asked_at": str(pending.get("asked_at") or "")[:64], "status": status}
    history = value.get("topic_history")
    if not isinstance(history, list):
        history = []
    normalized_history = []
    for item in history[-12:]:
        if isinstance(item, dict) and isinstance(item.get("message_id"), str) and item.get("status") in {"active", "resolved", "superseded"}:
            normalized_history.append({
                "message_id": item["message_id"][:64], "status": item["status"],
                "started_at": str(item.get("started_at") or "")[:64],
                "ended_at": str(item.get("ended_at") or "")[:64] or None,
            })
    last_turn = value.get("last_turn")
    if not isinstance(last_turn, dict):
        last_turn = None
    return {"schema_version": 2, "active_topic_message_id": active_id,
            "active_topic_status": active_status, "topic_history": normalized_history,
            "pending_clarification": pending, "pending_question_ids": pending_ids,
            "last_turn": last_turn}


def advance_dialogue_state(
    current: Mapping[str, Any] | None, *, intent: TurnIntent, decision: DialogueDecision,
    user_message_id: str, timestamp: str, track_topic: bool = True,
    pending_question_ids: Sequence[str] | None = None, assistant_message_id: str | None = None,
    assistant_asked_clarification: bool = False,
) -> dict[str, Any]:
    """Advance topic and clarification pointers without copying care facts."""
    prior = load_dialogue_state(json.dumps(dict(current or {})))
    active_topic_id = prior.get("active_topic_message_id")
    active_topic_status = prior.get("active_topic_status", "none")
    topic_history = list(prior.get("topic_history", []))
    pending = prior.get("pending_clarification")
    if pending and pending.get("status") == "awaiting_response":
        if intent.category == "topic_switch":
            pending = {**pending, "status": "superseded"}
        elif intent.category == "topic_resolution":
            pending = {**pending, "status": "resolved"}
        elif intent.category not in {"general"}:
            pending = {**pending, "status": "response_received"}
    if intent.category == "topic_resolution":
        if active_topic_id:
            topic_history.append({"message_id": active_topic_id, "status": "resolved", "started_at": "", "ended_at": timestamp})
        active_topic_status = "resolved"
        pending = {**pending, "status": "resolved"} if pending else None
    elif track_topic and intent.category not in {"follow_up", "general"}:
        if active_topic_id and active_topic_id != user_message_id:
            topic_history.append({"message_id": active_topic_id, "status": "superseded", "started_at": "", "ended_at": timestamp})
        active_topic_id = user_message_id
        active_topic_status = "active"
    if assistant_asked_clarification and assistant_message_id and active_topic_id:
        pending = {"message_id": assistant_message_id, "topic_message_id": active_topic_id,
                   "asked_at": timestamp, "status": "awaiting_response"}
    next_pending_ids = prior.get("pending_question_ids", [])
    if pending_question_ids is not None:
        next_pending_ids = list(dict.fromkeys(item for item in pending_question_ids if isinstance(item, str) and 0 < len(item) <= 64))[:10]
    return {
        "schema_version": 2, "active_topic_message_id": active_topic_id,
        "active_topic_status": active_topic_status, "topic_history": topic_history[-12:],
        "pending_clarification": pending, "pending_question_ids": next_pending_ids,
        "last_turn": {"user_message_id": user_message_id, "assistant_message_id": assistant_message_id,
                      "intent": intent.category, "intent_confidence": intent.confidence,
                      "decision": decision.action, "occurred_at": timestamp,
                      "conversation_text_is_lcr_evidence": False, "lcr_write_permitted": False},
    }

def execute_conversation_turn(
    *,
    messages: Sequence[Mapping[str, Any]],
    options: Mapping[str, Any] | None = None,
    audit_context: Mapping[str, Any] | None = None,
    timeout_seconds: float | None = None,
    queue_timeout_seconds: float | None = None,
    response_format: dict | str | None = None,
    required_capabilities: frozenset[str] = frozenset(),
) -> ConversationTurnResult:
    """Run one provider call under SolenOS control and normalize its result."""
    started = time.perf_counter()
    request = ModelRequest(
        messages=tuple(messages),
        timeout_seconds=timeout_seconds,
        queue_timeout_seconds=queue_timeout_seconds,
        response_format=response_format,
        options=options or {},
        audit_context=audit_context or {},
        required_capabilities=required_capabilities,
    )
    provider = get_conversation_provider()
    try:
        if provider.solenos_policy_handling == "orchestrator":
            # Qwen's legacy gateway applies these exact SolenOS-owned contracts
            # internally. Hosted adapters receive the same contracts here.
            try:
                prepared_messages = apply_solenos_system_contract(
                    apply_specialized_intelligence(
                        [dict(message) for message in request.messages]
                    )
                )
            except (ValueError, RuntimeError) as exc:
                raise HTTPException(
                    status_code=503,
                    detail={
                        "code": "conversation_policy_routing_unavailable",
                        "message": "SolenOS could not safely select the instructions for this conversation. No model inference was run.",
                    },
                ) from exc
            request = ModelRequest(
                messages=prepared_messages,
                requested_model=request.requested_model,
                timeout_seconds=request.timeout_seconds,
                queue_timeout_seconds=request.queue_timeout_seconds,
                response_format=request.response_format,
                options=request.options,
                audit_context=request.audit_context,
                required_capabilities=request.required_capabilities,
            )
        validate_provider_capabilities(provider, request.required_capabilities)
        response: ModelResponse = provider.complete(request)
        if not isinstance(response, ModelResponse):
            raise ValueError("Provider returned an invalid response envelope")
        if response.provider != provider.provider_id:
            raise ValueError("Provider response identity does not match the selected provider")
        if not isinstance(response.model, str) or not response.model.strip():
            raise ValueError("Provider response omitted its model identity")
        validated_content = validate_provider_output(
            response.content,
            response_format=request.response_format,
        )
        response = ModelResponse(
            content=validated_content,
            provider=response.provider,
            model=response.model.strip(),
            usage=response.usage,
            finish_reason=response.finish_reason,
        )
    except Exception as exc:
        logger.warning(
            "solenos_conversation_inference %s",
            json.dumps({
                "event": "provider_turn_complete",
                "request_id": (audit_context or {}).get("request_id"),
                "outcome": "error",
                "provider": provider.provider_id,
                "operating_contract_version": SOLENOS_OPERATING_CONTRACT_VERSION,
                "error_type": type(exc).__name__,
                "duration_ms": max(0, round((time.perf_counter() - started) * 1000)),
            }, separators=(",", ":"), sort_keys=True),
        )
        raise
    duration_ms = max(0, round((time.perf_counter() - started) * 1000))
    logger.info(
        "solenos_conversation_inference %s",
        json.dumps({
            "event": "provider_turn_complete",
            "request_id": (audit_context or {}).get("request_id"),
            "outcome": "success",
            "provider": response.provider,
            "model": response.model,
            "operating_contract_version": SOLENOS_OPERATING_CONTRACT_VERSION,
            "system_prompt_sha256": hashlib.sha256(
                "\\n".join(
                    str(message.get("content") or "")
                    for message in request.messages
                    if message.get("role") == "system"
                ).encode("utf-8")
            ).hexdigest(),
            "usage": dict(response.usage),
            "finish_reason": response.finish_reason,
            "required_capabilities": sorted(request.required_capabilities),
            "duration_ms": duration_ms,
        }, separators=(",", ":"), sort_keys=True),
    )
    return ConversationTurnResult(
        content=response.content.strip(),
        provider=response.provider,
        model=response.model,
        usage=response.usage,
        finish_reason=response.finish_reason,
        duration_ms=duration_ms,
    )
