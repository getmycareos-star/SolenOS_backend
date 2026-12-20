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
from app.services.conversation_response_validator import validate_provider_response_envelope
from app.services.response_length_policy import is_critical_safety_message, is_low_capacity_caregiver_message
from app.services.conversation_dialogue_manager import load_dialogue_state, advance_dialogue_state

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TurnIntent:
    category: str
    confidence: str
    matched_rule: str
    requires_review: bool = False
    historical_retrieval: bool = False
    conversational_only: bool = True
    interaction_mode: str = "answer"
    interaction_signals: tuple[str, ...] = ()
    interaction_critical_safety: bool = False
    interaction_question_budget: int = 1
    interaction_sentence_limit: int | None = None
    interaction_history_retrieval_required: bool = False
    interaction_do_not_force_workflow: bool = False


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


_INTERACTION_SIGNAL_PATTERNS = (
    ("pause", r"\b(?:please stop|stop for now|enough for now|i need to stop|i want to stop|i need a pause|i want a pause|i need to pause|i want to pause|let's pause|not now|i don't want to talk(?: about this)?|i do not want to talk(?: about this)?|leave it for now|that's enough)\b"),
    ("continuity_repair", r"\b(?:you keep asking|i already told you|i've already told you|i have already told you|stop asking|why do i have to repeat|why are you asking me that again|i said this already|you forgot|please use (?:the information|what) i already (?:gave you|told you)|you are not listening|you keep getting [^,.!?]{1,50} wrong|this keeps failing)\b"),
    ("grief", r"\b(?:i miss (?:her|him|them)|i(?:'m| am) grieving|i feel like i(?:'m| am) losing (?:her|him|them)|since (?:she|he|they) died|after (?:she|he|they) died|(?:she|he|they) passed away|i can't believe (?:she|he|they) (?:are|is) gone)\b"),
    ("self_blame", r"\b(?:i feel like i(?:'m| am) failing|i should be doing more|i lost my temper|i don't think i(?:'m| am) a good caregiver|it's my fault|it is my fault|i let (?:her|him|them) down|i feel (?:so |really |very )?guilty|i blame myself|i failed (?:her|him|them))\b"),
    ("loneliness", r"\b(?:i feel (?:so |very |really |completely )?(?:alone|lonely|isolated)|i have nobody to talk to|there is nobody i can talk to|no one understands what this is like|i have no one helping me)\b"),
    ("anger", r"\b(?:i(?:'m| am) (?:angry|furious|fed up) (?:with|at)|i hate how (?:the doctor|the hospital|the care team|solenos) handled this|this makes me furious)\b"),
    ("distress", r"\b(?:i(?:'m| am) (?:really |very |so )?(?:sad|upset|helpless|hopeless)|i feel (?:really |very |so )?(?:sad|upset|helpless|hopeless)|i(?:'ve| have) been crying|i can't stop crying|i feel like crying)\b"),
    ("fear_or_uncertainty", r"\b(?:i(?:'m| am) (?:afraid|scared|frightened|worried) about (?:what happens|the future|what will happen)|i don't know what to expect|i do not know what to expect|i don't know if this is normal|i do not know if this is normal|i'm not sure whether (?:this|the medication|the medicine) is safe|i am not sure whether (?:this|the medication|the medicine) is safe|i'm concerned about|i am concerned about)\b"),
    ("correction", r"\b(?:no,? that's not|that isn't what happened|you got that wrong|that's incorrect|that is incorrect|i meant|to correct that|the earlier entry is wrong|the earlier report is wrong|please correct (?:that|the time|the entry|the record)|i(?:'m| am) correcting|that report was withdrawn|this report was withdrawn|show both versions)\b"),
    ("positive_moment", r"\b(?:what a relief|i feel relieved|i(?:'m| am) relieved|i(?:'m| am) hopeful|i feel hopeful|we had a good day|she had a good day|he had a good day|that went well|i(?:'m| am) proud of|i(?:'m| am) grateful|i feel grateful|we got through today)\b"),
    ("vague_concern", r"^\s*(?:something(?:'s| is| isn't| is not) (?:not )?right|something is wrong|something feels different|i'm worried|i am worried|i don't know what's happening)[.!? ]*\s*$"),
)


