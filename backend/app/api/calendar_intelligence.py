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
        "dentist", "medical", "specialist", "dr.", "gp appointment",
        "primary care", "urgent care", "outpatient", "oncolog", "ophthalmolog",
        "podiatrist", "urolog", "dermatolog", "geriatric", "psychiat",
    ),
    "medication_related": (
        "pharmacy", "prescription", "medication", "medicine", "drug review",
        "med review", "medication review", "refill", "injection clinic",
    ),
    "therapy": (
        "physiotherap", "occupational therap", "speech therap", "physical therap",
        "therapy session", "counseling session", "counselling session",
    ),
    "daily_care": (
        "home care", "care visit", "caregiver visit", "personal care",
        "bathing assistance", "respite care", "home health", "home aide",
        "meal assistance", "mobility assistance",
    ),
    "caregiver_coordination": (
        "care team", "family care", "care meeting", "caregiver meeting",
        "care coordination", "family meeting about care",
    ),
    "administrative": (
        "insurance", "benefits", "medicaid", "medicare", "care paperwork",
        "care assessment", "long-term care assessment", "long term care assessment",
    ),
}
_PERSONAL_TERMS = (
    "birthday", "shopping", "groceries", "vacation", "dinner with",
    "social event", "movie night", "personal appointment", "haircut",
    "holiday party", "coffee with",
)


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def _classify(normalized: dict) -> dict:
    """Conservative lexical classification; it proposes, never establishes care relevance."""
    import re

    fields = (
        ("title", str(normalized.get("title") or "").casefold()),
        ("description", str(normalized.get("description") or "").casefold()),
        ("location", str(normalized.get("location") or "").casefold()),
    )
    matches = []
    non_care_title_phrases = ("doctor who", "dr who")
    title_is_known_non_care_reference = any(
        phrase in fields[0][1] for phrase in non_care_title_phrases
    )
    for category, terms in _CARE_TERMS.items():
        for field_name, value in fields:
            if field_name == "title" and title_is_known_non_care_reference:
                continue
            for term in terms:
                # Prefix terms intentionally match clinical specialties (e.g. neurologist).
                pattern = re.escape(term) + (r"[a-z]*" if term.endswith(("log", "therap", "iat")) else r"")
                if re.search(r"(?<![a-z0-9])" + pattern + r"(?![a-z0-9])", value):
                    matches.append({
                        "category": category,
                        "field": field_name,
                        "matched_term": term,
                        "evidence_type": "keyword_match",
                    })
    title = fields[0][1]
    personal_match = next((term for term in _PERSONAL_TERMS if re.search(
        r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", title
    )), None)
    if personal_match and not title_is_known_non_care_reference:
        matches.append({
            "category": "personal", "field": "title",
            "matched_term": personal_match,
            "evidence_type": "personal_activity_keyword",
        })
    distinct = {item["category"] for item in matches}
    if len(distinct) == 1:
        category = next(iter(distinct))
        title_match = any(item["field"] == "title" for item in matches)
        confidence = "medium" if title_match else "low"
        return {
            "category": category if title_match else "unknown",
            "confidence": confidence,
            "evidence": matches[:8],
            "requires_clarification": not title_match,
        }
    if len(distinct) > 1:
        return {
            "category": "unknown", "confidence": "low",
            "evidence": matches[:12], "requires_clarification": True,
        }
    return {"category": "unknown", "confidence": "low", "evidence": [], "requires_clarification": True}


