import hashlib
import json
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from app.core.database import get_db
from app.models.anonymous_session import AnonymousSession
from app.models.reminder import CareReminder
from app.models.action import Action
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.caregiver_access import CaregiverResponsibilityTransfer
from app.models.caregiver_intelligence import CaregiverProfile, CaregiverResponsibility
from app.core.caregiver_enums import ResponsibilityAcceptanceStatus, ResponsibilityStatus
from app.services.caregiver_profile_identity import ensure_caregiver_profile_for_session
from app.models.privacy_delivery import AuditLogEvent
from app.models.notifications import CareNotification, CarePushDelivery
from app.schemas.reminder import CareReminderAssign, CareReminderCancel, CareReminderComplete, CareReminderCreate, CareReminderRead, CareReminderSnooze
from app.services.caregiver_permissions import require_caregiver_permission

router = APIRouter(tags=["care reminders"])


def _cancel_pending_reminder_pushes(db: Session, reminder_id: str) -> None:
    reminder_notification_ids = select(CareNotification.id).where(
        CareNotification.source_event_id == reminder_id,
        CareNotification.category == "reminder_due",
    )
    db.query(CarePushDelivery).filter(
        CarePushDelivery.notification_id.in_(reminder_notification_ids),
        CarePushDelivery.status == "pending",
    ).update(
        {CarePushDelivery.status: "cancelled"},
        synchronize_session=False,
    )


def _session_scope(request: Request, db: Session) -> tuple[str, str]:
    # FastAPI's request.state may not receive mutations made by the outer
    # function middleware. Resolve the bearer token again at the route boundary.
    person_id = getattr(request.state, "scoped_person_id", None)
    caregiver_id = getattr(request.state, "scoped_caregiver_id", None)
    if person_id and caregiver_id:
        _require_active_full_access(db, str(person_id), str(caregiver_id))
        return str(person_id), str(caregiver_id)

    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="A valid SolenOS anonymous session is required")
    token_hash = hashlib.sha256(token.strip().encode("utf-8")).hexdigest()
    session = db.query(AnonymousSession).filter(
        AnonymousSession.token_hash == token_hash,
        AnonymousSession.revoked_at.is_(None),
        AnonymousSession.expires_at > datetime.now(timezone.utc),
    ).first()
    if session is None:
        raise HTTPException(status_code=401, detail="Anonymous session is invalid or expired")
    _require_active_full_access(db, str(session.person_id), str(session.caregiver_id))
    return str(session.person_id), str(session.caregiver_id)


def _require_active_full_access(db: Session, person_id: str, caregiver_id: str) -> None:
    grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id == caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
        CaregiverAccessGrant.access_scope == "full_record",
    ).first()
    if grant is None:
        raise HTTPException(status_code=403, detail="The assigned caregiver does not have active full-record access")

 
def _require_assignable_caregiver(db: Session, person_id: str, caregiver_id: str) -> None:
    """Only assign work to a caregiver who can actually complete it."""
    _require_active_full_access(db, person_id, caregiver_id)
    require_caregiver_permission(
        db, person_id, caregiver_id, "complete_assigned_reminders"
    )
    require_caregiver_permission(
        db, person_id, caregiver_id, "manage_responsibilities"
    )


def _resolve_previous_assignee_notifications(db: Session, reminder_id: str, previous_assignee_id: str) -> None:
    now = datetime.now(timezone.utc)
    db.query(CareNotification).filter(
        CareNotification.source_event_id == reminder_id,
        CareNotification.category == "reminder_due",
        CareNotification.caregiver_id == previous_assignee_id,
        CareNotification.status == "active",
    ).update(
        {
            CareNotification.status: "resolved",
            CareNotification.resolved_at: now,
            CareNotification.resolution_reason: "reminder_reassigned",
        },
        synchronize_session=False,
    )
    _cancel_pending_reminder_pushes(db, reminder_id)


