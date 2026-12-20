"""SolenOS-owned persistent dialogue lifecycle, separate from the Living Care Record."""
from __future__ import annotations

import json
from typing import Any, Mapping, Sequence


DIALOGUE_TOPIC_IDLE_DAYS = 30


def _parse_dialogue_timestamp(value: Any):
    from datetime import datetime, timezone

    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def expire_stale_dialogue_state(
    current: Mapping[str, Any] | None, *, now: str | None = None,
) -> dict[str, Any]:
    """Close abandoned topics and clarifications without deleting conversation history."""
    from datetime import datetime, timedelta, timezone

    state = load_dialogue_state(json.dumps(dict(current or {})))
    now_value = _parse_dialogue_timestamp(now) if now else datetime.now(timezone.utc)
    if now_value is None:
        return state
    cutoff = now_value - timedelta(days=DIALOGUE_TOPIC_IDLE_DAYS)
    active_id = state.get("active_topic_message_id")
    active_status = state.get("active_topic_status")
    last_seen = (
        _parse_dialogue_timestamp(state.get("active_topic_last_seen_at"))
        or _parse_dialogue_timestamp(state.get("active_topic_started_at"))
    )
    topic_expired = bool(
        active_id and active_status == "active" and (last_seen is None or last_seen < cutoff)
    )
    pending = state.get("pending_clarification")
    pending_expired = False
    if isinstance(pending, dict) and pending.get("status") in {"awaiting_response", "response_received"}:
        asked_at = _parse_dialogue_timestamp(pending.get("asked_at"))
        pending_expired = asked_at is None or asked_at < cutoff
    if topic_expired:
        state["topic_history"] = [
            *state.get("topic_history", []),
            {
                "message_id": active_id,
                "status": "expired",
                "started_at": state.get("active_topic_started_at", ""),
                "ended_at": now_value.isoformat(),
            },
        ][-12:]
        state["active_topic_message_id"] = None
        state["active_topic_status"] = "expired"
        state["active_topic_started_at"] = ""
        state["active_topic_last_seen_at"] = ""
        if isinstance(pending, dict) and pending.get("status") in {"awaiting_response", "response_received"}:
            pending = {**pending, "status": "expired"}
    elif pending_expired and isinstance(pending, dict):
        pending = {**pending, "status": "expired"}
    state["pending_clarification"] = pending
    return state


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
    if active_status not in {"active", "resolved", "expired"}:
        active_status = "active" if active_id else "none"
    active_started_at = str(value.get("active_topic_started_at") or "")[:64]
    active_last_seen_at = str(value.get("active_topic_last_seen_at") or "")[:64]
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
            or status not in {"awaiting_response", "response_received", "superseded", "resolved", "expired"}):
            pending = None
        else:
            pending = {"message_id": message_id, "topic_message_id": topic_id,
                       "asked_at": str(pending.get("asked_at") or "")[:64], "status": status}
    history = value.get("topic_history")
    if not isinstance(history, list):
        history = []
    normalized_history = []
    for item in history[-12:]:
        if isinstance(item, dict) and isinstance(item.get("message_id"), str) and item.get("status") in {"active", "resolved", "superseded", "expired"}:
            normalized_history.append({
                "message_id": item["message_id"][:64], "status": item["status"],
                "started_at": str(item.get("started_at") or "")[:64],
                "ended_at": str(item.get("ended_at") or "")[:64] or None,
            })
    last_turn = value.get("last_turn")
    if isinstance(last_turn, dict):
        def bounded_text(name: str, limit: int = 64) -> str | None:
            item = last_turn.get(name)
            return item[:limit] if isinstance(item, str) and item else None
        last_turn = {
            "user_message_id": bounded_text("user_message_id"),
            "assistant_message_id": bounded_text("assistant_message_id"),
            "intent": bounded_text("intent"),
            "intent_confidence": bounded_text("intent_confidence", 32),
            "decision": bounded_text("decision"),
            "occurred_at": bounded_text("occurred_at"),
            "conversation_text_is_lcr_evidence": False,
            "lcr_write_permitted": False,
        }
    else:
        last_turn = None
    return {"schema_version": 2, "active_topic_message_id": active_id,
            "active_topic_status": active_status, "active_topic_started_at": active_started_at,
            "active_topic_last_seen_at": active_last_seen_at, "topic_history": normalized_history,
            "pending_clarification": pending, "pending_question_ids": pending_ids,
            "last_turn": last_turn}