def _classify_interaction_policy(value: str) -> dict[str, Any]:
    """Resolve explicit, turn-local caregiver signals without persisting emotion."""
    signals = [
        code for code, pattern in _INTERACTION_SIGNAL_PATTERNS
        if re.search(pattern, value, re.IGNORECASE)
    ]
    low_capacity = is_low_capacity_caregiver_message(value)
    critical_safety = is_critical_safety_message(value)
    if low_capacity:
        signals.append("low_capacity")
    if critical_safety:
        signals.append("critical_safety")

    signal_set = set(signals)
    listening = bool(
        signal_set & {"grief", "self_blame", "loneliness", "distress", "anger"}
    )
    pause = "pause" in signal_set
    continuity = "continuity_repair" in signal_set
    vague = "vague_concern" in signal_set

    if critical_safety:
        mode = "emergency"
    elif pause:
        mode = "pause"
    elif continuity:
        mode = "continuity_repair"
    elif listening:
        mode = "listen"
    elif low_capacity:
        mode = "low_demand_support"
    elif "fear_or_uncertainty" in signal_set:
        mode = "cautious_explanation"
    elif "correction" in signal_set:
        mode = "correction"
    elif vague:
        mode = "clarify"
    elif "positive_moment" in signal_set:
        mode = "acknowledge_positive"
    else:
        mode = "answer"

    return {
        "interaction_mode": mode,
        "interaction_signals": tuple(signals),
        "interaction_critical_safety": critical_safety,
        "interaction_question_budget": 0 if critical_safety or pause else 1,
        "interaction_sentence_limit": None if critical_safety else (2 if pause or low_capacity else None),
        "interaction_history_retrieval_required": bool(
            not critical_safety and not pause and (continuity or vague)
        ),
        "interaction_do_not_force_workflow": bool(
            not critical_safety and (
                pause or listening or low_capacity
                or "fear_or_uncertainty" in signal_set
                or "positive_moment" in signal_set
            )
        ),
    }


def _build_turn_intent(
    category: str,
    confidence: str,
    matched_rule: str,
    interaction: dict[str, Any],
    requires_review: bool = False,
    historical_retrieval: bool = False,
    conversational_only: bool = True,
) -> TurnIntent:
    return TurnIntent(
        category, confidence, matched_rule, requires_review,
        historical_retrieval, conversational_only, **interaction,
    )


def classify_turn_intent(text: str) -> TurnIntent:
    """Classify explicit linguistic signals; ambiguous messages remain unknown."""
    value = (text or "").strip().casefold()
    interaction = _classify_interaction_policy(value)
    if not value:
        return _build_turn_intent("unknown", "none", "empty_message", interaction)
    rules: tuple[tuple[str, str, str, bool, bool], ...] = (
        ("courtesy", r"^(?:thanks|thank you|thanks so much|got it|okay|ok|alright|understood|that helps)[.! ]*$", "standalone_courtesy", False, False),
        ("topic_switch", r"\b(?:new topic|different question|separate question|unrelated question|on another topic|on a separate note|by the way|moving on to|let'?s move on|let'?s switch topics|switching topics|changing the subject|another topic|something else)\b", "explicit_topic_switch", False, False),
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
            return _build_turn_intent(
                category, "rule_based", rule, interaction,
                requires_review=requires_review,
                historical_retrieval=historical,
            )
    return _build_turn_intent("general", "low", "no_specific_signal", interaction)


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
    if getattr(intent, "interaction_critical_safety", False):
        return DialogueDecision(
            "prioritize_immediate_safety",
            "An explicit immediate-safety signal takes precedence over ordinary dialogue and pending questions.",
            ask_saved_question=False,
            preserve_uncertainty=True,
        )
    if getattr(intent, "interaction_mode", "answer") == "pause":
        return DialogueDecision(
            "respect_pause",
            "The caregiver explicitly asked to pause; do not reopen a workflow or ask a pending question.",
            ask_saved_question=False,
            preserve_uncertainty=True,
        )
    if intent.category == "courtesy":
        return DialogueDecision(
            "conversational_acknowledgement",
            "A brief acknowledgement is not an answer to an outstanding clarification and does not start a new care topic.",
            ask_saved_question=False,
            preserve_uncertainty=True,
        )
    if intent.category == "topic_resolution":
        return DialogueDecision(
            "acknowledge_topic_closure",
            "The caregiver explicitly closed the current conversational topic; do not reopen it or invent follow-up work.",
            ask_saved_question=False,
            preserve_uncertainty=True,
        )
    if (
        required_question_pending
        and not getattr(intent, "interaction_do_not_force_workflow", False)
        and not (
            getattr(intent, "interaction_history_retrieval_required", False)
            and not retrieval_complete
        )
    ):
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



def execute_conversation_turn(
    *,
    messages: Sequence[Mapping[str, Any]],
    requested_model: str | None = None,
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
        requested_model=requested_model,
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
        validated = validate_provider_response_envelope(
            response,
            expected_provider=provider.provider_id,
            response_format=request.response_format,
        )
        response = ModelResponse(
            content=validated["content"],
            provider=validated["provider"],
            model=validated["model"],
            usage=validated["usage"],
            finish_reason=validated["finish_reason"],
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
