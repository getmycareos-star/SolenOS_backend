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
            decision.action != "explain_conflict"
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