def advance_dialogue_state(
    current: Mapping[str, Any] | None, *, intent: Any, decision: Any,
    user_message_id: str, timestamp: str, track_topic: bool = True,
    pending_question_ids: Sequence[str] | None = None, assistant_message_id: str | None = None,
    assistant_asked_clarification: bool = False,
) -> dict[str, Any]:
    """Advance topic and clarification pointers without copying care facts."""
    prior = expire_stale_dialogue_state(load_dialogue_state(json.dumps(dict(current or {}))), now=timestamp)
    active_topic_id = prior.get("active_topic_message_id")
    active_topic_status = prior.get("active_topic_status", "none")
    active_topic_started_at = prior.get("active_topic_started_at", "")
    active_topic_last_seen_at = prior.get("active_topic_last_seen_at", "")
    topic_history = list(prior.get("topic_history", []))
    pending = prior.get("pending_clarification")
    if pending and pending.get("status") == "awaiting_response":
        if intent.category == "topic_switch":
            pending = {**pending, "status": "superseded"}
        elif intent.category == "topic_resolution":
            pending = {**pending, "status": "resolved"}
        elif intent.category in {"follow_up", "clarification", "correction"} or (intent.category == "general" and track_topic):
            pending = {**pending, "status": "response_received"}
            if active_topic_id and active_topic_status == "active":
                active_topic_last_seen_at = timestamp
        elif intent.category not in {"general", "courtesy"}:
            pending = {**pending, "status": "superseded"}
    if intent.category == "topic_resolution":
        if active_topic_id and active_topic_status != "resolved":
            topic_history.append({"message_id": active_topic_id, "status": "resolved", "started_at": active_topic_started_at, "ended_at": timestamp})
        active_topic_status = "resolved"
        active_topic_last_seen_at = timestamp
        pending = {**pending, "status": "resolved"} if pending else None
    elif track_topic and intent.category not in {"follow_up", "general", "courtesy"}:
        if active_topic_id and active_topic_id != user_message_id:
            prior_status = "resolved" if active_topic_status == "resolved" else "superseded"
            topic_history.append({"message_id": active_topic_id, "status": prior_status, "started_at": active_topic_started_at, "ended_at": timestamp})
        active_topic_id = user_message_id
        active_topic_status = "active"
        active_topic_started_at = timestamp
        active_topic_last_seen_at = timestamp
    elif track_topic and intent.category == "follow_up" and active_topic_status in {"resolved", "expired", "none"}:
        active_topic_id = user_message_id
        active_topic_status = "active"
        active_topic_started_at = timestamp
        active_topic_last_seen_at = timestamp
    elif track_topic and intent.category == "follow_up":
        active_topic_last_seen_at = timestamp
    if assistant_asked_clarification and assistant_message_id and active_topic_id:
        pending = {"message_id": assistant_message_id, "topic_message_id": active_topic_id,
                   "asked_at": timestamp, "status": "awaiting_response"}
    elif isinstance(pending, dict) and pending.get("status") == "response_received":
        # Once the assistant has processed the caregiver's answer, stop carrying
        # the old question into unrelated turns. A newly asked question above
        # replaces it and remains pending.
        pending = None
    next_pending_ids = prior.get("pending_question_ids", [])
    if pending_question_ids is not None:
        next_pending_ids = list(dict.fromkeys(item for item in pending_question_ids if isinstance(item, str) and 0 < len(item) <= 64))[:10]
    return {
        "schema_version": 2, "active_topic_message_id": active_topic_id,
        "active_topic_status": active_topic_status, "active_topic_started_at": active_topic_started_at,
        "active_topic_last_seen_at": active_topic_last_seen_at, "topic_history": topic_history[-12:],
        "pending_clarification": pending, "pending_question_ids": next_pending_ids,
        "last_turn": {"user_message_id": user_message_id, "assistant_message_id": assistant_message_id,
                      "intent": intent.category, "intent_confidence": intent.confidence,
                      "decision": decision.action, "occurred_at": timestamp,
                      "conversation_text_is_lcr_evidence": False, "lcr_write_permitted": False},
    }