def _reminder_transfer_source(db: Session, person_id: str, owner_id: str | None, reminder: CareReminder):
    # A reminder without an accepted assignee stays explicitly unassigned.
    # The creator is retained only as the proposer identity, never as owner.
    proposer_id = str(owner_id or reminder.created_by_caregiver_id)
    profile = ensure_caregiver_profile_for_session(
        db, person_id=person_id, session_caregiver_id=proposer_id
    )
    unassigned_proposal = owner_id is None
    provenance = (
        f"Unassigned care reminder proposal {reminder.id}; proposer attribution only."
        if unassigned_proposal
        else f"Care reminder {reminder.id}; accepted assignment ownership only, not proof of completion."
    )
    source_status = ResponsibilityStatus.UNASSIGNED if unassigned_proposal else ResponsibilityStatus.ACTIVE
    source_assignment = "unassigned_reminder_proposal" if unassigned_proposal else "care_reminder_delegation"
    source = db.query(CaregiverResponsibility).filter(
        CaregiverResponsibility.person_id == person_id,
        CaregiverResponsibility.caregiver_id == profile.id,
        CaregiverResponsibility.assignment_source == source_assignment,
        CaregiverResponsibility.provenance == provenance,
        CaregiverResponsibility.status == source_status,
    ).with_for_update().first()
    if source is None:
        source = CaregiverResponsibility(
            person_id=person_id, caregiver_id=profile.id, responsibility_type="care_reminder",
            scope=reminder.title + ("\n" + reminder.note if reminder.note else ""),
            effective_start=datetime.now(timezone.utc), status=source_status,
            acceptance_status=(
                ResponsibilityAcceptanceStatus.UNCONFIRMED
                if unassigned_proposal else ResponsibilityAcceptanceStatus.EXPLICIT
            ),
            assignment_source=source_assignment, is_joint=False, provenance=provenance,
        )
        db.add(source)
        db.flush()
    return profile, source


def _reminder_transfer_snapshot(source: CaregiverResponsibility) -> dict:
    fields = ("id", "person_id", "caregiver_id", "responsibility_type", "scope",
        "effective_start", "effective_end", "status", "acceptance_status", "assignment_source",
        "is_joint", "joint_with_caregiver_id", "schedule_pattern", "provenance", "version", "updated_at")
    snapshot = {}
    for field in fields:
        value = getattr(source, field, None)
        enum_value = getattr(value, "value", None)
        snapshot[field] = enum_value if enum_value is not None else value.isoformat() if hasattr(value, "isoformat") else value
    return snapshot


def _create_reminder_transfer(db: Session, *, person_id: str, actor_id: str,
    reminder: CareReminder, target_id: str, reason: str) -> CaregiverResponsibilityTransfer:
    owner_id = str(reminder.assigned_to_caregiver_id) if reminder.assigned_to_caregiver_id else None
    from_profile, source = _reminder_transfer_source(db, person_id, owner_id, reminder)
    target = ensure_caregiver_profile_for_session(
        db, person_id=person_id, session_caregiver_id=target_id
    )
    pending = db.query(CaregiverResponsibilityTransfer).filter(
        CaregiverResponsibilityTransfer.person_id == person_id,
        CaregiverResponsibilityTransfer.related_record_type == "care_reminder",
        CaregiverResponsibilityTransfer.related_record_id == reminder.id,
        CaregiverResponsibilityTransfer.status == "pending",
    ).first()
    if pending is not None:
        raise HTTPException(status_code=409, detail="This reminder already has an assignment awaiting a response.")
    snapshot = _reminder_transfer_snapshot(source)
    fingerprint = hashlib.sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()
    snapshot["related_record_version"] = int(reminder.version or 1)
    transfer = CaregiverResponsibilityTransfer(
        person_id=person_id, source_responsibility_id=source.id,
        from_caregiver_profile_id=from_profile.id, to_caregiver_profile_id=target.id,
        created_by_caregiver_id=actor_id, related_record_type="care_reminder",
        related_record_id=reminder.id, reason=reason, status="pending",
        source_snapshot=snapshot, source_fingerprint=fingerprint,
    )
    db.add(transfer)
    db.flush()
    return transfer


