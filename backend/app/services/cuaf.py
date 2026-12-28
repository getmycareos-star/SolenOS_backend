"""Deterministic CUAF policy, state transitions and execution primitives."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
import logging

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.cuaf import (
    CuafActionProposal, CuafAuditEvent, CuafAuthorization, CuafClarification,
    CuafContextVerification, CuafExecutionRecord, CuafInteraction, CuafInterpretation, CuafPermissionGrant,
    permit_cuaf_governed_insert, permit_cuaf_governed_update,
)

logger = logging.getLogger(__name__)

CUAF_POLICY_VERSION = "cuaf.v1"

# Risk is assigned by this server-owned registry. Callers and model output
# cannot downgrade an operation's authorization requirements.
OPERATION_POLICIES: dict[str, dict[str, Any]] = {
    "lcr.assertion.create": {"risk": "high", "approval": "explicit", "standing": False},
    "lcr.assertion.correct": {"risk": "high", "approval": "explicit", "standing": False},
    "lcr.assertion.review": {"risk": "medium", "approval": "explicit", "standing": False},
    "care_event.correct": {"risk": "high", "approval": "explicit", "standing": False},
    "lcr.assertion.withdraw": {"risk": "high", "approval": "explicit", "standing": False},
    "lcr.record.delete": {"risk": "critical", "approval": "explicit", "standing": False},
    "document.share": {"risk": "high", "approval": "explicit", "standing": False},
    "handoff.draft.approve": {"risk": "high", "approval": "explicit", "standing": False},
    "handoff.send": {"risk": "high", "approval": "explicit", "standing": False},
    "provider.message.send": {"risk": "high", "approval": "explicit", "standing": False},
    "medication.change": {"risk": "critical", "approval": "explicit", "standing": False},
    "appointment.create": {"risk": "medium", "approval": "explicit", "standing": False},
    "appointment.update": {"risk": "medium", "approval": "explicit", "standing": False},
 
…[1 chars truncated — re-run with head/grep/tail for full output]…
ndoff.summary_snapshot if isinstance(handoff.summary_snapshot, dict) else {}
            if summary.get("content_sha256") != expected_summary_hash:
                raise ValueError("The shared handoff content differs from the approved draft")
        expected_draft_hash = payload.get("draft_approval_content_sha256")
        notification_count = db.query(CareNotification.id).filter(
            CareNotification.person_id == person_id,
            CareNotification.source_event_id == handoff_id,
            CareNotification.caregiver_id.in_(expected_recipients or ["__none__"]),
        ).count()
        if notification_count != len(expected_recipients):
            raise ValueError("The handoff notifications were not persisted for every approved recipient")
        draft_id = payload.get("draft_id")
        if draft_id:
            if not expected_draft_hash:
                raise ValueError("The handoff send approval is missing the approved draft content fingerprint")
            draft = db.query(HandoffDraft).filter(
                HandoffDraft.id == draft_id,
                HandoffDraft.person_id == person_id,
                HandoffDraft.caregiver_id == caregiver_id,
                HandoffDraft.review_status == "shared",
                HandoffDraft.approval_content_sha256 == expected_draft_hash,
            ).one_or_none()
            if draft is None:
                raise ValueError("The approved handoff draft was not marked shared")
        return {"verified": True, "handoff_id": handoff.id, "recipient_count": len(actual_recipients)}

    if operation == "appointment.workspace.save":
        workspace_id = result.get("workspace_id")
        revision_id = result.get("revision_id")
        if not all(isinstance(value, str) and value for value in (workspace_id, revision_id)):
            raise ValueError("CUAF workspace receipt must identify its saved workspace and revision")
        from app.models.appointment_workspace import AppointmentWorkspaceRecord, AppointmentWorkspaceRevision
        workspace = db.query(AppointmentWorkspaceRecord).filter(
            AppointmentWorkspaceRecord.id == workspace_id,
            AppointmentWorkspaceRecord.person_id == person_id,
        ).one_or_none()
        revision = db.query(AppointmentWorkspaceRevision).filter(
            AppointmentWorkspaceRevision.id == revision_id,
            AppointmentWorkspaceRevision.person_id == person_id,
            AppointmentWorkspaceRevision.record_id == workspace_id,
        ).one_or_none()
        if workspace is None or revision is None:
            raise ValueError("The appointment workspace revision was not persisted")
        if payload.get("revision_number") is not None and int(payload["revision_number"]) != int(revision.revision_number):
            raise ValueError("The persisted appointment workspace revision does not match the approved revision")
        return {"verified": True, "workspace_id": workspace.id, "revision_id": revision.id}

    if operation == "calendar.event.understand":
        event_id = result.get("event_id")
        if not isinstance(event_id, str) or not event_id:
            raise ValueError("CUAF calendar understanding receipt must identify the event")
        from app.models.calendar_intelligence import ExternalCalendarEvent
        event = db.query(ExternalCalendarEvent).filter(
            ExternalCalendarEvent.id == event_id,
            ExternalCalendarEvent.person_id == person_id,
            ExternalCalendarEvent.caregiver_id == caregiver_id,
        ).one_or_none()
        expected_status = payload.get("understanding_status")
        if event is None or event.source_hash != payload.get("source_hash"):
            raise ValueError("The calendar event changed before its understanding was verified")
        if event.understanding_status != expected_status:
            raise ValueError("The caregiver's calendar understanding was not persisted")
        if (event.caregiver_confirmed_category or "") != str(payload.get("category") or ""):
            raise ValueError("The caregiver-confirmed calendar category does not match the approved understanding")
        expected_note_hash = payload.get("correction_note_sha256")
        actual_note = None
        if event.caregiver_note_ciphertext:
            from app.api.plugins import _dec
            actual_note = _dec(event.caregiver_note_ciphertext)
        actual_note_hash = hashlib.sha256(actual_note.strip().encode("utf-8")).hexdigest() if actual_note and actual_note.strip() else None
        if actual_note_hash != expected_note_hash:
            raise ValueError("The caregiver clarification note does not match the approved understanding")
        return {"verified": True, "event_id": event.id, "understanding_status": event.understanding_status}

    if operation == "calendar.event.link":
        event_id = result.get("event_id")
        appointment_id = payload.get("appointment_id")
        if not isinstance(event_id, str) or not event_id or not isinstance(appointment_id, str) or not appointment_id:
            raise ValueError("CUAF calendar link receipt must identify the event and appointment")
        from app.models.calendar_intelligence import ExternalCalendarEvent
        event = db.query(ExternalCalendarEvent).filter(
            ExternalCalendarEvent.id == event_id,
            ExternalCalendarEvent.person_id == person_id,
            ExternalCalendarEvent.caregiver_id == caregiver_id,
        ).one_or_none()
        if event is None or str(event.appointment_id) != appointment_id:
            raise ValueError("The calendar event was not linked to the approved appointment")
        if payload.get("source_hash") and event.source_hash != payload["source_hash"]:
            raise ValueError("The calendar event source changed before the approved link was verified")
        return {"verified": True, "event_id": event.id, "appointment_id": appointment_id}

    raise ValueError("No persisted-outcome verifier is registered for this CUAF operation")


def _discard_unused_assertion_permit(db: Session, proposal_id: str) -> None:
    """A reused assertion may require no write; never leave its unused permit live."""
    db.info["cuaf_authorized_actions"] = [
        permit for permit in (db.info.get("cuaf_authorized_actions") or [])
        if permit.get("proposal_id") != proposal_id
    ]


def record_caregiver_authored_operation(
    db: Session, *, person_id: str, caregiver_id: str, channel: str,
    intent: str, operation: str, source_text: str,
    payload: dict[str, Any], idempotency_key: str,
    result: dict[str, Any] | None = None,
    context_status: str = "not_required",
    execute_now: bool = True,
) -> dict[str, Any]:
    """Persist the user's explicit module action through the shared CUAF gateway."""
    policy = OPERATION_POLICIES.get(operation)
    if policy is None:
        raise HTTPException(status_code=422, detail="This operation is not registered with CUAF")
    fingerprint = payload_fingerprint(payload)
    existing = db.query(CuafActionProposal).filter(
        CuafActionProposal.person_id == person_id,
        CuafActionProposal.idempotency_key == idempotency_key,
    ).with_for_update().first()
    if existing:
        if existing.operation != operation or existing.payload_sha256 != fingerprint:
            raise HTTPException(status_code=409, detail="The action key is already bound to a different operation")
        authorization = db.query(CuafAuthorization).filter(
            CuafAuthorization.proposal_id == existing.id,
            CuafAuthorization.person_id == person_id,
            CuafAuthorization.caregiver_id == caregiver_id,
            CuafAuthorization.decision == "approved",
        ).order_by(CuafAuthorization.decision_version.desc()).first()
        execution = db.query(CuafExecutionRecord).filter(
            CuafExecutionRecord.proposal_id == existing.id,
            CuafExecutionRecord.person_id == person_id,
        ).order_by(CuafExecutionRecord.created_at.desc()).first()
        if execute_now and existing.status in {"approved", "authorized_by_user_action"} and authorization:
            execution = execute_approved_action(
                db, proposal=existing, authorization=authorization,
                person_id=person_id, caregiver_id=caregiver_id,
                idempotency_key="cuaf-execution:" + idempotency_key,
                handler=lambda approved_payload: _verify_caregiver_authored_result(db, operation=operation, person_id=person_id, caregiver_id=caregiver_id, payload=approved_payload, result=result or {}),
            )
            _discard_unused_assertion_permit(db, existing.id)
        return {"proposal": existing, "authorization": authorization, "execution": execution}

    if not source_text.strip():
        raise HTTPException(status_code=422, detail="A caregiver-authored action statement is required")
    if len(source_text) > 12000:
        raise HTTPException(status_code=413, detail="The caregiver-authored action statement is too large")

    interaction = CuafInteraction(
        person_id=person_id, caregiver_id=caregiver_id, channel=channel,
        source_text=source_text, intent=intent, subject_id=person_id,
        understanding_status="confirmed", context_status=context_status,
        state="understood_confirmed", confirmed_at=utcnow(),
    )
    db.add(interaction)
    db.flush()
    interpretation = CuafInterpretation(
        interaction_id=interaction.id, person_id=person_id, caregiver_id=caregiver_id,
        revision=1,
        interpretation={
            "summary": source_text,
            "original_statement": source_text,
            "source": "caregiver_authored_explicit_module_action",
            "interpretation_mode": "caregiver_authored",
        },
        understanding_status="understood", ambiguity_items=[],
        missing_context=[], conflicts=[],
        origin="caregiver_authored",
    )
    db.add(interpretation)
    db.flush()
    interaction.current_interpretation_id = interpretation.id

    proposal = create_action_proposal(
        db, interaction=interaction, person_id=person_id, caregiver_id=caregiver_id,
        operation=operation, payload=payload, idempotency_key=idempotency_key,
    )
    authorization = None
    if policy["approval"] == "explicit":
        authorization = decide_action(
            db, proposal=proposal, person_id=person_id, caregiver_id=caregiver_id,
            decision="approved", approved_payload_sha256=proposal.payload_sha256,
            reason="Caregiver explicitly approved this module action after its module-specific review.",
        )
    elif policy["approval"] == "user_initiated":
        # create_action_proposal stages the matching user_initiated authorization
        # with autoflush potentially disabled. Flush before querying for it;
        # otherwise valid direct-save actions fail closed with a false 403.
        db.flush()
        authorization = db.query(CuafAuthorization).filter(
            CuafAuthorization.proposal_id == proposal.id,
            CuafAuthorization.person_id == person_id,
            CuafAuthorization.caregiver_id == caregiver_id,
            CuafAuthorization.decision == "approved",
            CuafAuthorization.authorization_source == "user_initiated",
            CuafAuthorization.approved_payload_sha256 == proposal.payload_sha256,
        ).order_by(CuafAuthorization.decision_version.desc()).first()

    execution = None
    if execute_now:
        if authorization is None:
            raise HTTPException(status_code=403, detail="No applicable authorization exists for this operation")
        execution = execute_approved_action(
            db, proposal=proposal, authorization=authorization,
            person_id=person_id, caregiver_id=caregiver_id,
            idempotency_key="cuaf-execution:" + idempotency_key,
            handler=lambda approved_payload: _verify_caregiver_authored_result(db, operation=operation, person_id=person_id, caregiver_id=caregiver_id, payload=approved_payload, result=result or {}),
        )
        _discard_unused_assertion_permit(db, proposal.id)
    audit(
        db, person_id=person_id, caregiver_id=caregiver_id,
        interaction_id=interaction.id, proposal_id=proposal.id,
        event_type="module.operation_governed",
        outcome=execution.status if execution else proposal.status,
        details={"operation": operation, "channel": channel, "payload_sha256": proposal.payload_sha256},
    )
    return {"interaction": interaction, "proposal": proposal, "authorization": authorization, "execution": execution}