def _normalize(item: dict) -> dict:
    start = item.get("start") if isinstance(item.get("start"), dict) else {}
    end = item.get("end") if isinstance(item.get("end"), dict) else {}
    return {
        "external_event_id": str(item.get("id") or ""),
        "title": str(item.get("summary") or "Untitled event")[:300],
        "description": str(item.get("description") or "")[:12000],
        "start": start,
        "end": end,
        "start_at_utc": _parse_dt(start.get("dateTime")).isoformat() if _parse_dt(start.get("dateTime")) else None,
        "end_at_utc": _parse_dt(end.get("dateTime")).isoformat() if _parse_dt(end.get("dateTime")) else None,
        "timezone": str(start.get("timeZone") or end.get("timeZone") or "")[:120],
        "all_day": bool(start.get("date") and not start.get("dateTime")),
        "location": str(item.get("location") or "")[:1000],
        "organizer_name": str((item.get("organizer") or {}).get("displayName") or "")[:200] if isinstance(item.get("organizer"), dict) else "",
        "attendee_count": len(item.get("attendees") or []) if isinstance(item.get("attendees"), list) else 0,
        "recurrence": item.get("recurrence") if isinstance(item.get("recurrence"), list) else [],
        "recurring_event_id": str(item.get("recurringEventId") or "")[:512],
        "status": str(item.get("status") or "confirmed"),
        "updated": item.get("updated"),
        "html_link_available": bool(item.get("htmlLink")),
        "source": "Google Calendar",
        "verification": "external_unverified",
    }


def _understanding_basis_changed(previous: dict, current: dict) -> bool:
    """Only changes to meaning-bearing event text/location require reclassification."""
    return any(
        str((previous or {}).get(field) or "").strip()
        != str((current or {}).get(field) or "").strip()
        for field in ("title", "description", "location")
    )


def _cancelled_event_projection(previous: dict, now: datetime) -> dict:
    """Keep last-known event details when Google sends a sparse cancellation tombstone."""
    preserved = dict(previous) if isinstance(previous, dict) else {}
    preserved["status"] = "cancelled"
    preserved["provider_cancellation_received_at"] = now.isoformat()
    return preserved


def _event_overlaps(rows: list[ExternalCalendarEvent]) -> dict[str, list[dict]]:
    """Return only definite timed overlaps; all-day and incomplete events stay unclassified."""
    timed = [
        row for row in rows
        if row.deleted_at is None and row.event_status != "cancelled"
        and row.start_at is not None and row.end_at is not None
        and row.end_at > row.start_at
    ]
    result: dict[str, list[dict]] = {row.id: [] for row in rows}
    ordered = sorted(timed, key=lambda row: row.start_at)
    for index, current in enumerate(ordered):
        for other in ordered[index + 1:]:
            if other.start_at >= current.end_at:
                break
            if current.start_at < other.end_at and other.start_at < current.end_at:
                result.setdefault(current.id, []).append({
                    "event_id": other.id,
                    "title": "Another calendar event",
                    "start_at": other.start_at.isoformat(),
                    "end_at": other.end_at.isoformat(),
                    "verification": "external_unverified",
                })
                result.setdefault(other.id, []).append({
                    "event_id": current.id,
                    "title": "Another calendar event",
                    "start_at": current.start_at.isoformat(),
                    "end_at": current.end_at.isoformat(),
                    "verification": "external_unverified",
                })
    return result


