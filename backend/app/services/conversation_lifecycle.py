"""Authenticated Companion turn scope and access checks."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException

from app.models.care import Caregiver, Person
from app.models.caregiver_access import CaregiverAccessGrant
from app.services.caregiver_permissions import require_caregiver_permission


@dataclass(frozen=True)
class CompanionAccessScope:
    person_id: str
    caregiver_id: str
    person: Person
    caregiver: Caregiver
    access_grant: CaregiverAccessGrant
    can_view_documents: bool


def authorize_companion_scope(
    db: Any,
    *,
    person_id: str,
    caregiver_id: str,
    requested_person_id: str,
) -> CompanionAccessScope:
    """Resolve the exact person/caregiver pair and permissions before any retrieval."""
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    can_view_documents = True
    try:
        require_caregiver_permission(db, person_id, caregiver_id, "view_documents")
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
        can_view_documents = False
    if requested_person_id != person_id:
        raise HTTPException(
            status_code=403,
            detail="This session is not authorised for that care record",
        )

    person = db.query(Person).filter_by(id=person_id).first()
    caregiver = db.query(Caregiver).filter_by(
        id=caregiver_id, person_id=person_id
    ).first()
    access_grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id == caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).first()
    if person is None or caregiver is None or access_grant is None:
        raise HTTPException(status_code=403, detail="Care record session is invalid")
    return CompanionAccessScope(
        person_id=str(person_id),
        caregiver_id=str(caregiver_id),
        person=person,
        caregiver=caregiver,
        access_grant=access_grant,
        can_view_documents=can_view_documents,
    )


async def resolve_or_create_conversation_session(
    db: Any,
    request: Any,
    *,
    person_id: str,
    caregiver_id: str,
    requested_session_id: str | None,
    first_message: str,
) -> Any:
    """Resolve only an active session in this exact scope or persist a new one."""
    import asyncio
    import logging

    from fastapi import HTTPException
    from app.models.collaboration import ConversationSession

    logger = logging.getLogger(__name__)
    if requested_session_id:
        session = db.query(ConversationSession).filter_by(
            id=requested_session_id,
            person_id=person_id,
            caregiver_id=caregiver_id,
            status="active",
        ).first()
        if session is None:
            raise HTTPException(
                status_code=404,
                detail="Active conversation not found for this care record",
            )
        return session

    session = ConversationSession(
        person_id=person_id,
        caregiver_id=caregiver_id,
        title=first_message[:80],
    )
    db.add(session)
    db.flush()
    db.refresh(session)
    request.state.companion_new_session_id = str(session.id)
    try:
        # Persist before the route releases its read transaction and waits for
        # the durable per-session turn lease.
        if await request.is_disconnected():
            db.rollback()
            raise asyncio.CancelledError
        db.commit()
        db.refresh(session)
    except Exception as exc:
        db.rollback()
        logger.exception("Companion conversation session failed to persist")
        raise HTTPException(
            status_code=503,
            detail="Companion conversation could not be confirmed as persisted. No saved response is confirmed; please retry.",
        ) from exc
    return session


def reload_active_conversation_with_dialogue(
    db: Any,
    *,
    session_id: str,
    person_id: str,
    caregiver_id: str,
) -> tuple[Any, dict[str, Any], str | None]:
    """Re-check session ownership after queueing and load its scoped dialogue state."""
    from fastapi import HTTPException
    from app.models.collaboration import ConversationSession
    from app.services.conversation_dialogue_manager import load_session_dialogue_state

    session = db.query(ConversationSession).filter(
        ConversationSession.id == str(session_id),
        ConversationSession.person_id == str(person_id),
        ConversationSession.caregiver_id == str(caregiver_id),
        ConversationSession.status == "active",
    ).first()
    if session is None:
        raise HTTPException(
            status_code=409,
            detail="This conversation is no longer active. Start a new conversation to continue",
        )
    state, pending_question = load_session_dialogue_state(
        db,
        session,
        person_id=str(person_id),
        caregiver_id=str(caregiver_id),
    )
    return session, state, pending_question


def stage_validated_conversation_turn(
    db: Any,
    session: Any,
    *,
    user_text: str,
    assistant_text: str,
    guard_verdict: str | None,
    safety_note: str | None,
    evidence_ids: list[str],
    source_record_refs: list[dict[str, Any]],
    response_metadata: dict[str, Any],
    client_turn_id: str | None,
    timestamp: Any,
    intent: Any,
    decision: Any,
    track_topic: bool,
    pending_question_ids: list[str] | None,
) -> tuple[Any, Any]:
    """Stage a validated user/assistant pair and dialogue state in one DB transaction.

    This function deliberately does not commit. The caller must commit or roll
    back the entire pair and state together after its disconnect/idempotency checks.
    """
    import json
    from datetime import timedelta

    from app.models.collaboration import ConversationMessage
    from app.services.conversation_dialogue_manager import (
        is_essential_clarification_question,
        persist_dialogue_state,
    )

    user_row = ConversationMessage(
        session_id=str(session.id),
        role="user",
        content=user_text,
        guard_verdict=None,
        safety_note=None,
        evidence_ids_json="[]",
        source_record_refs_json="[]",
        created_at=timestamp,
    )
    db.add(user_row)
    db.flush()
    response_metadata["source_message_id"] = str(user_row.id)

    assistant_row = ConversationMessage(
        session_id=str(session.id),
        role="assistant",
        content=assistant_text,
        guard_verdict=guard_verdict,
        safety_note=safety_note,
        evidence_ids_json=json.dumps(evidence_ids),
        source_record_refs_json=json.dumps(source_record_refs, ensure_ascii=False),
        client_turn_id=client_turn_id,
        response_metadata_json=json.dumps(
            response_metadata, ensure_ascii=False, default=str
        ),
        created_at=timestamp + timedelta(microseconds=1),
    )
    db.add(assistant_row)
    db.flush()

    persist_dialogue_state(
        session,
        intent=intent,
        decision=decision,
        user_message_id=str(user_row.id),
        assistant_message_id=str(assistant_row.id),
        timestamp=timestamp.isoformat(),
        track_topic=track_topic,
        pending_question_ids=pending_question_ids,
        assistant_asked_clarification=(
            decision.action in {"answer_or_clarify", "qualified_answer", "ask_saved_question", "state_not_found"}
            and is_essential_clarification_question(assistant_text)
        ),
    )
    return user_row, assistant_row


async def commit_validated_conversation_turn(
    db: Any,
    request: Any,
    *,
    user_message: Any,
    assistant_message: Any,
) -> None:
    """Commit and refresh the validated pair after the client-disconnect check."""
    import asyncio

    if await request.is_disconnected():
        db.rollback()
        raise asyncio.CancelledError
    db.commit()
    db.refresh(user_message)
    db.refresh(assistant_message)



def companion_idempotency_lock_key(person_id: str, caregiver_id: str, client_turn_id: str) -> str:
    """Scope a turn lease to one care recipient, caregiver, and client turn."""
    import hashlib

    identity = "\\0".join((str(person_id), str(caregiver_id), str(client_turn_id)))
    return "idempotency:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


async def acquire_companion_turn_lease(
    db: Any,
    request: Any,
    lock_key: str,
    *,
    wait_timeout_seconds: float = 2.5,
    request_started: float | None = None,
) -> None:
    """Acquire a durable, request-owned PostgreSQL lease before a Companion turn."""
    import asyncio
    import logging
    import math
    import time
    import uuid

    from sqlalchemy import text
    from fastapi import HTTPException
    from app.services.conversation_inference import (
        COMPANION_MAX_TURN_QUEUE_SECONDS,
        COMPANION_RESPONSE_RESERVE_SECONDS,
        _companion_request_budget_seconds,
    )

    logger = logging.getLogger(__name__)
    try:
        requested_wait = float(wait_timeout_seconds)
    except (TypeError, ValueError):
        requested_wait = 2.5
    if not math.isfinite(requested_wait):
        requested_wait = 2.5
    wait_timeout_seconds = max(0.0, min(requested_wait, COMPANION_MAX_TURN_QUEUE_SECONDS))
    if request_started is not None:
        remaining = (
            _companion_request_budget_seconds()
            - max(0.0, time.perf_counter() - request_started)
            - COMPANION_RESPONSE_RESERVE_SECONDS
        )
        if remaining < 1.0:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "companion_request_budget_exhausted",
                    "message": "The care record took too long to prepare a safe response. No care information was changed. Please try again.",
                },
            )
        wait_timeout_seconds = min(wait_timeout_seconds, remaining)
    if wait_timeout_seconds < 1.0:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "companion_request_budget_exhausted",
                "message": "The care record took too long to prepare a safe response. No care information was changed. Please try again.",
            },
        )
    if db.get_bind().dialect.name != "postgresql":
        raise HTTPException(
            status_code=503,
            detail="Companion conversation safety requires the PostgreSQL database. Please retry when it is available.",
        )
    if not lock_key or len(lock_key) > 160:
        raise HTTPException(status_code=500, detail="Companion turn lock key is invalid")
    owner_token = getattr(request.state, "companion_turn_lease_owner", None)
    if not owner_token:
        owner_token = str(uuid.uuid4())
        request.state.companion_turn_lease_owner = owner_token
        request.state.companion_turn_leases = []
    deadline = time.monotonic() + max(1.0, wait_timeout_seconds)
    while True:
        try:
            acquired = db.execute(
                text(
                    "INSERT INTO companion_turn_leases "
                    "(lock_key, owner_token, expires_at, updated_at) "
                    "VALUES (:lock_key, :owner_token, "
                    "now() + interval '360 seconds', now()) "
                    "ON CONFLICT (lock_key) DO UPDATE SET "
                    "owner_token = EXCLUDED.owner_token, "
                    "expires_at = EXCLUDED.expires_at, "
                    "updated_at = EXCLUDED.updated_at "
                    "WHERE companion_turn_leases.expires_at <= now() "
                    "RETURNING lock_key"
                ),
                {"lock_key": lock_key, "owner_token": owner_token},
            ).first()
            if acquired is not None:
                db.commit()
            else:
                db.rollback()
        except Exception as exc:
            db.rollback()
            logger.exception("Companion turn lease acquisition failed")
            raise HTTPException(
                status_code=503,
                detail="SolenOS is temporarily unable to reserve this conversation safely. Please retry.",
            ) from exc
        if acquired is not None:
            request.state.companion_turn_leases.append(lock_key)
            return
        if time.monotonic() >= deadline:
            raise HTTPException(
                status_code=409,
                detail="Another response is still being saved for this conversation. Please retry this message.",
            )
        await asyncio.sleep(0.1)


def ensure_companion_turn_leases_owned(db: Any, request: Any) -> None:
    """Fence late responses whose request-owned lease expired or was replaced."""
    from datetime import datetime, timezone

    from fastapi import HTTPException
    from app.models.collaboration import CompanionTurnLease

    owned_keys = getattr(request.state, "companion_turn_leases", [])
    owner_token = getattr(request.state, "companion_turn_lease_owner", None)
    if not owned_keys:
        return
    still_owned = [
        key for key in owned_keys
        if db.query(CompanionTurnLease.lock_key).filter(
            CompanionTurnLease.lock_key == key,
            CompanionTurnLease.owner_token == owner_token,
            CompanionTurnLease.expires_at > datetime.now(timezone.utc),
        ).with_for_update().first() is not None
    ]
    if len(still_owned) != len(owned_keys):
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="This conversation took too long to reserve safely. Please retry.",
        )


def release_companion_turn_leases(db: Any, request: Any) -> None:
    """Release only this request's leases after its committed turn pair is durable."""
    import logging

    from sqlalchemy import text

    logger = logging.getLogger(__name__)
    leases = getattr(request.state, "companion_turn_leases", [])
    owner_token = getattr(request.state, "companion_turn_lease_owner", None)
    if not leases or not owner_token or db.get_bind().dialect.name != "postgresql":
        return
    try:
        db.rollback()
        for lock_key in reversed(leases):
            db.execute(
                text(
                    "DELETE FROM companion_turn_leases "
                    "WHERE lock_key = :lock_key AND owner_token = :owner_token"
                ),
                {"lock_key": lock_key, "owner_token": owner_token},
            )
        db.commit()
        request.state.companion_turn_leases = []
    except Exception:
        db.rollback()
        logger.exception("Companion turn lease release deferred to request teardown")



