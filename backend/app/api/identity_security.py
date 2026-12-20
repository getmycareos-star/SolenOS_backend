import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.session_cookies import clear_session_cookie, require_request_session_token
from app.models.anonymous_session import AnonymousSession
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.caregiver_account import CaregiverAccount
from app.models.identity_security import (
    AccountRecoveryEvent, AccountRecoveryRequest, AccountSecurityEvent,
    CaregiverDevice, DeviceEnrollmentEvent, DeviceRevocation, DeviceTrustRecord,
    IdentityAuditEvent, LoginAttemptLimit,
)

router = APIRouter(prefix="/identity", tags=["identity security"])


def _scope(request: Request, db: Session) -> tuple[str, str]:
    """Revalidate the bearer and current membership; ambient request IDs are not authority."""
    raw_token = require_request_session_token(request)
    token_hash = _hash(raw_token)
    session = db.query(AnonymousSession).filter(
        AnonymousSession.token_hash == token_hash,
        AnonymousSession.revoked_at.is_(None),
        AnonymousSession.expires_at > datetime.now(timezone.utc),
    ).first()
    if session is None:
        raise HTTPException(status_code=401, detail="SolenOS session is invalid or expired")
    grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == str(session.person_id),
        CaregiverAccessGrant.caregiver_id == str(session.caregiver_id),
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).first()
    if grant is None:
        raise HTTPException(status_code=403, detail="This caregiver no longer has access to this care record.")
    request.state.anonymous_session_id = session.id
    request.state.scoped_person_id = str(session.person_id)
    request.state.scoped_caregiver_id = str(session.caregiver_id)
    request.state.caregiver_access_grant_id = grant.id
    request.state.caregiver_access_scope = grant.access_scope or "full_record"
    return str(session.person_id), str(session.caregiver_id)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class DeviceRegister(BaseModel):
    installation_key: str = Field(min_length=24, max_length=200)
    label: str = Field(default="This device", min_length=1, max_length=120)
    platform: str | None = Field(default=None, max_length=40)


class RecoveryRequestInput(BaseModel):
    email: str = Field(min_length=3, max_length=320)


@router.get("/devices")
def list_devices(request: Request, db: Session = Depends(get_db)):
    _, caregiver_id = _scope(request, db)
    devices = db.query(CaregiverDevice).filter(
        CaregiverDevice.caregiver_id == caregiver_id,
        CaregiverDevice.revoked_at.is_(None),
    ).order_by(CaregiverDevice.created_at.desc()).all()
    trust_by_device = {
        item.device_id: item
        for item in db.query(DeviceTrustRecord).filter(
            DeviceTrustRecord.device_id.in_([device.id for device in devices])
        ).all()
    } if devices else {}
    return {"devices": [{
        "id": item.id, "label": item.label, "platform": item.platform,
        "last_seen_at": item.last_seen_at.isoformat() if item.last_seen_at else None,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "trust_status": trust_by_device[item.id].trust_status if item.id in trust_by_device else "unverified",
        "verified_at": trust_by_device[item.id].verified_at.isoformat() if item.id in trust_by_device and trust_by_device[item.id].verified_at else None,
        "recovery_can_use_device_alone": False,
    } for item in devices]}


