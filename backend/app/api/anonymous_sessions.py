import hashlib
import secrets
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.session_cookies import (
    clear_session_cookie, cookie_request_origin_is_valid,
    request_session_token, require_request_session_token, set_session_cookie,
)
from app.models.anonymous_session import AnonymousSession
from app.models.session_upload_capability import SessionUploadCapability
from app.models.care import Caregiver, Person
from app.models.caregiver_intelligence import CaregiverProfile
from app.models.privacy_delivery import AuditLogEvent
from app.services.caregiver_profile_identity import ensure_caregiver_profile_for_session
from app.services.caregiver_permissions import require_caregiver_permission

router = APIRouter(prefix="/sessions", tags=["anonymous sessions"])
SESSION_TTL_DAYS = 365


class AnonymousSessionCreate(BaseModel):
    name: str = Field(default="Care recipient", min_length=1, max_length=120)
    caregiver_name: str = Field(default="Caregiver", min_length=1, max_length=120)
    date_of_birth: Optional[date] = None


@router.post("/anonymous", status_code=201)
def create_anonymous_session(
    payload: AnonymousSessionCreate,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    """Create a care recipient, anonymous caregiver, and scoped bearer capability.

    No account or email is required. The opaque token is returned once; only its
    SHA-256 digest is persisted. The token is bound to both the care recipient
    and the caregiver attribution used by legacy care-write schemas.
    """
    person_name = payload.name.strip()
    caregiver_name = payload.caregiver_name.strip() or "Caregiver"
    if not person_name:
        raise HTTPException(status_code=422, detail="name must not be blank")

    person = Person(name=person_name, date_of_birth=payload.date_of_birth)
    db.add(person)
    db.flush()

    caregiver = Caregiver(
        name=caregiver_name,
        email=None,
        relationship="Family",
        person_id=person.id,
    )
    db.add(caregiver)
    db.flush()
    caregiver_profile = ensure_caregiver_profile_for_session(
        db,
        person_id=person.id,
        session_caregiver_id=caregiver.id,
        name=caregiver_name,
        relationship=caregiver.relationship,
    )

    # The creator receives the initial server-side primary-caregiver grant.
    # All later caregivers must be explicitly invited and authorised.
    from app.models.caregiver_access import CaregiverAccessGrant
    db.add(CaregiverAccessGrant(
        person_id=person.id,
        caregiver_id=caregiver.id,
        caregiver_profile_id=caregiver_profile.id,
        role="primary",
        status="active",
        can_manage_members=True,
        granted_by_caregiver_id=caregiver.id,
    ))

    raw_token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(days=SESSION_TTL_DAYS)
    session = AnonymousSession(
        person_id=person.id,
        caregiver_id=caregiver.id,
        token_hash=hashlib.sha256(raw_token.encode("utf-8")).hexdigest(),
        expires_at=expires_at,
    )
    db.add(session)
    db.flush()  # Materialize the generated session ID before linking its audit event.
    # Record creation without ever persisting or logging the bearer token.
    db.add(AuditLogEvent(
        actor_id=caregiver.id,
        subject_id=person.id,
        person_id=person.id,
        caregiver_id=caregiver.id,
        action="anonymous_session.created",
        target_type="anonymous_session",
        target_id=session.id,
        occurred_at=datetime.now(timezone.utc),
        outcome="success",
        request_id=str(getattr(request.state, "request_id", None) or uuid.uuid4()),
        policy_version="anonymous-session-lifecycle-v1",
        record_metadata={
            "expires_at": expires_at.isoformat(),
            "token_storage": "sha256_digest_only",
        },
    ))
    db.commit()
    db.refresh(person)
    db.refresh(caregiver)

    cookie_issued = set_session_cookie(response, request, raw_token, expires_at)
    result = {
        "person": {
            "id": person.id,
            "name": person.name,
            "date_of_birth": person.date_of_birth.isoformat() if person.date_of_birth else None,
            "created_at": person.created_at.isoformat() if person.created_at else None,
        },
        "caregiver": {
            "id": caregiver.id,
            "profile_id": caregiver_profile.id,
            "name": caregiver.name,
            "relationship": caregiver.relationship,
        },
        "session_id": session.id,
        "token_type": "Bearer",
        "expires_at": expires_at.isoformat(),
        "expires_in_seconds": SESSION_TTL_DAYS * 24 * 60 * 60,
        "auth_mode": "http_only_cookie" if cookie_issued else "bearer",
    }
    if not cookie_issued:
        result["access_token"] = raw_token
    return result


@router.post("/document-upload-capability", status_code=201)
def issue_document_upload_capability(request: Request, db: Session = Depends(get_db)):
    """Mint a single-use, short-lived capability for the large-file upload proxy bypass."""
    session_id = getattr(request.state, "anonymous_session_id", None)
    token = require_request_session_token(request)
    if not session_id:
        raise HTTPException(status_code=401, detail="A valid anonymous session is required")
    now = datetime.now(timezone.utc)
    session = db.query(AnonymousSession).filter(
        AnonymousSession.id == session_id,
        AnonymousSession.revoked_at.is_(None),
        AnonymousSession.expires_at > now,
    ).with_for_update().first()
    presented_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    if not session or not secrets.compare_digest(session.token_hash, presented_hash):
        raise HTTPException(status_code=401, detail="Anonymous session is invalid or has expired")

    access_scope = getattr(request.state, "caregiver_access_scope", "full_record")
    required_permission = "view_documents" if access_scope == "documents_only" else "view_lcr"
    require_caregiver_permission(
        db,
        str(session.person_id),
        str(session.caregiver_id),
        required_permission,
        request_id=getattr(request.state, "request_id", None),
    )

    # Bound outstanding upload authority per caregiver/session and prune
    # expired capabilities opportunistically without touching live concurrent uploads.
    db.query(SessionUploadCapability).filter(
        SessionUploadCapability.session_id == session.id,
        SessionUploadCapability.expires_at <= now,
    ).delete(synchronize_session=False)
    outstanding = db.query(func.count(SessionUploadCapability.id)).filter(
        SessionUploadCapability.session_id == session.id,
        SessionUploadCapability.expires_at > now,
        SessionUploadCapability.consumed_at.is_(None),
    ).scalar() or 0
    if outstanding >= 10:
        raise HTTPException(
            status_code=429,
            detail="Too many document uploads are already being prepared. Try again shortly.",
        )

    raw_capability = secrets.token_urlsafe(32)
    expires_at = now + timedelta(seconds=120)
    db.add(SessionUploadCapability(
        session_id=str(session.id),
        person_id=str(session.person_id),
        caregiver_id=str(session.caregiver_id),
        token_hash=hashlib.sha256(raw_capability.encode("utf-8")).hexdigest(),
        expires_at=expires_at,
    ))
    db.commit()
    return {
        "upload_token": raw_capability,
        "expires_at": expires_at.isoformat(),
        "expires_in_seconds": 120,
        "purpose": "single_document_upload",
    }


@router.post("/refresh")
def refresh_anonymous_session(request: Request, response: Response, db: Session = Depends(get_db)):
    """Rotate a still-valid anonymous capability without changing record ownership."""
    session_id = getattr(request.state, "anonymous_session_id", None)
    token, authentication_source = request_session_token(request)
    if token is None:
        raise HTTPException(status_code=401, detail="A valid anonymous session is required")
    if authentication_source == "cookie" and not cookie_request_origin_is_valid(request):
        raise HTTPException(status_code=403, detail="The browser session request origin could not be verified.")
    presented_token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc)

    # Lock the session row and compare the presented capability again inside
    # the transaction. Middleware authentication alone is not sufficient:
    # another refresh may have rotated this token while this request waited.
    # Under PostgreSQL READ COMMITTED, concurrent refreshes serialize here;
    # only the request presenting the currently stored digest can rotate it.
    query = db.query(AnonymousSession).filter(
        AnonymousSession.revoked_at.is_(None),
        AnonymousSession.expires_at > now,
    )
    if session_id:
        query = query.filter(AnonymousSession.id == session_id)
    else:
        query = query.filter(AnonymousSession.token_hash == presented_token_hash)
    session = query.with_for_update().first()
    if not session or not secrets.compare_digest(session.token_hash, presented_token_hash):
        raise HTTPException(status_code=401, detail="Anonymous session is invalid or has already been refreshed")
    # A still-unexpired bearer token is not sufficient after membership
    # revocation. Revalidate the grant before rotating credentials; documents-
    # only members retain their narrow self-session capability.
    require_caregiver_permission(
        db,
        str(session.person_id),
        str(session.caregiver_id),
        "manage_own_privacy_requests",
        request_id=getattr(request.state, "request_id", None),
    )
    caregiver_profile = ensure_caregiver_profile_for_session(
        db, person_id=session.person_id, session_caregiver_id=session.caregiver_id
    )
    raw_token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(days=SESSION_TTL_DAYS)
    session.token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    session.expires_at = expires_at
    db.query(SessionUploadCapability).filter(
        SessionUploadCapability.session_id == session.id,
        SessionUploadCapability.consumed_at.is_(None),
    ).update(
        {"consumed_at": now},
        synchronize_session=False,
    )
    refreshed_at = datetime.now(timezone.utc)
    db.add(AuditLogEvent(
        actor_id=session.caregiver_id,
        subject_id=session.person_id,
        person_id=session.person_id,
        caregiver_id=session.caregiver_id,
        action="anonymous_session.refreshed",
        target_type="anonymous_session",
        target_id=session.id,
        occurred_at=refreshed_at,
        outcome="success",
        request_id=str(getattr(request.state, "request_id", None) or uuid.uuid4()),
        policy_version="anonymous-session-lifecycle-v1",
        record_metadata={"expires_at": expires_at.isoformat(), "token_rotated": True},
    ))
    db.commit()
    cookie_issued = set_session_cookie(response, request, raw_token, expires_at)
    result = {
        "session_id": session.id,
        "person_id": session.person_id,
        "caregiver_id": session.caregiver_id,
        "caregiver_profile_id": caregiver_profile.id,
        "token_type": "Bearer",
        "expires_at": expires_at.isoformat(),
        "expires_in_seconds": SESSION_TTL_DAYS * 24 * 60 * 60,
        "auth_mode": "http_only_cookie" if cookie_issued else "bearer",
    }
    if not cookie_issued:
        result["access_token"] = raw_token
    return result




