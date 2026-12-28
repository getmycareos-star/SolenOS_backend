import asyncio
import time as _time
_monotonic = _time.monotonic
import base64
import hashlib
import io
import json
import logging
import math
import os
import re
import secrets
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any, Literal, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from pypdf import PdfReader
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, case, func, inspect, or_, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.session_cookies import require_request_session_token
from app.request_metrics import current_request_id
from app.services.epistemic_contract import assertion_information_status
from app.models.anonymous_session import AnonymousSession
from app.models.caregiver_access import CaregiverAccessGrant
from app.services.caregiver_permissions import require_caregiver_permission
from app.services.caregiver_capacity_intelligence import RESPONSIBILITY_TIME_ESTIMATE_MAX_AGE_DAYS
from app.services.caregiver_language_boundary import contains_internal_caregiver_language
from app.models.capture_analysis import CaptureAnalysis, DocumentReviewEvent
from app.models.care import CareEvent, Caregiver, Correction, Insight, Person
from app.models.care import Evidence as EvidenceModel
from app.models.care_continuity import (
    CareAssertion,
    CareActionOutcome,
    CareDeltaRun,
    CareStateRevision,
    EvidenceReviewRecord,
    EvidenceClaimAssessment,
    EvidenceCompletenessAssessment,
    EvidenceCompletenessPolicy,
    EvidenceFreshnessAssessment,
    EvidenceFreshnessPolicy,
    EvidenceSourceRelationship,
    Evidence
…[1 chars truncated — re-run with head/grep/tail for full output]…
te")
    if payload.quiet_hours_start is not None and payload.quiet_hours_end is not None and payload.quiet_hours_start == payload.quiet_hours_end:
        raise HTTPException(status_code=422, detail="Quiet-hours start and end must be different")
    person_id, caregiver_id = _scope(request, db)
    preference = db.query(CareNotificationPreference).filter(
        CareNotificationPreference.person_id == person_id,
        CareNotificationPreference.caregiver_id == caregiver_id,
    ).first()
    if preference is None:
        preference = CareNotificationPreference(
            person_id=person_id,
            caregiver_id=caregiver_id,
            quiet_hours_enabled=False,
            quiet_hours_start="21:00",
            quiet_hours_end="08:00",
            timezone_name="UTC",
            reminders_enabled=True,
        )
        db.add(preference)
    effective_start = payload.quiet_hours_start or preference.quiet_hours_start
    effective_end = payload.quiet_hours_end or preference.quiet_hours_end
    if effective_start == effective_end:
        raise HTTPException(status_code=422, detail="Quiet-hours start and end must be different")
    if payload.quiet_hours_enabled is not None:
        preference.quiet_hours_enabled = payload.quiet_hours_enabled
    if payload.reminders_enabled is not None:
        preference.reminders_enabled = payload.reminders_enabled
    if payload.quiet_hours_start is not None:
        preference.quiet_hours_start = payload.quiet_hours_start
    if payload.quiet_hours_end is not None:
        preference.quiet_hours_end = payload.quiet_hours_end
    if payload.timezone_name is not None:
        # Notification delivery uses its own timezone preference. It must never
        # establish or overwrite the Companion's caregiver-confirmed timezone.
        preference.timezone_name = payload.timezone_name
    if any(value is not None for value in (
        payload.quiet_hours_enabled, payload.reminders_enabled,
        payload.quiet_hours_start, payload.quiet_hours_end, payload.timezone_name,
    )):
        db.query(CareReminder).filter(
            CareReminder.person_id == person_id,
            or_(
                CareReminder.assigned_to_caregiver_id == caregiver_id,
                and_(
                    CareReminder.assigned_to_caregiver_id.is_(None),
                    CareReminder.created_by_caregiver_id == caregiver_id,
                ),
            ),
            CareReminder.status == "open",
        ).update({CareReminder.notification_deferred_until: None}, synchronize_session=False)
    preference.updated_at = datetime.now(timezone.utc)
    if any(value is not None for value in (
        payload.quiet_hours_enabled, payload.quiet_hours_start,
        payload.quiet_hours_end, payload.timezone_name,
    )):
        pending_notification_ids = select(CareNotification.id).where(
            CareNotification.person_id == person_id,
            CareNotification.caregiver_id == caregiver_id,
            *(
                [CareNotification.category == "reminder_due"]
                if payload.reminders_enabled is False
                else []
            ),
        )
        pending_pushes = db.query(CarePushDelivery).filter(
            CarePushDelivery.notification_id.in_(pending_notification_ids),
            CarePushDelivery.status == "pending",
        )
        if payload.reminders_enabled is False:
            pending_pushes.update(
                {CarePushDelivery.status: "cancelled"},
                synchronize_session=False,
            )
        else:
            pending_pushes.update(
                {CarePushDelivery.next_attempt_at: datetime.now(timezone.utc)},
                synchronize_session=False,
            )
    db.add(AuditLogEvent(
        id=str(uuid.uuid4()), actor_id=caregiver_id, subject_id=person_id,
        person_id=person_id, caregiver_id=caregiver_id,
        action="notification.preferences.update", target_type="notification_preferences",
        target_id=caregiver_id, occurred_at=datetime.now(timezone.utc),
        outcome="allowed", request_id=request.headers.get("x-request-id") or str(uuid.uuid4()),
        policy_version="notification-access-v1",
        record_metadata={"quiet_hours_enabled": payload.quiet_hours_enabled,
                         "reminders_enabled": payload.reminders_enabled},
    ))
    db.commit()
    db.refresh(preference)
    return _notification_preferences(db, person_id, caregiver_id)

class ConsentUpdate(BaseModel):
    person_id: str
    caregiver_id: str
    action: Optional[str] = None
    medical_disclaimer_acknowledged: Optional[bool] = None
    privacy_model_acknowledged: Optional[bool] = None
    multi_caregiver_acknowledged: Optional[bool] = None
    no_advertising_acknowledged: Optional[bool] = None
    data_improvement_consent: Optional[bool] = None
    accepted_terms_version: Optional[str] = Field(default=None, max_length=64)


CONSENT_TERMS_VERSION = "2026-10"


def _audit_consent_change(
    db: Session, request: Request, person_id: str, caregiver_id: str,
    action: str, record: ConsentRecord, metadata: Optional[dict] = None,
) -> None:
    # Flush first so newly created consent records have a stable audit target ID.
    db.flush()
    db.add(AuditLogEvent(
        id=str(uuid.uuid4()), actor_id=caregiver_id, subject_id=person_id,
        person_id=person_id, caregiver_id=caregiver_id, action=action,
        target_type="caregiver_consent", target_id=record.id,
        occurred_at=datetime.now(timezone.utc), outcome="allowed",
        request_id=request.headers.get("x-request-id") or str(uuid.uuid4()),
        policy_version="consent-v1", record_metadata=metadata or {},
    ))


def _consent_is_verified(record: Optional[ConsentRecord]) -> bool:
    return bool(record and record.revoked_at is None and record.medical_disclaimer_acknowledged
        and record.privacy_model_acknowledged and record.multi_caregiver_acknowledged
        and record.no_advertising_acknowledged)


def _consent_response(record: Optional[ConsentRecord]) -> dict:
    verified = _consent_is_verified(record)
    return {
        "verified": verified, "required": not verified,
        "terms_version": record.accepted_terms_version if record else CONSENT_TERMS_VERSION,
        "profile": {"data_improvement_consent": bool(record and record.data_improvement_consent and record.revoked_at is None),
                    "limited_mode": bool(record and record.revoked_at is not None)},
        "consent": {
            "medical_disclaimer_acknowledged": bool(record and record.medical_disclaimer_acknowledged),
            "privacy_model_acknowledged": bool(record and record.privacy_model_acknowledged),
            "multi_caregiver_acknowledged": bool(record and record.multi_caregiver_acknowledged),
            "no_advertising_acknowledged": bool(record and record.no_advertising_acknowledged),
            "accepted_at": record.accepted_at.isoformat() if record and record.accepted_at else None,
            "revoked_at": record.revoked_at.isoformat() if record and record.revoked_at else None,
        },
    }


@router.get("/consent")
def get_consent(request: Request, person_id: Optional[str] = None, db: Session = Depends(get_db)):
    scoped_person_id, caregiver_id = _scope(request, db)
    if person_id and person_id != scoped_person_id:
        raise HTTPException(status_code=403, detail="This session is not authorised for that care record")
    record = db.query(ConsentRecord).filter_by(person_id=scoped_person_id, caregiver_id=caregiver_id).first()
    return _consent_response(record)


@router.post("/consent")
def update_consent(payload: ConsentUpdate, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    if payload.person_id != person_id or payload.caregiver_id != caregiver_id:
        raise HTTPException(status_code=403, detail="Consent identity does not match this caregiver session")
    record = db.query(ConsentRecord).filter_by(person_id=person_id, caregiver_id=caregiver_id).first()
    now = datetime.now(timezone.utc)
    if payload.action == "revoke":
        if record is None:
            record = ConsentRecord(person_id=person_id, caregiver_id=caregiver_id)
            db.add(record)
        record.revoked_at = now
        record.data_improvement_consent = False
        # No staged improvement examples may remain after consent is revoked.
        db.query(ImprovementTrainingExample).filter_by(
            person_id=person_id, caregiver_id=caregiver_id
        ).delete(synchronize_session=False)
        db.query(ProductFeedback).filter_by(
            person_id=person_id, caregiver_id=caregiver_id
        ).delete(synchronize_session=False)
        db.query(ProductUsageEvent).filter_by(
            person_id=person_id, caregiver_id=caregiver_id
        ).delete(synchronize_session=False)
        db.query(LearningSignal).filter_by(
            person_id=person_id, caregiver_id=caregiver_id
        ).delete(synchronize_session=False)
        db.query(LearningEventModel).filter_by(
            person_id=person_id, caregiver_id=caregiver_id, source_type="product_usage"
        ).delete(synchronize_session=False)
        refresh_learning_aggregates(db)
        _audit_consent_change(db, request, person_id, caregiver_id, "consent.revoked", record)
        db.commit()
        db.refresh(record)
        return {"ok": True, **_consent_response(record)}
    if payload.action == "update_data_improvement":
        if payload.data_improvement_consent is None:
            raise HTTPException(status_code=422, detail="data_improvement_consent is required")
        # This optional improvement preference is independent of the required
        # privacy/safety acknowledgement. Saving it does not mark required terms
        # as accepted; feedback submission still enforces its own consent checks.
        if record is None:
            record = ConsentRecord(person_id=person_id, caregiver_id=caregiver_id)
            db.add(record)
        record.data_improvement_consent = payload.data_improvement_consent
        record.updated_at = now
        if payload.data_improvement_consent is False:
            # Remove queued/review-stage contributions; personal care memory is untouched.
            db.query(ImprovementTrainingExample).filter_by(
                person_id=person_id, caregiver_id=caregiver_id
            ).delete(synchronize_session=False)
            db.query(ProductFeedback).filter_by(
                person_id=person_id, caregiver_id=caregiver_id
            ).delete(synchronize_session=False)
            db.query(ProductUsageEvent).filter_by(
                person_id=person_id, caregiver_id=caregiver_id
            ).delete(synchronize_session=False)
            db.query(LearningSignal).filter_by(
                person_id=person_id, caregiver_id=caregiver_id
            ).delete(synchronize_session=False)
            db.query(LearningEventModel).filter_by(
                person_id=person_id, caregiver_id=caregiver_id, source_type="product_usage"
            ).delete(synchronize_session=False)
            refresh_learning_aggregates(db)
        _audit_consent_change(
            db, request, person_id, caregiver_id, "consent.data_improvement.update",
            record, {"data_improvement_consent": payload.data_improvement_consent},
        )
        db.commit()
        db.refresh(record)
        return {"ok": True, **_consent_response(record)}
    required = (payload.medical_disclaimer_acknowledged, payload.privacy_model_acknowledged,
                payload.multi_caregiver_acknowledged, payload.no_advertising_acknowledged)
    if not all(value is True for value in required):
        raise HTTPException(status_code=422, detail="All required privacy and safety acknowledgements must be accepted")
    if record is None:
        record = ConsentRecord(person_id=person_id, caregiver_id=caregiver_id)
        db.add(record)
    record.medical_disclaimer_acknowledged = True
    record.privacy_model_acknowledged = True
    record.multi_caregiver_acknowledged = True
    record.no_advertising_acknowledged = True
    record.data_improvement_consent = bool(payload.data_improvement_consent)
    record.accepted_terms_version = payload.accepted_terms_version or CONSENT_TERMS_VERSION
    record.accepted_at = now
    record.revoked_at = None
    _audit_consent_change(
        db, request, person_id, caregiver_id, "consent.accepted", record,
        {"terms_version": record.accepted_terms_version,
         "medical_disclaimer_acknowledged": True,
         "privacy_model_acknowledged": True,
         "multi_caregiver_acknowledged": True,
         "no_advertising_acknowledged": True},
    )
    db.commit()
    db.refresh(record)
    return {"ok": True, **_consent_response(record)}



class CaregiverPreferencesUpdate(BaseModel):
    preferred_name: Optional[str] = Field(default=None, max_length=80)
    timezone: Optional[str] = Field(default=None, min_length=1, max_length=64)
    locale: Optional[str] = Field(default=None, min_length=2, max_length=16)
    date_format: Optional[Literal["MM/DD/YYYY", "DD/MM/YYYY", "YYYY-MM-DD"]] = None
    measurement_system: Optional[Literal["us_customary", "metric"]] = None
    communication_style: Optional[Literal["concise", "balanced", "detailed"]] = None

    @field_validator("timezone")
    @classmethod
    def validate_caregiver_timezone(cls, value):
        if value is not None:
            try:
                ZoneInfo(value)
            except ZoneInfoNotFoundError as exc:
                raise ValueError("Choose a recognized time zone, such as America/New_York.") from exc
        return value

    @field_validator("preferred_name")
    @classmethod
    def validate_preferred_name(cls, value):
        if value is not None and not value.strip():
            raise ValueError("preferred_name must not be blank")
        return value.strip() if value is not None else None

    @field_validator("locale")
    @classmethod
    def validate_locale(cls, value):
        if value is not None and not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", value):
            raise ValueError("locale must use a language or language-region tag")
        return value


@router.get("/caregiver/preferences")
def get_caregiver_preferences(
    request: Request,
    person_id: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    scoped_person_id, caregiver_id = _caregiver_preferences_scope(request, db)
    if person_id is not None and str(person_id) != scoped_person_id:
        raise HTTPException(status_code=403, detail="Caregiver preferences are not available for the requested care record")
    person_id = scoped_person_id
    caregiver = db.query(Caregiver).filter_by(id=caregiver_id, person_id=person_id).first()
    if caregiver is None:
        raise HTTPException(status_code=403, detail="Caregiver identity could not be confirmed")
    return {
        "preferred_name": caregiver.preferred_name,
        "timezone": caregiver.timezone if caregiver.timezone_configured else None,
        "timezone_configured": bool(caregiver.timezone_configured),
        "locale": caregiver.locale,
        "date_format": caregiver.date_format,
        "measurement_system": caregiver.measurement_system,
        "communication_style": caregiver.communication_style,
    }


@router.patch("/caregiver/preferences")
def update_caregiver_preferences(
    payload: CaregiverPreferencesUpdate,
    request: Request,
    person_id: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    scoped_person_id, caregiver_id = _caregiver_preferences_scope(request, db)
    if person_id is not None and str(person_id) != scoped_person_id:
        raise HTTPException(status_code=403, detail="Caregiver preferences are not available for the requested care record")
    person_id = scoped_person_id
    caregiver = db.query(Caregiver).filter_by(id=caregiver_id, person_id=person_id).first()
    if caregiver is None:
        raise HTTPException(status_code=403, detail="Caregiver identity could not be confirmed")
    updates = payload.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(status_code=422, detail="Choose at least one caregiver preference to update")

    if "preferred_name" in updates:
        caregiver.preferred_name = updates["preferred_name"]
    if "timezone" in updates:
        caregiver.timezone_configured = updates["timezone"] is not None
        caregiver.timezone = updates["timezone"] or "UTC"
        profile = db.query(CaregiverProfile).filter_by(
            person_id=person_id, session_caregiver_id=caregiver_id,
        ).first()
        if profile is not None:
            profile.timezone = caregiver.timezone
    for field_name in ("locale", "date_format", "measurement_system", "communication_style"):
        if field_name in updates:
            setattr(caregiver, field_name, updates[field_name])

    db.add(AuditLogEvent(
        id=str(uuid.uuid4()), actor_id=caregiver_id, subject_id=person_id,
        person_id=person_id, caregiver_id=caregiver_id,
        action="caregiver.preferences.update", target_type="caregiver_preferences",
        target_id=caregiver_id, occurred_at=datetime.now(timezone.utc),
        outcome="allowed", request_id=request.headers.get("x-request-id") or str(uuid.uuid4()),
        policy_version="caregiver-preferences-v1",
        record_metadata={"updated_fields": sorted(updates.keys())},
    ))
    db.commit()
    db.refresh(caregiver)
    return {
        "preferred_name": caregiver.preferred_name,
        "timezone": caregiver.timezone if caregiver.timezone_configured else None,
        "timezone_configured": bool(caregiver.timezone_configured),
        "locale": caregiver.locale,
        "date_format": caregiver.date_format,
        "measurement_system": caregiver.measurement_system,
        "communication_style": caregiver.communication_style,
    }