def _reminder_response(db: Session, reminder: CareReminder) -> dict:
    recipient_id = reminder.assigned_to_caregiver_id
    notification_exists = bool(recipient_id) and db.query(CareNotification.id).filter(
        CareNotification.person_id == reminder.person_id,
        CareNotification.caregiver_id == recipient_id,
        CareNotification.source_event_id == reminder.id,
        CareNotification.category == "reminder_due",
        CareNotification.status == "active",
    ).first() is not None
    payload = CareReminderRead.model_validate(reminder).model_dump()
    payload["notification_delivery_status"] = (
        "in_app_notification_created" if notification_exists else "not_created"
    )
    pending_transfer = db.query(CaregiverResponsibilityTransfer).filter(
        CaregiverResponsibilityTransfer.person_id == reminder.person_id,
        CaregiverResponsibilityTransfer.related_record_type == "care_reminder",
        CaregiverResponsibilityTransfer.related_record_id == reminder.id,
        CaregiverResponsibilityTransfer.status == "pending",
    ).order_by(CaregiverResponsibilityTransfer.created_at.desc()).first()
    payload["pending_assignment_transfer_id"] = pending_transfer.id if pending_transfer else None
    assignment_events = db.query(AuditLogEvent).filter(
        AuditLogEvent.person_id == reminder.person_id,
        AuditLogEvent.target_type == "care_reminder",
        AuditLogEvent.target_id == reminder.id,
        AuditLogEvent.action.in_(("care.reminder.assigned", "care.reminder.reassigned")),
    ).order_by(AuditLogEvent.occurred_at.asc(), AuditLogEvent.id.asc()).all()
    payload["assignment_history"] = [{
        "actor_caregiver_id": event.actor_id or "unknown",
        "previous_assignee_caregiver_id": (event.record_metadata or {}).get("previous_assignee_caregiver_id"),
        "assigned_to_caregiver_id": (event.record_metadata or {}).get("assigned_to_caregiver_id"),
        "occurred_at": event.occurred_at,
    } for event in assignment_events]
    lifecycle_events = db.query(AuditLogEvent).filter(
        AuditLogEvent.person_id == reminder.person_id,
        AuditLogEvent.target_type == "care_reminder",
        AuditLogEvent.target_id == reminder.id,
        AuditLogEvent.action.in_((
            "care.reminder.completed",
            "care.reminder.snoozed",
            "care.reminder.cancelled",
        )),
    ).order_by(AuditLogEvent.occurred_at.asc(), AuditLogEvent.id.asc()).all()
    payload["lifecycle_history"] = [{
        "action": event.action,
        "actor_caregiver_id": event.actor_id or "unknown",
        "occurred_at": event.occurred_at,
        "details": event.record_metadata or {},
    } for event in lifecycle_events]
    return payload


def _lifecycle_audit(person_id: str, actor_id: str, reminder_id: str, action: str, details: dict):
    return AuditLogEvent(
        actor_id=actor_id,
        subject_id=person_id,
        person_id=person_id,
        caregiver_id=actor_id,
        action=action,
        target_type="care_reminder",
        target_id=reminder_id,
        occurred_at=datetime.now(timezone.utc),
        outcome="success",
        policy_version="care-reminder-lifecycle-v1",
        record_metadata=details,
    )


def _reminder_idempotency_replay(
    db: Session,
    person_id: str,
    reminder_id: str,
    idempotency_key: str | None,
    action: str,
    fingerprint: str,
    legacy_fingerprint: str | None = None,
) -> bool:
    if not idempotency_key:
        return False
    events = db.query(AuditLogEvent).filter(
        AuditLogEvent.person_id == person_id,
        AuditLogEvent.target_type == "care_reminder",
        AuditLogEvent.target_id == reminder_id,
    ).order_by(AuditLogEvent.occurred_at.desc()).all()
    for event in events:
        metadata = event.record_metadata if isinstance(event.record_metadata, dict) else {}
        if metadata.get("idempotency_key") != idempotency_key:
            continue
        if event.action != action:
            raise HTTPException(status_code=409, detail="This idempotency key was already used for a different reminder action.")
        saved_fingerprint = metadata.get("request_fingerprint")
        if saved_fingerprint is not None:
            if saved_fingerprint != fingerprint:
                raise HTTPException(status_code=409, detail="This idempotency key was already used for a different reminder action.")
        elif legacy_fingerprint is None or metadata.get("snooze_fingerprint") != legacy_fingerprint:
            raise HTTPException(status_code=409, detail="This idempotency key was already used for a different reminder action.")
        return True
    return False