@router.get("/current")
def get_current_anonymous_session(request: Request, db: Session = Depends(get_db)):
    """Return session identity without ever returning the bearer capability."""
    session_id = getattr(request.state, "anonymous_session_id", None)
    token, authentication_source = request_session_token(request)
    if token is None:
        raise HTTPException(status_code=401, detail="A valid anonymous session is required")
    if authentication_source == "cookie" and not cookie_request_origin_is_valid(request):
        raise HTTPException(status_code=403, detail="The browser session request origin could not be verified.")
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc)
    query = db.query(AnonymousSession).filter(
        AnonymousSession.revoked_at.is_(None),
        AnonymousSession.expires_at > now,
    )
    if session_id:
        query = query.filter(AnonymousSession.id == session_id)
    else:
        query = query.filter(AnonymousSession.token_hash == token_hash)
    session = query.first()
    if not session or not secrets.compare_digest(session.token_hash, token_hash):
        raise HTTPException(status_code=401, detail="Anonymous session is invalid or has expired")
    person = db.query(Person).filter(Person.id == session.person_id).one_or_none()
    caregiver = db.query(Caregiver).filter(Caregiver.id == session.caregiver_id).one_or_none()
    profile = db.query(CaregiverProfile).filter(
        CaregiverProfile.person_id == session.person_id,
        CaregiverProfile.session_caregiver_id == session.caregiver_id,
    ).one_or_none()
    if person is None or caregiver is None or profile is None:
        raise HTTPException(status_code=401, detail="Anonymous session identity is unavailable")
    session_expires_at = session.expires_at
    if session_expires_at.tzinfo is None:
        session_expires_at = session_expires_at.replace(tzinfo=timezone.utc)
    return {
        "person": {
            "id": person.id,
            "name": person.name,
            "date_of_birth": person.date_of_birth.isoformat() if person.date_of_birth else None,
            "created_at": person.created_at.isoformat() if person.created_at else None,
        },
        "caregiver": {
            "id": caregiver.id,
            "profile_id": profile.id,
            "name": caregiver.name,
            "relationship": caregiver.relationship,
        },
        "session_id": session.id,
        "expires_at": session_expires_at.isoformat(),
        "expires_in_seconds": max(0, int((session_expires_at - now).total_seconds())),
        "auth_mode": "http_only_cookie" if authentication_source == "cookie" else "bearer",
    }