def load_latest_cross_session_referential_topic(
    db: Any,
    *,
    current_session_id: str,
    person_id: str,
    caregiver_id: str,
    now: str | None = None,
    session_scan_limit: int = 20,
) -> dict[str, Any] | None:
    """Resolve a recent active or resolved topic from another authorized session.

    This is only a referential-dialogue aid. It reads a caregiver-authored
    message by its durable pointer, applies the existing 30-day topic expiry,
    and never copies assistant text or promotes dialogue into the LCR.
    A recently resolved topic remains usable as historical context for a
    recurrence question, but is never described as currently active.
    """
    from datetime import datetime, timedelta, timezone
    from app.models.collaboration import ConversationMessage, ConversationSession

    now_value = _parse_dialogue_timestamp(now) if now else datetime.now(timezone.utc)
    if now_value is None:
        return None
    cutoff = now_value - timedelta(days=DIALOGUE_TOPIC_IDLE_DAYS)
    bounded_session_limit = max(1, min(int(session_scan_limit or 1), 50))
    sessions = (
        db.query(ConversationSession)
        .filter(
            ConversationSession.person_id == str(person_id),
            ConversationSession.caregiver_id == str(caregiver_id),
            ConversationSession.id != str(current_session_id),
        )
        .order_by(
            ConversationSession.updated_at.desc().nullslast(),
            ConversationSession.created_at.desc(),
        )
        .limit(bounded_session_limit)
        .all()
    )
    for prior_session in sessions:
        state = expire_stale_dialogue_state(
            load_dialogue_state(prior_session.dialogue_state_json),
            now=now_value.isoformat(),
        )
        topic_id = None
        topic_status = None
        active_id = state.get("active_topic_message_id")
        active_status = state.get("active_topic_status")
        last_seen = (
            _parse_dialogue_timestamp(state.get("active_topic_last_seen_at"))
            or _parse_dialogue_timestamp(state.get("active_topic_started_at"))
        )
        if active_id and active_status == "active":
            topic_id, topic_status = active_id, "active"
        elif active_id and active_status == "resolved" and last_seen and last_seen >= cutoff:
            topic_id, topic_status = active_id, "resolved"
        if not topic_id:
            topic_history = state.get("topic_history")
            for historical_topic in reversed(topic_history if isinstance(topic_history, list) else []):
                if not isinstance(historical_topic, dict):
                    continue
                status = str(historical_topic.get("status") or "").casefold()
                ended_at = _parse_dialogue_timestamp(historical_topic.get("ended_at"))
                historical_id = historical_topic.get("message_id")
                if (
                    historical_id
                    and status in {"resolved", "superseded"}
                    and ended_at is not None
                    and ended_at >= cutoff
                ):
                    topic_id, topic_status = historical_id, status
                    break
        if not topic_id:
            continue
        message = (
            db.query(ConversationMessage)
            .filter(
                ConversationMessage.id == str(topic_id),
                ConversationMessage.session_id == str(prior_session.id),
                ConversationMessage.role == "user",
            )
            .first()
        )
        if message is None:
            continue
        return {
            "message": message,
            "state": state,
            "source_session_id": str(prior_session.id),
            "topic_status": topic_status,
            "information_status": "conversation_context_only",
            "is_lcr_assertion": False,
            "is_care_evidence": False,
        }
    return None