def _reminder_request_fingerprint(action: str, values: dict) -> str:
    canonical = json.dumps({"action": action, **values}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _assignment_audit(
    person_id: str,
    actor_id: str,
    reminder_id: str,
    previous_id: str | None,
    next_id: str,
    idempotency_key: str | None = None,
    request_fingerprint: str | None = None,
):
    return AuditLogEvent(
        actor_id=actor_id,
        subject_id=person_id,
        person_id=person_id,
        caregiver_id=actor_id,
        action="care.reminder.assigned" if previous_id is None else "care.reminder.reassigned",
        target_type="care_reminder",
        target_id=reminder_id,
        occurred_at=datetime.now(timezone.utc),
        outcome="success",
        policy_version="care-reminder-assignment-v1",
        record_metadata={
            "previous_assignee_caregiver_id": previous_id,
            "assigned_to_caregiver_id": next_id,
            "idempotency_key": idempotency_key,
            "request_fingerprint": request_fingerprint,
        },
    )


def _commit_reminder_update(db: Session) -> None:
    try:
        db.commit()
    except StaleDataError:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="This reminder changed concurrently. Refresh before trying again.",
        )


@router.post("/reminders", response_model=CareReminderRead, status_code=201)
def create_reminder(payload: CareReminderCreate, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _session_scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_reminders")
    if payload.person_id != person_id:
        raise HTTPException(status_code=403, detail="This session is not authorised for that care record")
    if payload.due_at.tzinfo is None or payload.due_at.utcoffset() is None:
        raise HTTPException(status_code=422, detail="due_at must include a timezone offset")
    title = payload.title.strip()
    if not title:
        raise HTTPException(status_code=422, detail="Reminder title cannot be blank")

    requested_assignee_id = payload.assigned_to_caregiver_id
    if requested_assignee_id and requested_assignee_id != caregiver_id:
        _require_assignable_caregiver(db, person_id, requested_assignee_id)
    initial_owner_id = caregiver_id if requested_assignee_id == caregiver_id else None
    reminder = CareReminder(
        person_id=person_id,
        created_by_caregiver_id=caregiver_id,
        assigned_to_caregiver_id=initial_owner_id,
        title=title,
        note=payload.note.strip() if payload.note and payload.note.strip() else None,
        due_at=payload.due_at.astimezone(timezone.utc),
        status="open",
    )
    db.add(reminder)
    db.flush()
    if initial_owner_id:
        db.add(_assignment_audit(person_id, caregiver_id, reminder.id, None, initial_owner_id))
    else:
        db.add(AuditLogEvent(
            actor_id=caregiver_id, subject_id=person_id, person_id=person_id, caregiver_id=caregiver_id,
            action="care.reminder.created_unassigned", target_type="care_reminder", target_id=reminder.id,
            occurred_at=datetime.now(timezone.utc), outcome="success",
            policy_version="care-reminder-ownership-v1",
            record_metadata={"ownership_status": "unassigned"},
        ))
    if requested_assignee_id and requested_assignee_id != caregiver_id:
        transfer = _create_reminder_transfer(
            db, person_id=person_id, actor_id=caregiver_id, reminder=reminder,
            target_id=requested_assignee_id,
            reason="Unassigned reminder proposed to a caregiver; explicit acceptance is required before ownership begins.",
        )
        db.add(AuditLogEvent(
            actor_id=caregiver_id, subject_id=person_id, person_id=person_id, caregiver_id=caregiver_id,
            action="care.reminder.assignment_requested", target_type="care_reminder", target_id=reminder.id,
            occurred_at=datetime.now(timezone.utc), outcome="success",
            policy_version="care-reminder-assignment-acceptance-v1",
            record_metadata={"transfer_id": transfer.id, "proposed_assignee_id": requested_assignee_id, "previous_owner_id": None},
        ))
    _commit_reminder_update(db)
    db.refresh(reminder)
    return _reminder_response(db, reminder)


@router.patch("/reminders/{reminder_id}/assignment", response_model=CareReminderRead)
def reassign_reminder(
    reminder_id: str,
    payload: CareReminderAssign,
    request: Request,
    db: Session = Depends(get_db),
):
    person_id, actor_id = _session_scope(request, db)
    require_caregiver_permission(db, person_id, actor_id, "manage_reminders")
    reminder = db.query(CareReminder).filter(
        CareReminder.id == reminder_id,
        CareReminder.person_id == person_id,
    ).with_for_update().first()
    if reminder is None:
        raise HTTPException(status_code=404, detail="Reminder not found")
    if reminder.status != "open":
        raise HTTPException(status_code=409, detail="Only an open reminder can be reassigned")
    fingerprint = _reminder_request_fingerprint("reassign", {
        "assigned_to_caregiver_id": payload.assigned_to_caregiver_id,
        "expected_version": payload.expected_version,
    })
    if _reminder_idempotency_replay(
        db, person_id, reminder.id, payload.idempotency_key,
        "care.reminder.assignment_requested", fingerprint,
    ):
        db.refresh(reminder)
        return _reminder_response(db, reminder)
    if reminder.version != payload.expected_version:
        raise HTTPException(status_code=409, detail="This reminder changed since it was loaded. Refresh before reassigning.")
    _require_assignable_caregiver(db, person_id, payload.assigned_to_caregiver_id)
    previous_id = reminder.assigned_to_caregiver_id
    if previous_id == payload.assigned_to_caregiver_id:
        return _reminder_response(db, reminder)
    if previous_id is None and payload.assigned_to_caregiver_id == actor_id:
        if reminder.action_id:
            linked_action = db.query(Action).filter(
                Action.id == reminder.action_id,
                Action.person_id == person_id,
            ).with_for_update().first()
            if linked_action is None or linked_action.status in {"completed", "cancelled"}:
                raise HTTPException(status_code=409, detail="The linked care action is no longer active.")
            if linked_action.responsible_caregiver_id is not None:
                raise HTTPException(status_code=409, detail="The linked action already has an owner. Review it before assigning this reminder.")
            linked_action.responsible_caregiver_id = actor_id
            db.add(AuditLogEvent(
                actor_id=actor_id, subject_id=person_id, person_id=person_id, caregiver_id=actor_id,
                action="care.action.responsibility_assigned", target_type="registered_action",
                target_id=linked_action.id, occurred_at=datetime.now(timezone.utc),
                outcome="success", policy_version="registered-action-responsibility-v1",
                record_metadata={"previous_responsible_caregiver_id": None, "responsible_caregiver_id": actor_id, "linked_reminder_id": reminder.id},
            ))
        reminder.assigned_to_caregiver_id = actor_id
        reminder.delivery_generation = (reminder.delivery_generation or 0) + 1
        reminder.notification_deferred_until = None
        db.add(_assignment_audit(person_id, actor_id, reminder.id, None, actor_id))
        _commit_reminder_update(db)
        db.refresh(reminder)
        return _reminder_response(db, reminder)
    transfer = _create_reminder_transfer(
        db, person_id=person_id, actor_id=actor_id, reminder=reminder,
        target_id=payload.assigned_to_caregiver_id,
        reason="Reminder reassignment proposed; the receiving caregiver must accept before ownership changes.",
    )
    db.add(AuditLogEvent(
        actor_id=actor_id, subject_id=person_id, person_id=person_id, caregiver_id=actor_id,
        action="care.reminder.assignment_requested", target_type="care_reminder", target_id=reminder.id,
        occurred_at=datetime.now(timezone.utc), outcome="success",
        policy_version="care-reminder-assignment-acceptance-v1",
        record_metadata={
            "transfer_id": transfer.id,
            "previous_assignee_caregiver_id": previous_id,
            "proposed_assignee_caregiver_id": payload.assigned_to_caregiver_id,
            "idempotency_key": payload.idempotency_key,
            "request_fingerprint": fingerprint,
        },
    ))
    _commit_reminder_update(db)
    db.refresh(reminder)
    return _reminder_response(db, reminder)


@router.get("/reminders/{person_id}", response_model=list[CareReminderRead])
def list_reminders(
    person_id: str,
    request: Request,
    status: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
):
    scoped_person_id, scoped_caregiver_id = _session_scope(request, db)
    if person_id != scoped_person_id:
        raise HTTPException(status_code=403, detail="This session is not authorised for that care record")
    require_caregiver_permission(db, scoped_person_id, scoped_caregiver_id, "view_lcr")
    if status and status not in {"open", "completed", "cancelled"}:
        raise HTTPException(status_code=400, detail="Invalid reminder status")
    query = db.query(CareReminder).filter(CareReminder.person_id == scoped_person_id)
    if status:
        query = query.filter(CareReminder.status == status)
    reminders = query.order_by(CareReminder.due_at.asc(), CareReminder.created_at.asc()).all()
    return [_reminder_response(db, reminder) for reminder in reminders]


@router.patch("/reminders/{reminder_id}/complete", response_model=CareReminderRead)
def complete_reminder(
    reminder_id: str,
    payload: CareReminderComplete,
    request: Request,
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _session_scope(request, db)
    reminder = (
        db.query(CareReminder)
        .filter(CareReminder.id == reminder_id, CareReminder.person_id == person_id)
        .with_for_update()
        .first()
    )
    if reminder is None:
        raise HTTPException(status_code=404, detail="Reminder not found")
    if reminder.status == "open" and reminder.assigned_to_caregiver_id is None:
        raise HTTPException(
            status_code=409,
            detail="This reminder has no accepted owner. Assign it to a caregiver and wait for explicit acceptance before completing it.",
        )
    permission = "complete_assigned_reminders" if reminder.assigned_to_caregiver_id == caregiver_id else "manage_reminders"
    require_caregiver_permission(db, person_id, caregiver_id, permission)
    fingerprint = _reminder_request_fingerprint("complete", {
        "completion_note": payload.completion_note.strip() if payload.completion_note else None,
        "expected_version": payload.expected_version,
    })
    if _reminder_idempotency_replay(db, person_id, reminder.id, payload.idempotency_key, "care.reminder.completed", fingerprint):
        db.refresh(reminder)
        return _reminder_response(db, reminder)
    if payload.expected_version is not None and reminder.version != payload.expected_version:
        raise HTTPException(status_code=409, detail="This reminder changed since it was loaded. Refresh before completing it.")
    if reminder.status == "cancelled":
        raise HTTPException(status_code=409, detail="A cancelled reminder cannot be completed")
    if reminder.status == "open":
        reminder.status = "completed"
        _cancel_pending_reminder_pushes(db, reminder.id)
        reminder.completed_at = datetime.now(timezone.utc)
        reminder.completed_by_caregiver_id = caregiver_id
        db.add(_lifecycle_audit(
            person_id, caregiver_id, reminder.id, "care.reminder.completed",
            {
                "previous_status": "open",
                "new_status": "completed",
                "idempotency_key": payload.idempotency_key,
                "request_fingerprint": fingerprint,
            },
        ))
    if payload.completion_note is not None:
        reminder.completion_note = payload.completion_note.strip() or None
    _commit_reminder_update(db)
    db.refresh(reminder)
    return _reminder_response(db, reminder)


@router.patch("/reminders/{reminder_id}/snooze", response_model=CareReminderRead)
def snooze_reminder(
    reminder_id: str,
    payload: CareReminderSnooze,
    request: Request,
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _session_scope(request, db)
    reminder = (
        db.query(CareReminder)
        .filter(CareReminder.id == reminder_id, CareReminder.person_id == person_id)
        .with_for_update()
        .first()
    )
    if reminder is None:
        raise HTTPException(status_code=404, detail="Reminder not found")
    permission = "complete_assigned_reminders" if (reminder.assigned_to_caregiver_id or reminder.created_by_caregiver_id) == caregiver_id else "manage_reminders"
    require_caregiver_permission(db, person_id, caregiver_id, permission)
    if payload.snooze_until.tzinfo is None or payload.snooze_until.utcoffset() is None:
        raise HTTPException(status_code=422, detail="snooze_until must include a timezone offset")
    snooze_until = payload.snooze_until.astimezone(timezone.utc)
    snooze_fingerprint = _reminder_request_fingerprint("snooze", {
        "snooze_until": snooze_until.isoformat(),
        "expected_version": payload.expected_version,
    })
    legacy_snooze_fingerprint = (
        hashlib.sha256(f"{reminder.id}:{snooze_until.isoformat()}".encode("utf-8")).hexdigest()
        if payload.expected_version is None else None
    )
    if _reminder_idempotency_replay(
        db, person_id, reminder.id, payload.idempotency_key,
        "care.reminder.snoozed", snooze_fingerprint, legacy_snooze_fingerprint,
    ):
        db.refresh(reminder)
        return _reminder_response(db, reminder)
    if payload.expected_version is not None and reminder.version != payload.expected_version:
        raise HTTPException(status_code=409, detail="This reminder changed since it was loaded. Refresh before deferring it.")
    if reminder.status != "open":
        raise HTTPException(status_code=409, detail="Only an open reminder can be snoozed")
    now = datetime.now(timezone.utc)
    if snooze_until <= now:
        raise HTTPException(status_code=422, detail="Choose a future snooze time")
    from datetime import timedelta
    if snooze_until > now + timedelta(days=30):
        raise HTTPException(status_code=422, detail="Snooze time cannot be more than 30 days away")
    previous_due_at = reminder.due_at
    _cancel_pending_reminder_pushes(db, reminder.id)
    reminder.due_at = snooze_until
    reminder.notification_deferred_until = None
    reminder.snoozed_at = now
    reminder.snoozed_by_caregiver_id = caregiver_id
    reminder.snooze_count = (reminder.snooze_count or 0) + 1
    reminder.delivery_generation = (reminder.delivery_generation or 0) + 1
    db.add(_lifecycle_audit(
        person_id, caregiver_id, reminder.id, "care.reminder.snoozed",
        {
            "previous_due_at": previous_due_at.isoformat() if previous_due_at else None,
            "new_due_at": snooze_until.isoformat(),
            "snooze_count": reminder.snooze_count,
            "idempotency_key": payload.idempotency_key,
            "snooze_fingerprint": snooze_fingerprint,
            "request_fingerprint": snooze_fingerprint,
        },
    ))
    _commit_reminder_update(db)
    db.refresh(reminder)
    return _reminder_response(db, reminder)


@router.patch("/reminders/{reminder_id}/cancel", response_model=CareReminderRead)
def cancel_reminder(
    reminder_id: str,
    request: Request,
    payload: CareReminderCancel | None = None,
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _session_scope(request, db)
    payload = payload or CareReminderCancel()
    reminder = (
        db.query(CareReminder)
        .filter(CareReminder.id == reminder_id, CareReminder.person_id == person_id)
        .with_for_update()
        .first()
    )
    if reminder is None:
        raise HTTPException(status_code=404, detail="Reminder not found")
    require_caregiver_permission(db, person_id, caregiver_id, "manage_reminders")
    fingerprint = _reminder_request_fingerprint("cancel", {
        "reason": payload.reason.strip() if payload.reason else None,
        "expected_version": payload.expected_version,
    })
    if _reminder_idempotency_replay(db, person_id, reminder.id, payload.idempotency_key, "care.reminder.cancelled", fingerprint):
        db.refresh(reminder)
        return _reminder_response(db, reminder)
    if payload.expected_version is not None and reminder.version != payload.expected_version:
        raise HTTPException(status_code=409, detail="This reminder changed since it was loaded. Refresh before withdrawing it.")
    if reminder.status == "completed":
        raise HTTPException(status_code=409, detail="A completed reminder cannot be cancelled")
    if reminder.status == "open":
        _cancel_pending_reminder_pushes(db, reminder.id)
        reminder.status = "cancelled"
        reminder.cancelled_at = datetime.now(timezone.utc)
        reminder.cancelled_by_caregiver_id = caregiver_id
        db.add(_lifecycle_audit(
            person_id, caregiver_id, reminder.id, "care.reminder.cancelled",
            {
                "previous_status": "open",
                "new_status": "cancelled",
                "reason": payload.reason.strip() if payload.reason else None,
                "idempotency_key": payload.idempotency_key,
                "request_fingerprint": fingerprint,
            },
        ))
    _commit_reminder_update(db)
    db.refresh(reminder)
    return _reminder_response(db, reminder)