def _safe_decrypt_optional(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return _dec(value)
    except HTTPException:
        return None


def _audit(db, person, caregiver, event_type, outcome, details):
    db.add(CuafAuditEvent(
        person_id=person, caregiver_id=caregiver, event_type=event_type,
        outcome=outcome, policy_version=CUAF_POLICY_VERSION, details=details,
    ))


async def _google_page(url: str, token: str, params: dict) -> tuple[int, dict]:
    last_status, last_data = 502, {}
    for attempt in range(3):
        async with httpx.AsyncClient(timeout=25) as client:
            response = await client.get(url, headers={"Authorization": f"Bearer {token}"}, params=params)
        last_status = response.status_code
        try:
            last_data = response.json()
        except ValueError:
            last_data = {}
        if response.status_code == 200:
            if not isinstance(last_data, dict):
                raise HTTPException(502, "Google Calendar returned an unexpected response.")
            return 200, last_data
        if response.status_code == 410:
            return 410, last_data if isinstance(last_data, dict) else {}
        if response.status_code not in (429, 500, 502, 503, 504):
            break
        if attempt < 2:
            await asyncio.sleep(2 ** attempt)
    if last_status == 401:
        raise HTTPException(409, "Reconnect Google Calendar to continue.")
    if last_status == 403:
        raise HTTPException(403, "Google Calendar access was not granted.")
    raise HTTPException(502, "Calendar synchronization failed. Your last successful sync has been preserved.")


def _upsert_event(db: Session, *, person: str, caregiver: str, calendar_id: str, item: dict, now: datetime) -> bool:
    external_id = str(item.get("id") or "")
    if not external_id:
        return False
    normalized = _normalize(item)
    classification = _classify(normalized)
    source_json = json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    source_hash = hashlib.sha256(source_json.encode("utf-8")).hexdigest()
    row = db.query(ExternalCalendarEvent).filter_by(
        person_id=person, caregiver_id=caregiver, integration=INTEGRATION,
        calendar_id=calendar_id, external_event_id=external_id,
    ).with_for_update().first()
    start_obj = item.get("start") if isinstance(item.get("start"), dict) else {}
    end_obj = item.get("end") if isinstance(item.get("end"), dict) else {}
    provider_updated = _parse_dt(item.get("updated"))
    if row is None:
        row = ExternalCalendarEvent(
            person_id=person, caregiver_id=caregiver, integration=INTEGRATION,
            calendar_id=calendar_id, external_event_id=external_id,
            source_hash=source_hash, source_payload_ciphertext=_enc(source_json),
            normalized_ciphertext=_enc(json.dumps(normalized, ensure_ascii=False)),
            classification=classification["category"],
            classification_confidence=classification["confidence"],
            classification_evidence=classification["evidence"],
        )
        db.add(row)
        db.flush()
        db.add(ExternalCalendarEventVersion(
            event_id=row.id, person_id=person, caregiver_id=caregiver, version_number=1,
            source_hash=source_hash, source_payload_ciphertext=row.source_payload_ciphertext,
        ))
    elif row.source_hash != source_hash:
        version = db.query(ExternalCalendarEventVersion).filter_by(event_id=row.id).count() + 1
        db.add(ExternalCalendarEventVersion(
            event_id=row.id, person_id=person, caregiver_id=caregiver, version_number=version,
            source_hash=source_hash, source_payload_ciphertext=_enc(source_json),
        ))
        row.source_hash = source_hash
        row.source_payload_ciphertext = _enc(source_json)
        is_cancelled_update = str(item.get("status") or "").casefold() == "cancelled"
        try:
            previous_normalized = json.loads(_dec(row.normalized_ciphertext))
        except (ValueError, TypeError, HTTPException):
            previous_normalized = {}
        if is_cancelled_update:
            # Google cancellation tombstones often omit summary, description and
            # time. Preserve the last known event details and understanding.
            normalized = _cancelled_event_projection(previous_normalized, now)
        row.normalized_ciphertext = _enc(json.dumps(normalized, ensure_ascii=False))
        if not is_cancelled_update and _understanding_basis_changed(previous_normalized, normalized):
            # Schedule-only changes remain in history without forcing the
            # caregiver to reconfirm an unchanged event meaning.
            was_understood = row.understanding_status in ("confirmed", "corrected", "rejected")
            row.classification = classification["category"]
            row.classification_confidence = classification["confidence"]
            row.classification_evidence = classification["evidence"]
            row.caregiver_confirmed_category = None
            row.caregiver_note_ciphertext = None
            row.understanding_status = "source_changed_reconfirmation_required" if was_understood else "awaiting_caregiver"
    is_cancelled = str(item.get("status") or "").casefold() == "cancelled"
    row.recurring_event_id = normalized["recurring_event_id"] or row.recurring_event_id or None
    if not (is_cancelled and row.start_at is not None):
        row.start_at = _parse_dt(start_obj.get("dateTime")) or row.start_at
    if not (is_cancelled and row.end_at is not None):
        row.end_at = _parse_dt(end_obj.get("dateTime")) or row.end_at
    row.event_timezone = normalized["timezone"] or row.event_timezone or None
    row.all_day = normalized["all_day"] if not is_cancelled else row.all_day
    row.event_status = str(item.get("status") or "confirmed")
    row.provider_updated_at = provider_updated
    row.provider_etag = str(item.get("etag") or "")[:256] or None
    row.deleted_at = now if row.event_status == "cancelled" else None
    row.last_seen_at = now
    return True


class EncryptionRotationInput(BaseModel):
    after_event_id: str | None = Field(default=None, max_length=36)
    batch_size: int = Field(default=200, ge=1, le=250)


class UnderstandingInput(BaseModel):
    category: str = Field(min_length=3, max_length=48)
    decision: str = Field(pattern="^(confirm|correct|reject|not_care_related)$")
    correction_note: str | None = Field(default=None, max_length=1000)


class AppointmentLinkInput(BaseModel):
    appointment_id: str = Field(min_length=1, max_length=64)


@router.post("/encryption/rotate")
def rotate_encryption_key(payload: EncryptionRotationInput, request: Request, db: Session = Depends(get_db)):
    """Re-encrypt a bounded event batch using the active Fernet key."""
    person, caregiver = _identity(request, db)
    query = db.query(ExternalCalendarEvent).filter_by(
        person_id=person, caregiver_id=caregiver, integration=INTEGRATION,
    )
    if payload.after_event_id:
        query = query.filter(ExternalCalendarEvent.id > payload.after_event_id)
    rows = query.order_by(ExternalCalendarEvent.id.asc()).limit(payload.batch_size).with_for_update().all()
    event_ids = [row.id for row in rows]
    for row in rows:
        row.source_payload_ciphertext = _rotate_ciphertext(row.source_payload_ciphertext)
        row.normalized_ciphertext = _rotate_ciphertext(row.normalized_ciphertext)
        row.caregiver_note_ciphertext = _rotate_ciphertext(row.caregiver_note_ciphertext)
        db.add(row)
    versions = []
    if event_ids:
        versions = db.query(ExternalCalendarEventVersion).filter(
            ExternalCalendarEventVersion.person_id == person,
            ExternalCalendarEventVersion.caregiver_id == caregiver,
            ExternalCalendarEventVersion.event_id.in_(event_ids),
        ).with_for_update().all()
        for version in versions:
            version.source_payload_ciphertext = _rotate_ciphertext(version.source_payload_ciphertext)
            db.add(version)
    sync_states = []
    connection_rotated = False
    if not payload.after_event_id:
        sync_states = db.query(CalendarSyncState).filter_by(
            person_id=person, caregiver_id=caregiver, integration=INTEGRATION,
        ).with_for_update().all()
        for state in sync_states:
            state.sync_token_ciphertext = _rotate_ciphertext(state.sync_token_ciphertext)
            db.add(state)
        connection = db.query(PluginConnection).filter_by(
            person_id=person, caregiver_id=caregiver, integration=INTEGRATION,
        ).with_for_update().first()
        if connection:
            connection.access_token_ciphertext = _rotate_ciphertext(connection.access_token_ciphertext)
            connection.refresh_token_ciphertext = _rotate_ciphertext(connection.refresh_token_ciphertext)
            db.add(connection)
            connection_rotated = True
    _audit(db, person, caregiver, "plugin.encryption.rotated", "success", {
        "events_rotated": len(rows), "event_versions_rotated": len(versions),
        "sync_states_rotated": len(sync_states), "connection_rotated": connection_rotated,
        "active_key_rewrap_only": True,
    })
    db.commit()
    return {
        "events_rotated": len(rows), "event_versions_rotated": len(versions),
        "sync_states_rotated": len(sync_states), "connection_rotated": connection_rotated,
        "more": len(rows) == payload.batch_size,
        "next_after_event_id": rows[-1].id if len(rows) == payload.batch_size else None,
    }


@router.post("/calendars/{calendar_id}/sync")
async def sync_calendar(calendar_id: str, request: Request, db: Session = Depends(get_db)):
    person, caregiver = _identity(request, db)
    _require_calendar_grant(db, person, caregiver, calendar_id)
    connection = _connection(db, person, caregiver)
    if not calendar_id or len(calendar_id) > 240:
        raise HTTPException(422, "Choose a valid calendar.")
    state = db.query(CalendarSyncState).filter_by(
        person_id=person, caregiver_id=caregiver, integration=INTEGRATION, calendar_id=calendar_id,
    ).with_for_update().first()
    if state is None:
        candidate = CalendarSyncState(
            person_id=person, caregiver_id=caregiver, integration=INTEGRATION,
            calendar_id=calendar_id, sync_status="never_synced",
        )
        try:
            # A savepoint handles two first-time sync requests racing to create
            # the same owner/calendar checkpoint without aborting the outer tx.
            with db.begin_nested():
                db.add(candidate)
                db.flush()
            state = candidate
        except IntegrityError:
            state = db.query(CalendarSyncState).filter_by(
                person_id=person, caregiver_id=caregiver, integration=INTEGRATION,
                calendar_id=calendar_id,
            ).with_for_update().first()
            if state is None:
                raise HTTPException(409, "Calendar synchronization is already being initialized. Try again.") from None
    now = datetime.now(timezone.utc)
    state.last_attempt_at = now
    state.sync_status = "syncing"
    db.add(state)
    db.flush()
    try:
        token = await _token(db, connection)
        sync_token = _dec(state.sync_token_ciphertext) if state.sync_token_ciphertext else None
        params: dict[str, Any] = {"maxResults": 2500, "showDeleted": "true", "singleEvents": "true"}
        if sync_token:
            params["syncToken"] = sync_token
        else:
            params["timeMin"] = (now - timedelta(days=30)).isoformat()
        pages = 0
        processed = 0
        next_sync_token = None
        while True:
            status, data = await _google_page(f"{GOOGLE_API}/calendars/{quote(calendar_id, safe='')}/events", token, params)
            if status == 410 and sync_token:
                # Expired provider token: restart a full sync; never claim the failed incremental pass succeeded.
                sync_token = None
                params = {"maxResults": 2500, "showDeleted": "true", "singleEvents": "true",
                          "timeMin": (now - timedelta(days=30)).isoformat()}
                pages = 0
                processed = 0
                next_sync_token = None
                continue
            pages += 1
            if pages > 100:
                raise HTTPException(502, "Calendar synchronization exceeded its safe page limit.")
            items = data.get("items", []) if isinstance(data.get("items"), list) else []
            for item in items:
                if isinstance(item, dict):
                    processed += int(_upsert_event(db, person=person, caregiver=caregiver,
                                                    calendar_id=calendar_id, item=item, now=now))
            page_token = data.get("nextPageToken")
            if page_token:
                params["pageToken"] = page_token
                continue
            next_sync_token = data.get("nextSyncToken")
            break
        if not isinstance(next_sync_token, str) or not next_sync_token:
            raise HTTPException(502, "Google Calendar did not return a synchronization checkpoint.")
        state.sync_token_ciphertext = _enc(next_sync_token)
        state.sync_status = "succeeded"
        state.last_success_at = now
        state.last_error_code = None
        state.last_event_count = processed
        state.consecutive_failures = 0
        connection.last_sync_at = now
        connection.last_error_code = None
        _audit(db, person, caregiver, "plugin.calendar.sync", "success", {
            "integration": INTEGRATION, "events_processed": processed, "pages": pages,
            "checkpoint_saved": True,
        })
        db.commit()
        return {"status": "succeeded", "events_processed": processed, "pages": pages,
                "last_success_at": now.isoformat(), "incremental": bool(sync_token)}
    except Exception as exc:
        db.rollback()
        state = db.query(CalendarSyncState).filter_by(
            person_id=person, caregiver_id=caregiver, integration=INTEGRATION, calendar_id=calendar_id,
        ).with_for_update().first()
        if state:
            state.sync_status = "failed"
            state.last_error_code = "provider_sync_failed"
            state.consecutive_failures = (state.consecutive_failures or 0) + 1
            db.add(state)
            _audit(db, person, caregiver, "plugin.calendar.sync", "failed", {
                "integration": INTEGRATION, "error_code": "provider_sync_failed",
            })
            db.commit()
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(502, "Calendar synchronization failed. Your last successful sync has been preserved.") from None


@router.get("/calendars/{calendar_id}/events")
def list_synced_events(calendar_id: str, request: Request, limit: int = 100, db: Session = Depends(get_db)):
    person, caregiver = _identity(request, db)
    _require_calendar_grant(db, person, caregiver, calendar_id)
    if limit < 1 or limit > 250:
        raise HTTPException(422, "Choose between 1 and 250 events.")
    rows = db.query(ExternalCalendarEvent).filter_by(
        person_id=person, caregiver_id=caregiver, integration=INTEGRATION, calendar_id=calendar_id,
    ).order_by(
        case((ExternalCalendarEvent.start_at >= datetime.now(timezone.utc), 0), else_=1),
        ExternalCalendarEvent.start_at.asc().nullslast(),
    ).limit(limit).all()
    overlaps = _event_overlaps(rows)
    items = []
    for row in rows:
        try:
            normalized = json.loads(_dec(row.normalized_ciphertext))
        except (ValueError, TypeError):
            normalized = {"title": "Event details unavailable", "verification": "external_unverified"}
        items.append({
            "id": row.id, "external_event_id": row.external_event_id,
            "title": normalized.get("title", "Calendar event"),
            "description": str(normalized.get("description") or "")[:1200],
            "start": normalized.get("start", {}), "end": normalized.get("end", {}),
            "start_at": row.start_at.isoformat() if row.start_at else None,
            "end_at": row.end_at.isoformat() if row.end_at else None,
            "timezone": row.event_timezone, "all_day": row.all_day,
            "location": normalized.get("location", ""),
            "status": row.event_status, "is_removed": row.deleted_at is not None or row.event_status == "cancelled",
            "removed_at": row.deleted_at.isoformat() if row.deleted_at else None,
            "classification": row.classification,
            "confidence": row.classification_confidence,
            "classification_evidence": row.classification_evidence or [],
            "understanding_status": row.understanding_status,
            "caregiver_confirmed_category": row.caregiver_confirmed_category,
            "caregiver_note": _safe_decrypt_optional(row.caregiver_note_ciphertext),
            "appointment_id": row.appointment_id,
            "source": "Google Calendar", "verification": "external_unverified",
            "requires_clarification": row.understanding_status in ("awaiting_caregiver", "source_changed_reconfirmation_required"),
            "schedule_conflicts": overlaps.get(row.id, []),
        })
    state = db.query(CalendarSyncState).filter_by(
        person_id=person, caregiver_id=caregiver, integration=INTEGRATION, calendar_id=calendar_id,
    ).first()
    return {"events": items, "sync": {
        "status": state.sync_status if state else "never_synced",
        "last_success_at": state.last_success_at.isoformat() if state and state.last_success_at else None,
        "last_error_code": state.last_error_code if state else None,
        "consecutive_failures": state.consecutive_failures if state else 0,
    }}


@router.get("/appointments")
def list_linkable_appointments(request: Request, db: Session = Depends(get_db)):
    """Expose only this caregiver's existing appointments for explicit event linking."""
    person, caregiver = _identity(request, db)
    rows = db.query(Appointment).filter(
        Appointment.person_id == person,
    ).order_by(Appointment.scheduled_at.desc().nullslast()).limit(100).all()
    withheld_ids = unresolved_care_dependency_ids(
        db,
        person_id=person,
        dependent_type="appointment",
        dependent_ids={str(row.id) for row in rows},
    )
    linkable_rows = [row for row in rows if str(row.id) not in withheld_ids]
    withheld_count = len(withheld_ids)
    return {
        "appointments": [{
            "id": row.id,
            "title": row.title,
            "scheduled_at": row.scheduled_at.isoformat() if row.scheduled_at else None,
            "status": row.status,
            "location": row.location,
        } for row in linkable_rows],
        "dependency_review_required": withheld_count > 0,
        "withheld_appointment_count": withheld_count,
    }


@router.get("/appointments/{appointment_id}/external-events")
def list_appointment_calendar_events(appointment_id: str, request: Request, db: Session = Depends(get_db)):
    """Return only caregiver-linked external events whose calendar grants remain active."""
    person, caregiver = _identity(request, db)
    appointment = db.query(Appointment).filter_by(id=appointment_id, person_id=person).first()
    if appointment is None:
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