def execute_approved_action(
    db: Session, *, proposal: CuafActionProposal, authorization: CuafAuthorization,
    person_id: str, caregiver_id: str, idempotency_key: str,
    handler: Callable[[dict[str, Any]], dict[str, Any]],
) -> CuafExecutionRecord:
    """Execute only a registered server handler; caller owns the DB transaction."""
    # Serialize first-time execution on the proposal row. Locking only a
    # pre-existing receipt is insufficient because concurrent requests can
    # both observe no receipt and invoke the handler before either inserts one.
    locked_proposal = db.query(CuafActionProposal).filter(
        CuafActionProposal.id == proposal.id,
        CuafActionProposal.person_id == person_id,
        CuafActionProposal.caregiver_id == caregiver_id,
    ).populate_existing().with_for_update().first()
    if locked_proposal is None:
        raise HTTPException(status_code=404, detail="Action proposal not found")

    locked_authorization = db.query(CuafAuthorization).filter(
        CuafAuthorization.id == authorization.id,
        CuafAuthorization.proposal_id == locked_proposal.id,
        CuafAuthorization.person_id == person_id,
        CuafAuthorization.caregiver_id == caregiver_id,
    ).populate_existing().with_for_update().first()
    if locked_authorization is None:
        raise HTTPException(status_code=403, detail="Authorization does not belong to this action")

    current_fingerprint = payload_fingerprint(locked_proposal.payload or {})
    if current_fingerprint != locked_proposal.payload_sha256 or current_fingerprint != locked_authorization.approved_payload_sha256:
        raise HTTPException(status_code=409, detail="The approved action has changed")

    # Check the receipt only after the proposal lock: a concurrent retry waits
    # for the first transaction, then returns the committed result.
    existing = db.query(CuafExecutionRecord).filter(
        CuafExecutionRecord.proposal_id == locked_proposal.id,
        CuafExecutionRecord.person_id == person_id,
        CuafExecutionRecord.idempotency_key == idempotency_key,
    ).with_for_update().first()
    if existing:
        if existing.payload_sha256 != current_fingerprint:
            raise HTTPException(status_code=409, detail="Execution key was already used for a different action")
        return existing

    if locked_proposal.status not in {"approved", "authorized_by_user_action"}:
        raise HTTPException(status_code=409, detail="This action is not in an executable state")
    if locked_authorization.decision != "approved":
        raise HTTPException(status_code=403, detail="Explicit approval is required")
    authorization_expires_at = _utc_datetime(locked_authorization.expires_at)
    if authorization_expires_at and authorization_expires_at <= utcnow():
        raise HTTPException(status_code=403, detail="The authorization has expired")
    if locked_authorization.authorization_source == "standing_permission":
        grant = db.query(CuafPermissionGrant).filter(
            CuafPermissionGrant.id == locked_authorization.reason,
            CuafPermissionGrant.person_id == person_id,
            CuafPermissionGrant.caregiver_id == caregiver_id,
        ).with_for_update().first()
        grant_expires_at = _utc_datetime(grant.expires_at) if grant is not None else None
        if grant is None or grant.revoked_at is not None or (grant_expires_at and grant_expires_at <= utcnow()):
            raise HTTPException(status_code=403, detail="The standing permission is no longer active")

    # Never execute stale ORM instances supplied by a caller.
    proposal = locked_proposal
    authorization = locked_authorization
    savepoint = db.begin_nested()
    try:
        result = handler(dict(proposal.payload or {}))
        if not isinstance(result, dict):
            raise TypeError("CUAF operation handlers must return a result object")
        savepoint.commit()
        verified = result.get("verified") is True
        record = CuafExecutionRecord(
            proposal_id=proposal.id, authorization_id=authorization.id,
            person_id=person_id, caregiver_id=caregiver_id,
            idempotency_key=idempotency_key, payload_sha256=current_fingerprint,
            status="verified" if verified else "executed",
            result=result, executed_at=utcnow(),
            verified_at=utcnow() if verified else None,
        )
    except Exception as exc:
        savepoint.rollback()
        logger.error(
            "CUAF handler failed for operation=%s (exception_type=%s)",
            proposal.operation,
            type(exc).__name__,
        )
        record = CuafExecutionRecord(
            proposal_id=proposal.id, authorization_id=authorization.id,
            person_id=person_id, caregiver_id=caregiver_id,
            idempotency_key=idempotency_key, payload_sha256=current_fingerprint,
            status="failed", result={}, failure_code="handler_failed",
        )
    permit_cuaf_governed_insert(db, record)
    db.add(record)
    proposal.status = record.status
    audit(db, person_id=person_id, caregiver_id=caregiver_id,
          interaction_id=proposal.interaction_id, proposal_id=proposal.id,
          event_type="action.execution_completed", outcome=record.status,
          details={"execution_id": record.id, "payload_sha256": current_fingerprint})
    return record