def resolve_anonymous_session_id(request: Any, db: Any, person_id: str, caregiver_id: str) -> str:
    """Revalidate the bearer capability before a conversation read, write, or replay."""
    import hashlib
    from datetime import datetime, timezone

    from fastapi import HTTPException
    from app.models.anonymous_session import AnonymousSession

    authorization = request.headers.get("authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="A valid SolenOS anonymous session is required")
    token_hash = hashlib.sha256(token.strip().encode("utf-8")).hexdigest()
    session = db.query(AnonymousSession).filter(
        AnonymousSession.token_hash == token_hash,
        AnonymousSession.person_id == str(person_id),
        AnonymousSession.caregiver_id == str(caregiver_id),
        AnonymousSession.revoked_at.is_(None),
        AnonymousSession.expires_at > datetime.now(timezone.utc),
    ).first()
    if session is None:
        raise HTTPException(status_code=401, detail="Anonymous session is invalid or expired")
    state_session_id = getattr(request.state, "anonymous_session_id", None)
    if state_session_id and str(state_session_id) != str(session.id):
        raise HTTPException(status_code=401, detail="The authenticated session changed during this request")
    request.state.anonymous_session_id = str(session.id)
    return str(session.id)



def build_input_channel_note(channel: str, transcription_confidence: float | None = None) -> str:
    """Apply voice-transcript caution without creating a separate conversation path."""
    if channel == "text":
        return ""
    if channel != "voice":
        raise ValueError("Unsupported conversation input channel")
    if transcription_confidence is not None and transcription_confidence < 0.75:
        return (
            "SPOKEN INPUT NOTE: This message came from speech recognition and may contain mistakes. "
            "Do not treat names, dates, times, medication names, or numbers as certain. "
            "Ask one short question before relying on an unclear or consequential detail. "
            "Do not repeat the whole message unless needed to confirm an important detail."
        )
    return (
        "SPOKEN INPUT NOTE: This message came from speech recognition. "
        "Recognition confidence is not a guarantee of accuracy. "
        "If a name, date, time, medication name, or number is unclear or consequential, "
        "ask one short question before relying on it. "
        "Do not repeat the whole message unless needed to confirm an important detail."
    )


def revalidate_companion_replay_access(
    db: Any,
    *,
    person_id: str,
    caregiver_id: str,
    bearer_session_id: str,
    response_requires_document_permission: Any,
    history_source_restrictions: Any,
    replay_response: dict | None = None,
) -> None:
    """Re-authorize a persisted response immediately before replay.

    A replay avoids model inference, but it still discloses care history. The
    request-entry scope check is not enough if a membership or bearer session
    is revoked between that check and the replay. Row locks make the final
    authorization check the serialization point against concurrent revocation.
    """
    from datetime import datetime, timezone

    from app.models.anonymous_session import AnonymousSession
    from app.models.collaboration import ConversationMessage

    grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == str(person_id),
        CaregiverAccessGrant.caregiver_id == str(caregiver_id),
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).populate_existing().with_for_update().first()
    if grant is None:
        raise HTTPException(status_code=403, detail="Caregiver access changed before this saved response could be returned")
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    require_caregiver_permission(db, person_id, caregiver_id, "view_conversations")
    if replay_response is not None:
        try:
            require_caregiver_permission(db, person_id, caregiver_id, "view_documents")
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            if response_requires_document_permission(
                db, person_id=person_id, response=replay_response,
            ):
                raise HTTPException(
                    status_code=403,
                    detail="Document access changed; this saved response cannot be replayed.",
                ) from exc

        # A retry is another disclosure of the persisted assistant answer.
        # Revalidate the exact saved assistant row and its source records just
        # as history reads do; do not replay content whose evidence was deleted.
        assistant_message_id = replay_response.pop("_assistant_message_id", None)
        assistant_row = db.query(ConversationMessage).filter(
            ConversationMessage.id == str(assistant_message_id or ""),
            ConversationMessage.session_id == str(replay_response.get("session_id") or ""),
            ConversationMessage.role == "assistant",
        ).with_for_update().first()
        if assistant_row is None:
            raise HTTPException(
                status_code=503,
                detail="SolenOS could not confirm the saved response before retrying. Please refresh the conversation.",
            )
        if history_source_restrictions(db, str(person_id), [assistant_row]):
            restricted_text = "This earlier response is unavailable because one or more saved sources have changed or are no longer available."
            replay_response.update({
                "reply": restricted_text,
                "guard_verdict": "access_restricted",
                "safety_note": None,
                "confidence": None,
                "evidence_ids": [],
                "source_event_ids": [],
                "source_evidence_ids": [],
                "source_document_analysis_ids": [],
                "source_appointment_ids": [],
                "source_assertion_ids": [],
                "source_lcr_context_ids": [],
                "source_freshness_assessment_ids": [],
                "freshness_source_status": "restricted",
                "source_record_refs": [],
                "claim_provenance": {"coverage": "restricted", "claims": []},
                "lcr_context_coverage": {"status": "restricted"},
                "ai_generated": None,
                "response_mode": "access_restricted",
                "written_to_lcr": False,
                "persistence": "conversation_only",
                "care_update_candidates": [],
            })
            for message in replay_response.get("messages", []):
                if isinstance(message, dict) and message.get("role") == "assistant":
                    message.update({
                        "text": restricted_text,
                        "guard_verdict": "access_restricted",
                        "safety_note": None,
                        "ai_generated": None,
                        "response_mode": "access_restricted",
                        "claim_provenance": {"coverage": "restricted", "claims": []},
                    })
    bearer = db.query(AnonymousSession.id).filter(
        AnonymousSession.id == str(bearer_session_id),
        AnonymousSession.person_id == str(person_id),
        AnonymousSession.caregiver_id == str(caregiver_id),
        AnonymousSession.revoked_at.is_(None),
        AnonymousSession.expires_at > datetime.now(timezone.utc),
    ).with_for_update().first()
    if bearer is None:
        raise HTTPException(status_code=401, detail="Your SolenOS session expired or was revoked before this saved response could be returned")