@router.post("/revoke")
def revoke_anonymous_session(request: Request, response: Response, db: Session = Depends(get_db)):
    """Revoke the current bearer capability without deleting its care record."""
    session_id = getattr(request.state, "anonymous_session_id", None)
    token, authentication_source = request_session_token(request)
    if token is None:
        raise HTTPException(status_code=401, detail="A valid anonymous session is required")
    if authentication_source == "cookie" and not cookie_request_origin_is_valid(request):
        raise HTTPException(status_code=403, detail="The browser session request origin could not be verified.")
    presented_token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()

    # Middleware authentication is only an initial check. Lock and compare
    # the currently stored digest again so a request authenticated with an
    # older token cannot revoke a token that was rotated while it waited.
    query = db.query(AnonymousSession).filter(
        AnonymousSession.revoked_at.is_(None),
    )
    if session_id:
        query = query.filter(AnonymousSession.id == session_id)
    else:
        query = query.filter(AnonymousSession.token_hash == presented_token_hash)
    session = query.with_for_update().first()
    if not session or not secrets.compare_digest(
        session.token_hash, presented_token_hash
    ):
        raise HTTPException(status_code=401, detail="Anonymous session is invalid or has already been refreshed")
    revoked_at = datetime.now(timezone.utc)
    session.revoked_at = revoked_at
    db.query(SessionUploadCapability).filter(
        SessionUploadCapability.session_id == session.id,
        SessionUploadCapability.consumed_at.is_(None),
    ).update(
        {"consumed_at": revoked_at},
        synchronize_session=False,
    )
    db.add(AuditLogEvent(
        actor_id=session.caregiver_id,
        subject_id=session.person_id,
        person_id=session.person_id,
        caregiver_id=session.caregiver_id,
        action="anonymous_session.revoked",
        target_type="anonymous_session",
        target_id=session.id,
        occurred_at=revoked_at,
        outcome="success",
        request_id=str(getattr(request.state, "request_id", None) or uuid.uuid4()),
        policy_version="anonymous-session-lifecycle-v1",
        record_metadata={"reason": "self_service_revocation"},
    ))
    db.commit()
    clear_session_cookie(response, request)
    return {"revoked": True, "care_record_retained": True}