def carry_forward_cross_session_topic(
    current_state: Mapping[str, Any] | None,
    prior_topic: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Carry an authorized active topic pointer into a new session's state."""
    state = load_dialogue_state(current_state)
    if not isinstance(prior_topic, Mapping) or prior_topic.get("topic_status") != "active":
        return state
    message = prior_topic.get("message")
    message_id = str(getattr(message, "id", "") or "")
    prior_state = prior_topic.get("state")
    if not message_id or not isinstance(prior_state, Mapping):
        return state
    state["active_topic_message_id"] = message_id
    state["active_topic_status"] = "active"
    state["active_topic_started_at"] = (
        prior_state.get("active_topic_started_at")
        or prior_state.get("active_topic_last_seen_at")
    )
    state["active_topic_last_seen_at"] = prior_state.get("active_topic_last_seen_at")
    return state


def load_session_dialogue_state(db: Any, session: Any, *, person_id: str, caregiver_id: str) -> tuple[dict[str, Any], str | None]:
    """Load state and its pending question only inside the authenticated session scope."""
    from app.models.collaboration import ConversationMessage, ConversationSession

    state = expire_stale_dialogue_state(load_dialogue_state(session.dialogue_state_json))
    session.dialogue_state_json = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    pending = state.get("pending_clarification")
    if not isinstance(pending, dict) or pending.get("status") not in {"awaiting_response", "response_received"}:
        return state, None
    row = db.query(ConversationMessage).join(
        ConversationSession, ConversationMessage.session_id == ConversationSession.id
    ).filter(
        ConversationMessage.id == pending.get("message_id"),
        ConversationMessage.role == "assistant",
        ConversationSession.id == str(session.id),
        ConversationSession.person_id == str(person_id),
        ConversationSession.caregiver_id == str(caregiver_id),
    ).first()
    return state, (row.content or "").strip()[:600] if row is not None else None


def build_dialogue_policy_envelope(
    intent: Any, decision: Any, state: Mapping[str, Any], pending_text: str | None,
    response_strategy: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the provider-neutral turn instruction from backend-owned state."""
    pending = state.get("pending_clarification")
    return {
        "intent": intent.category,
        "intent_confidence": intent.confidence,
        "intent_rule": intent.matched_rule,
        "decision": decision.action,
        "decision_rationale": decision.rationale,
        "ask_saved_question": decision.ask_saved_question,
        "clarification_policy": (
            "ask_one_backend_approved_question"
            if decision.ask_saved_question
            else "ask_one_only_if_an_essential_detail_is_missing"
        ),
        "preserve_uncertainty": decision.preserve_uncertainty,
        "active_topic_status": state.get("active_topic_status"),
        "pending_clarification_status": pending.get("status") if isinstance(pending, dict) else "none",
        "pending_clarification_text": pending_text,
        "interaction_policy": {
            "mode": getattr(intent, "interaction_mode", "answer"),
            "signals": list(getattr(intent, "interaction_signals", ()) or ()),
            "critical_safety": bool(getattr(intent, "interaction_critical_safety", False)),
            "question_budget": getattr(intent, "interaction_question_budget", 1),
            "sentence_limit": getattr(intent, "interaction_sentence_limit", None),
            "history_retrieval_required": bool(
                getattr(intent, "interaction_history_retrieval_required", False)
            ),
            "do_not_force_workflow": bool(
                getattr(intent, "interaction_do_not_force_workflow", False)
            ),
            "turn_local": True,
            "diagnostic": False,
        },
        "do_not_repeat_pending_question": bool(
            pending_text and isinstance(pending, dict)
            and pending.get("status") in {"awaiting_response", "response_received"}
        ),
        "caregiver_has_responded_to_pending_question": bool(
            isinstance(pending, dict) and pending.get("status") == "response_received"
        ),
        "response_strategy": (
            {key: value for key, value in response_strategy.items() if key != "length_policy"}
            if isinstance(response_strategy, Mapping) else None
        ),
        "lcr_write_permitted": False,
        "conversation_text_is_lcr_evidence": False,
    }


_CLARIFICATION_OPENERS = (
    "which ", "what ", "when ", "where ", "who ", "whose ",
    "do you mean ", "did you mean ", "are you referring to ",
    "could you clarify ", "can you clarify ", "could you tell me ",
    "can you tell me ", "to make sure i understand", "just to clarify",
    "before i answer", "one detail would help",
)
_NON_CLARIFICATION_QUESTION_ENDINGS = (
    "does that help?", "would you like me to explain?", "anything else?",
    "is there anything else?", "would that be helpful?", "how can i help?",
    "what can i do for you?", "what would you like help with?",
    "would you like to tell me more?",
)


def is_essential_clarification_question(response_text: str) -> bool:
    """Recognize a direct information-seeking clarification, not every question.

    This intentionally errs on the side of not creating a pending question.
    A rhetorical invitation or closing question must not block later topics.
    """
    text = " ".join((response_text or "").strip().casefold().split())
    if not text or "?" not in text:
        return False
    if any(text.endswith(ending) for ending in _NON_CLARIFICATION_QUESTION_ENDINGS):
        return False
    question_prefix = text.split("?", 1)[0].strip()
    question_sentence = question_prefix.rsplit(".", 1)[-1].strip()
    return any(question_sentence.startswith(opener) for opener in _CLARIFICATION_OPENERS)


def persist_dialogue_state(
    session: Any, *, intent: Any, decision: Any, user_message_id: str,
    assistant_message_id: str, timestamp: str, track_topic: bool,
    pending_question_ids: Sequence[str] | None, assistant_asked_clarification: bool,
) -> dict[str, Any]:
    """Stage state in the caller's transaction; caller owns commit and rollback."""
    state = advance_dialogue_state(
        load_dialogue_state(session.dialogue_state_json),
        intent=intent, decision=decision, user_message_id=user_message_id,
        timestamp=timestamp, track_topic=track_topic,
        pending_question_ids=pending_question_ids,
        assistant_message_id=assistant_message_id,
        assistant_asked_clarification=assistant_asked_clarification,
    )
    session.dialogue_state_json = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    return state