@router.post("/devices", status_code=201)
def register_device(payload: DeviceRegister, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    session_id = getattr(request.state, "anonymous_session_id", None)
    session = db.query(AnonymousSession).filter(
        AnonymousSession.id == session_id,
        AnonymousSession.person_id == person_id,
        AnonymousSession.caregiver_id == caregiver_id,
        AnonymousSession.revoked_at.is_(None),
    ).first()
    if not session:
        raise HTTPException(status_code=401, detail="The current care session could not be verified")
    key_hash = _hash(payload.installation_key)
    device = db.query(CaregiverDevice).filter(
        CaregiverDevice.caregiver_id == caregiver_id,
        CaregiverDevice.installation_key_hash == key_hash,
    ).first()
    if device and device.revoked_at is not None:
        raise HTTPException(status_code=409, detail="This device registration was revoked. Register a new device installation.")
    now = datetime.now(timezone.utc)
    # A device is trusted only when its registration is bound to a session
    # created by successful account authentication. Anonymous possession alone
    # is never enough to establish trusted-device status.
    account = db.query(CaregiverAccount).filter(
        CaregiverAccount.person_id == person_id,
        CaregiverAccount.caregiver_id == caregiver_id,
    ).first()
    account_authenticated = bool(session.account_id and account and session.account_id == account.id)
    if device is None:
        device = CaregiverDevice(
            account_id=account.id if account else None,
            caregiver_id=caregiver_id,
            installation_key_hash=key_hash,
            label=payload.label.strip() or "This device",
            platform=payload.platform,
            last_seen_at=now,
        )
        db.add(device)
        db.flush()
        trust = DeviceTrustRecord(
            device_id=device.id,
            trust_status="verified" if account_authenticated else "unverified",
            verified_at=now if account_authenticated else None,
        )
        db.add(trust)
        event_type = "registered_and_verified" if account_authenticated else "registered_unverified"
        db.add(DeviceEnrollmentEvent(
            device_id=device.id, caregiver_id=caregiver_id, event_type=event_type,
            details={"session_id": session.id},
        ))
        db.add(IdentityAuditEvent(
            actor_caregiver_id=caregiver_id, person_id=person_id,
            action="device_registered_and_verified" if account_authenticated else "device_registered_unverified",
            details={"device_id": device.id, "session_id": session.id},
        ))
    else:
        device.label = payload.label.strip() or device.label
        device.platform = payload.platform
        device.last_seen_at = now
        if account_authenticated:
            device.account_id = account.id
        trust = db.query(DeviceTrustRecord).filter(DeviceTrustRecord.device_id == device.id).first()
        if trust is None:
            trust = DeviceTrustRecord(device_id=device.id, trust_status="unverified")
            db.add(trust)
        if account_authenticated and trust.trust_status != "verified":
            trust.trust_status = "verified"
            trust.verified_at = now
        db.add(DeviceEnrollmentEvent(
            device_id=device.id, caregiver_id=caregiver_id,
            event_type="seen_again_verified" if account_authenticated else "seen_again",
            details={"session_id": session.id},
        ))
    db.commit()
    trust_status = trust.trust_status
    return {"device": {"id": device.id, "label": device.label, "platform": device.platform, "trust_status": trust_status, "recovery_can_use_device_alone": False}}


@router.delete("/devices/{device_id}")
def revoke_device(device_id: str, request: Request, response: Response, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    device = db.query(CaregiverDevice).filter(
        CaregiverDevice.id == device_id,
        CaregiverDevice.caregiver_id == caregiver_id,
        CaregiverDevice.revoked_at.is_(None),
    ).first()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    now = datetime.now(timezone.utc)
    device.revoked_at = now
    # Revoke every bearer session previously associated with this installation.
    # The audit events intentionally store only opaque session IDs, never tokens.
    enrollment_events = db.query(DeviceEnrollmentEvent).filter(
        DeviceEnrollmentEvent.device_id == device.id,
    ).all()
    session_ids = {
        (event.details or {}).get("session_id")
        for event in enrollment_events
        if isinstance(event.details, dict) and (event.details or {}).get("session_id")
    }
    revoked_sessions = 0
    if session_ids:
        sessions = db.query(AnonymousSession).filter(
            AnonymousSession.id.in_(session_ids),
            AnonymousSession.person_id == person_id,
            AnonymousSession.caregiver_id == caregiver_id,
            AnonymousSession.revoked_at.is_(None),
        ).all()
        for linked_session in sessions:
            linked_session.revoked_at = now
            revoked_sessions += 1
    db.add(DeviceRevocation(device_id=device.id, caregiver_id=caregiver_id, reason="caregiver_revoked", revoked_at=now))
    db.add(DeviceEnrollmentEvent(device_id=device.id, caregiver_id=caregiver_id, event_type="revoked", details={"sessions_revoked": revoked_sessions}))
    db.add(IdentityAuditEvent(actor_caregiver_id=caregiver_id, person_id=person_id, action="device_revoked", details={"device_id": device.id, "sessions_revoked": revoked_sessions}))
    if device.account_id:
        db.add(AccountSecurityEvent(account_id=device.account_id, caregiver_id=caregiver_id, event_type="device_revoked", details={"device_id": device.id, "sessions_revoked": revoked_sessions}))
    db.commit()
    if getattr(request.state, "anonymous_session_id", None) in session_ids:
        clear_session_cookie(response, request)
    return {"revoked": True, "device_id": device.id, "sessions_revoked": revoked_sessions}


@router.post("/recovery-requests", status_code=202)
def request_account_recovery(payload: RecoveryRequestInput, request: Request, db: Session = Depends(get_db)):
    email = payload.email.strip().casefold()
    if len(email) > 320 or email.count("@") != 1:
        raise HTTPException(status_code=422, detail="Enter a valid email address.")
    local, _, domain = email.partition("@")
    if not local or "." not in domain or domain.startswith(".") or domain.endswith("."):
        raise HTTPException(status_code=422, detail="Enter a valid email address.")
    account = db.query(CaregiverAccount).filter(CaregiverAccount.email_normalized == email).first()
    ip = request.client.host if request.client else "unknown"
    rate_key = _hash("recovery:" + ip)
    now = datetime.now(timezone.utc)
    limit = db.query(LoginAttemptLimit).filter(LoginAttemptLimit.key_hash == rate_key).first()
    blocked_until = limit.blocked_until if limit else None
    if blocked_until and blocked_until.tzinfo is None:
        blocked_until = blocked_until.replace(tzinfo=timezone.utc)
    if blocked_until and blocked_until > now:
        raise HTTPException(status_code=429, detail="Too many recovery requests. Try again later.")
    if limit is None:
        limit = LoginAttemptLimit(key_hash=rate_key, attempts=0, window_started_at=now, updated_at=now)
        db.add(limit)
    window_started = limit.window_started_at if limit else None
    if window_started and window_started.tzinfo is None:
        window_started = window_started.replace(tzinfo=timezone.utc)
    if not window_started or (now - window_started).total_seconds() > 3600:
        limit.window_started_at = now
        limit.attempts = 0
        limit.blocked_until = None
    limit.attempts = int(limit.attempts or 0) + 1
    limit.updated_at = now
    if limit.attempts > 5:
        limit.blocked_until = now + timedelta(hours=1)
        db.commit()
        raise HTTPException(status_code=429, detail="Too many recovery requests. Try again later.")
    request_context_hash = _hash(ip + ":" + request.headers.get("user-agent", "")[:256])
    record = AccountRecoveryRequest(
        account_id=account.id if account else None,
        email_hash=_hash(email),
        status="pending_verification" if account else "no_matching_account",
        request_context_hash=request_context_hash,
    )
    db.add(record)
    db.flush()
    db.add(AccountRecoveryEvent(
        recovery_request_id=record.id,
        event_type="requested",
        details="A recovery request was submitted; no device-only recovery is permitted.",
    ))
    if account:
        db.add(AccountSecurityEvent(account_id=account.id, caregiver_id=account.caregiver_id, event_type="recovery_requested"))
    db.commit()
    # Deliberately identical response whether the email exists or not.
    return {"accepted": True, "message": "If an account matches those details, additional verification is required before access can be restored.", "request_id": record.id}


@router.get("/recovery-status")
def recovery_status(request: Request, db: Session = Depends(get_db)):
    _, caregiver_id = _scope(request, db)
    account = db.query(CaregiverAccount).filter(CaregiverAccount.caregiver_id == caregiver_id).first()
    if not account:
        return {"account_exists": False, "recovery_available": False, "message": "Create an optional account to enable account recovery."}
    latest = db.query(AccountRecoveryRequest).filter(
        AccountRecoveryRequest.account_id == account.id
    ).order_by(AccountRecoveryRequest.requested_at.desc()).first()
    return {"account_exists": True, "recovery_available": True, "latest_request_status": latest.status if latest else None, "message": "Recovery requires verified account recovery methods; a previously used device alone is not sufficient."}
