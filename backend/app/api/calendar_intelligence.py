"""Google Calendar ingestion and caregiver-governed care coordination.

External events remain encrypted external evidence. This module never writes an
LCR assertion. A caregiver may explicitly confirm an interpretation and link an
event to an already-existing SolenOS appointment.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from sqlalchemy import case, text

from app.core.database import get_db
from app.models.calendar_intelligence import (
    CalendarSyncState, ExternalCalendarEvent, ExternalCalendarEventVersion,
)
from app.models.plugins import PluginConnection
from app.models.cuaf import CuafAuditEvent
from app.models.time_location import Appointment
from app.services.cuaf import CUAF_POLICY_VERSION, record_caregiver_authored_operation
from app.services.care_continuity_execution import (
    has_unresolved_care_dependency_reassessment,
    unresolved_care_dependency_ids,
)
from app.api.plugins import require_google_calendar_enabled
from app.api.plugins import (
    GOOGLE_API, INTEGRATION, _connection, _dec, _enc, _identity, _require_calendar_grant, _rotate_ciphertext, _token,
)

router = APIRouter(prefix="/calendar-intelligence", tags=["calendar intelligence"], dependencies=[Depends(require_google_calendar_enabled)])
_CATEGORIES = {
    "medical_appointment", "medication_related", "therapy", "daily_care",
    "caregiver_coordination", "administrative", "personal", "unknown",
}
_CARE_CATEGORIES = _CATEGORIES - {"personal", "unknown"}
_CARE_TERMS = {
    "medical_appointment": (
        "doctor", "physician", "hospital", "clinic", "neurolog", "cardiolog",
        "dentist", "m
…[1 chars truncated — re-run with head/grep/tail for full output]…
s None:
        raise HTTPException(404, "The care appointment was not found.")
    if has_unresolved_care_dependency_reassessment(
        db, person_id=person, dependent_type="appointment", dependent_id=str(appointment.id),
    ):
        raise HTTPException(
            409,
            "This appointment is temporarily unavailable while corrected care information is reviewed.",
        )
    rows = db.query(ExternalCalendarEvent).filter_by(
        person_id=person, caregiver_id=caregiver, integration=INTEGRATION,
        appointment_id=appointment_id,
    ).order_by(ExternalCalendarEvent.start_at.asc().nullslast()).all()
    items = []
    for row in rows:
        try:
            _require_calendar_grant(db, person, caregiver, row.calendar_id)
            normalized = json.loads(_dec(row.normalized_ciphertext))
        except HTTPException as exc:
            if exc.status_code in (403, 404):
                continue
            raise
        except (ValueError, TypeError):
            continue
        sync_state = db.query(CalendarSyncState).filter_by(
            person_id=person, caregiver_id=caregiver, integration=INTEGRATION,
            calendar_id=row.calendar_id,
        ).first()
        event_start = row.start_at
        schedule_mismatch = False
        if appointment.scheduled_date is not None:
            start_payload = normalized.get("start") if isinstance(normalized.get("start"), dict) else {}
            all_day_date = start_payload.get("date")
            if all_day_date:
                schedule_mismatch = appointment.scheduled_date.isoformat() != all_day_date
            elif event_start is not None:
                source_zone_name = row.event_timezone
                try:
                    source_zone = ZoneInfo(source_zone_name) if source_zone_name else timezone.utc
                except (ZoneInfoNotFoundError, ValueError):
                    source_zone = timezone.utc
                schedule_mismatch = appointment.scheduled_date != event_start.astimezone(source_zone).date()
        elif appointment.scheduled_at and event_start:
            schedule_mismatch = abs((event_start - appointment.scheduled_at).total_seconds()) > 900
        elif appointment.scheduled_at and isinstance(normalized.get("start"), dict):
            all_day_date = normalized["start"].get("date")
            if all_day_date:
                schedule_mismatch = appointment.scheduled_at.date().isoformat() != all_day_date
        items.append({
            "id": row.id,
            "title": normalized.get("title", "Calendar event"),
            "start": normalized.get("start", {}),
            "end": normalized.get("end", {}),
            "timezone": row.event_timezone,
            "location": normalized.get("location", ""),
            "classification": row.caregiver_confirmed_category or row.classification,
            "understanding_status": row.understanding_status,
            "caregiver_note": _safe_decrypt_optional(row.caregiver_note_ciphertext),
            "status": row.event_status,
            "is_removed": row.deleted_at is not None or row.event_status == "cancelled",
            "removed_at": row.deleted_at.isoformat() if row.deleted_at else None,
            "source": "Google Calendar",
            "verification": "external_unverified",
            "schedule_mismatch": schedule_mismatch,
            "last_successful_sync_at": sync_state.last_success_at.isoformat() if sync_state and sync_state.last_success_at else None,
            "sync_status": sync_state.sync_status if sync_state else "unknown",
        })
    return {"events": items, "lcr_assertions_created": 0}


@router.get("/events/{event_id}/history")
def calendar_event_history(event_id: str, request: Request, db: Session = Depends(get_db)):
    person, caregiver = _identity(request, db)
    row = db.query(ExternalCalendarEvent).filter_by(
        id=event_id, person_id=person, caregiver_id=caregiver,
    ).first()
    if row is None:
        raise HTTPException(404, "Calendar event not found.")
    _require_calendar_grant(db, person, caregiver, row.calendar_id)
    versions = db.query(ExternalCalendarEventVersion).filter_by(
        event_id=row.id, person_id=person, caregiver_id=caregiver,
    ).order_by(ExternalCalendarEventVersion.version_number.asc()).limit(100).all()
    history = []
    for version in versions:
        try:
            source = json.loads(_dec(version.source_payload_ciphertext))
            normalized = _normalize(source)
        except (ValueError, TypeError):
            continue
        history.append({
            "version": version.version_number,
            "recorded_at": version.recorded_at.isoformat() if version.recorded_at else None,
            "title": normalized.get("title", "Calendar event"),
            "start": normalized.get("start", {}),
            "end": normalized.get("end", {}),
            "timezone": normalized.get("timezone"),
            "location": normalized.get("location", ""),
            "status": normalized.get("status", "unknown"),
            "verification": "external_unverified",
        })
    return {"versions": history, "history_complete": len(versions) < 100}


@router.post("/events/{event_id}/understanding")
def confirm_event_understanding(event_id: str, payload: UnderstandingInput, request: Request, db: Session = Depends(get_db)):
    person, caregiver = _identity(request, db)
    if payload.category not in _CATEGORIES:
        raise HTTPException(422, "Choose a supported event category.")
    if payload.decision in ("confirm", "correct") and payload.category == "unknown":
        raise HTTPException(422, "Choose a clear category or leave the event unconfirmed.")
    row = db.query(ExternalCalendarEvent).filter_by(id=event_id, person_id=person, caregiver_id=caregiver).with_for_update().first()
    if row is None:
        raise HTTPException(404, "Calendar event not found.")
    if row.deleted_at is not None:
        raise HTTPException(409, "This calendar event was cancelled or removed.")
    now = datetime.now(timezone.utc)
    if payload.decision == "reject":
        row.understanding_status = "rejected"
        row.caregiver_confirmed_category = None
    elif payload.decision == "not_care_related":
        row.classification = "personal"
        row.caregiver_confirmed_category = "personal"
        row.understanding_status = "confirmed"
    else:
        row.classification = payload.category
        row.caregiver_confirmed_category = payload.category
        row.understanding_status = "corrected" if payload.decision == "correct" else "confirmed"
    row.understood_at = now
    row.understood_by_caregiver_id = caregiver
    row.caregiver_note_ciphertext = _enc(payload.correction_note.strip()) if payload.correction_note and payload.correction_note.strip() else None
    db.add(row)
    cuaf_payload = {
        "event_id": row.id,
        "source_hash": row.source_hash,
        "decision": payload.decision,
        "category": row.caregiver_confirmed_category,
        "understanding_status": row.understanding_status,
        "correction_note_sha256": hashlib.sha256(payload.correction_note.strip().encode("utf-8")).hexdigest()
            if payload.correction_note and payload.correction_note.strip() else None,
    }
    action_fingerprint = hashlib.sha256(json.dumps(cuaf_payload, sort_keys=True).encode()).hexdigest()[:24]
    record_caregiver_authored_operation(
        db,
        person_id=person,
        caregiver_id=caregiver,
        channel="connected_apps",
        intent="confirm_or_correct_understanding_of_external_calendar_event",
        operation="calendar.event.understand",
        source_text="I confirmed or corrected my understanding of this external calendar event.",
        payload=cuaf_payload,
        idempotency_key=f"cal-understand:{row.id}:{action_fingerprint}",
        result={"event_id": row.id},
    )
    _audit(db, person, caregiver, "plugin.calendar.understanding", "recorded", {
        "event_id": row.id, "decision": payload.decision,
        "category": row.caregiver_confirmed_category, "correction_note_present": bool(payload.correction_note),
        "source": "caregiver",
    })
    db.commit()
    return {"recorded": True, "understanding_status": row.understanding_status,
            "classification": row.classification, "lcr_changed": False}


@router.post("/events/{event_id}/create-appointment", status_code=201)
def create_appointment_from_calendar_event(event_id: str, request: Request, db: Session = Depends(get_db)):
    """Create an appointment only after caregiver-confirmed understanding and an explicit write action."""
    person, caregiver = _identity(request, db, "correct_records")
    row = db.query(ExternalCalendarEvent).filter_by(
        id=event_id, person_id=person, caregiver_id=caregiver,
    ).with_for_update().first()
    if row is None:
        raise HTTPException(404, "Calendar event not found.")
    if row.deleted_at is not None or row.event_status == "cancelled":
        raise HTTPException(409, "This calendar event was cancelled or removed.")
    if row.understanding_status not in ("confirmed", "corrected") or row.classification not in _CARE_CATEGORIES:
        raise HTTPException(409, "Confirm that this event is about care before adding it as an appointment.")
    _require_calendar_grant(db, person, caregiver, row.calendar_id)
    if row.appointment_id:
        raise HTTPException(409, "This calendar event is already linked to a SolenOS appointment.")
    try:
        normalized = json.loads(_dec(row.normalized_ciphertext))
    except (ValueError, TypeError):
        raise HTTPException(503, "The saved calendar event details could not be opened securely.") from None
    start_payload = normalized.get("start") if isinstance(normalized.get("start"), dict) else {}
    all_day_date = start_payload.get("date")
    appointment_date = None
    if all_day_date:
        try:
            appointment_date = date.fromisoformat(str(all_day_date))
        except ValueError:
            raise HTTPException(422, "The calendar's all-day date is invalid. Add the appointment manually.") from None
    elif row.start_at is None:
        raise HTTPException(422, "This event has no specific start time or all-day date. Add the appointment manually.")
    if row.event_timezone:
        if "/" not in row.event_timezone and row.event_timezone not in {"UTC", "Etc/UTC", "Etc/GMT"}:
            raise HTTPException(422, "The calendar event time zone is ambiguous. Add the appointment manually and choose an IANA time zone.")
        try:
            ZoneInfo(row.event_timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise HTTPException(422, "The calendar event time zone is invalid. Add the appointment manually and choose an IANA time zone.") from None
    if row.start_at is not None and appointment_date is None and not row.event_timezone:
        raise HTTPException(422, "This event has no verified IANA time zone. Add the appointment manually and choose the clinic's time zone.")
    now = datetime.now(timezone.utc)
    if appointment_date is not None:
        date_zone = ZoneInfo(row.event_timezone) if row.event_timezone else timezone.utc
        if appointment_date < now.astimezone(date_zone).date():
            raise HTTPException(409, "This all-day calendar event is in the past. Link it to an existing appointment or add it manually; SolenOS will not assume the visit took place.")
    elif (row.end_at or row.start_at) < now:
        raise HTTPException(409, "This calendar event is in the past. Link it to an existing appointment or add it manually; SolenOS will not assume the visit took place.")
    title = str(normalized.get("title") or "Care appointment").strip()[:255] or "Care appointment"
    location = str(normalized.get("location") or "").strip()[:500] or None
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("""
            SELECT
                set_config('app.current_caregiver_id', :caregiver_id, true),
                set_config('app.current_session_id', :session_id, true),
                set_config('app.current_actor_type', 'caregiver', true),
                set_config('app.audit_source_type', 'connected_calendar', true),
                set_config('app.audit_source_id', :source_id, true),
                set_config('app.audit_reason', 'caregiver_added_confirmed_calendar_event', true)
        """), {
            "caregiver_id": caregiver,
            "session_id": str(getattr(request.state, "anonymous_session_id", "") or ""),
            "source_id": str(row.id),
        })
    appointment = Appointment(
        person_id=person,
        title=title,
        scheduled_at=row.start_at if appointment_date is None else None,
        scheduled_date=appointment_date,
        time_precision="exact" if appointment_date is None else "date_only",
        scheduled_at_timezone=row.event_timezone,
        location=location,
        status="scheduled",
        time_provenance="google_calendar_external_unverified",
        location_provenance="google_calendar_external_unverified" if location else None,
        preparation_notes="Created from a caregiver-confirmed Google Calendar event. Calendar details remain externally supplied and unverified.",
        evidence_ids=[],
        created_by_caregiver_id=caregiver,
    )
    db.add(appointment)
    db.flush()
    row.appointment_id = appointment.id
    db.add(row)
    record_caregiver_authored_operation(
        db,
        person_id=person,
        caregiver_id=caregiver,
        channel="connected_apps",
        intent="add_caregiver_confirmed_calendar_event_as_care_appointment",
        operation="appointment.create",
        source_text="I chose to add this caregiver-confirmed calendar event as a care appointment.",
        payload={
            "appointment_id": appointment.id,
            "title": title,
            "scheduled_at": appointment.scheduled_at.isoformat() if appointment.scheduled_at else None,
            "scheduled_date": appointment.scheduled_date.isoformat() if appointment.scheduled_date else None,
            "time_precision": appointment.time_precision,
            "scheduled_at_timezone": row.event_timezone,
            "location": location,
            "status": "scheduled",
            "time_provenance": "google_calendar_external_unverified",
            "location_provenance": "google_calendar_external_unverified" if location else None,
            "preparation_notes": appointment.preparation_notes,
            "evidence_ids": [],
            "created_by_caregiver_id": caregiver,
        },
        idempotency_key=f"cal-appt-create:{row.id}:{row.source_hash[:32]}",
        result={"appointment_id": appointment.id},
    )
    _audit(db, person, caregiver, "plugin.calendar.appointment_created", "success", {
        "event_id": row.id, "appointment_id": appointment.id,
        "classification": row.caregiver_confirmed_category or row.classification,
        "authorization": "caregiver_initiated_explicit_action",
        "lcr_assertions_created": 0,
    })
    db.commit()
    return {
        "created": True, "appointment_id": appointment.id, "title": appointment.title,
        "scheduled_at": appointment.scheduled_at.isoformat() if appointment.scheduled_at else None,
        "scheduled_date": appointment.scheduled_date.isoformat() if appointment.scheduled_date else None,
        "time_precision": appointment.time_precision,
        "scheduled_at_timezone": appointment.scheduled_at_timezone,
        "lcr_assertions_created": 0,
    }


@router.post("/events/{event_id}/link-appointment")
def link_event_to_appointment(event_id: str, payload: AppointmentLinkInput, request: Request, db: Session = Depends(get_db)):
    person, caregiver = _identity(request, db, "correct_records")
    row = db.query(ExternalCalendarEvent).filter_by(id=event_id, person_id=person, caregiver_id=caregiver).with_for_update().first()
    if row is None:
        raise HTTPException(404, "Calendar event not found.")
    if row.deleted_at is not None or row.understanding_status not in ("confirmed", "corrected"):
        raise HTTPException(409, "Confirm what this event represents before linking it to a care appointment.")
    _require_calendar_grant(db, person, caregiver, row.calendar_id)
    if row.classification not in _CARE_CATEGORIES:
        raise HTTPException(422, "Only a caregiver-confirmed care-related event can be linked.")
    appointment = db.query(Appointment).filter_by(id=payload.appointment_id, person_id=person).with_for_update().first()
    if appointment is None:
        raise HTTPException(404, "The selected care appointment was not found.")
    if has_unresolved_care_dependency_reassessment(
        db, person_id=person, dependent_type="appointment", dependent_id=str(appointment.id),
    ):
        raise HTTPException(
            409,
            "This appointment is temporarily unavailable while corrected care information is reviewed.",
        )
    row.appointment_id = appointment.id
    db.add(row)
    record_caregiver_authored_operation(
        db,
        person_id=person,
        caregiver_id=caregiver,
        channel="connected_apps",
        intent="link_caregiver_confirmed_calendar_event_to_existing_appointment",
        operation="calendar.event.link",
        source_text="I chose to link this caregiver-confirmed calendar event to an existing care appointment.",
        payload={"event_id": row.id, "appointment_id": appointment.id, "source_hash": row.source_hash},
        idempotency_key=f"cal-event-link:{row.id}:{row.source_hash[:32]}",
        result={"event_id": row.id},
    )
    _audit(db, person, caregiver, "plugin.calendar.appointment_linked", "success", {
        "event_id": row.id, "appointment_id": appointment.id, "authorization": "caregiver_initiated",
    })
    db.commit()
    return {"linked": True, "appointment_id": appointment.id, "lcr_assertions_created": 0}
