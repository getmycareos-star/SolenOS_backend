import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.session_cookies import set_session_cookie
from app.models.anonymous_session import AnonymousSession
from app.models.care import Caregiver
from app.models.caregiver_account import CaregiverAccount
from app.models.caregiver_access import CaregiverAccessGrant, CaregiverInvitation, CaregiverResponsibilityTransfer, CaregiverPrimaryTransfer
from app.models.caregiver_intelligence import CaregiverProfile, CaregiverResponsibility, CaregiverHandoff
from app.models.open_loop import OpenLoopRecord, OpenLoopEvent
from app.models.open_loop_intelligence import OpenLoopIntelligence
from app.services.task_context_engine import seed_task_context_contract
from app.models.reminder import CareReminder
from app.models.action import Action
from app.models.privacy_delivery import AuditLogEvent
from app.core.caregiver_enums import ResponsibilityAcceptanceStatus, ResponsibilityStatus, HandoffAcceptanceStatus
from app.services.caregiver_profile_identity import ensure_caregiver_profile_for_session
from app.api.accounts import _hash_password, _validate_email
from app.services.caregiver_permissions import CAREGIVER_PERMISSION_KEYS, DEFAULT_FAMILY_PERMISSIONS, caregiver_has_permission, require_caregiver_permission

router = APIRouter(prefix="/caregiver-access", tags=["caregiver access"])
SESSION_TTL_DAYS = 365


def _related_record_version_is_stale(source_snapshot: dict | None, current_version: int | None) -> bool:
    """Fail closed when an assignment proposal's linked record version changed."""
    if not isinstance(source_snapshot, dict):
        return False
    expected_version = source_snapshot.get("related_record_version")
    if expected_version is None:
        return False
    try:
        return int(expected_version) != int(current_version or 1)
    except (TypeError, ValueError, OverflowError):
        return True


def _delegable_invitation_permissions(inviter_grant: CaregiverAccessGrant) -> list[str]:
    """Never delegate care-data permissions the inviting caregiver does not hold."""
    permissions = getattr(inviter_grant, "permissions", None)
    if not isinstance(permissions, (list, tuple, set, frozenset)) or any(
        not isinstance(item, str) for item in permissions
    ):
        raise HTTPException(
            status_code=403,
            detail="This caregiver cannot delegate access with the current membership permissions.",
        )
    return sorted(set(DEFAULT_FAMILY_PERMISSIONS).intersection(permissions))


def _invitation_permissions_remain_authorized(
    invitation_permissions,
    inviter_grant: CaregiverAccessGrant,
) -> bool:
    """An invitation cannot outlive the delegator's authority over its permissions."""
    if not isinstance(invitation_permissions, (list, tuple, set, frozenset)):
        return False
    if any(not isinstance(item, str) for item in invitation_permissions):
        return False
    try:
        currently_delegable = set(_delegable_invitation_permissions(inviter_grant))
    except HTTPException:
        return False
    return set(invitation_permissions).issubset(currently_delegable)


class InvitationCreate(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    expires_in_days: int = Field(default=7, ge=1, le=7)


class InvitationAccept(BaseModel):
    token: str = Field(min_length=32, max_length=200)
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=12, max_length=256)
    name: str = Field(min_length=1, max_length=120)

class AccessScopeUpdate(BaseModel):
    access_scope: str = Field(pattern="^(full_record|documents_only)$")


class MembershipStatusUpdate(BaseModel):
    status: str = Field(pattern="^(active|suspended)$")


def _audit_event(actor_id: str | None, person_id: str, action: str, target_type: str, target_id: str, metadata: dict | None = None):
    return AuditLogEvent(
        actor_id=actor_id or "unknown_actor",
        subject_id=person_id,
        person_id=person_id,
        caregiver_id=actor_id,
        action=action,
        target_type=target_type,
        target_id=target_id,
        occurred_at=datetime.now(timezone.utc),
        outcome="success",
        request_id=secrets.token_hex(16),
        policy_version="caregiver-access-v1",
        record_metadata=metadata or {},
    )


def _actor_scope(request: Request, db: Session) -> tuple[str, str]:
    # Resolve the actor from the bearer capability at the route boundary.
    # Middleware request.state is useful context, but access-management routes
    # must remain correct even when mounted through a router that does not
    # preserve that state object.
    scheme, _, raw_token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not raw_token.strip():
        raise HTTPException(status_code=401, detail="A valid care-record session is required")
    token_hash = hashlib.sha256(raw_token.strip().encode("utf-8")).hexdigest()
    # Serialize privileged access-management mutations with session/grant
    # revocation. A request that wins the row lock completes before revocation;
    # a request that waits must re-evaluate the active predicates after it.
    session = db.query(AnonymousSession).filter(
        AnonymousSession.token_hash == token_hash,
        AnonymousSession.revoked_at.is_(None),
        AnonymousSession.expires_at > datetime.now(timezone.utc),
    ).with_for_update().first()
    if session is None:
        raise HTTPException(status_code=401, detail="Caregiver session is invalid or expired")
    grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == session.person_id,
        CaregiverAccessGrant.caregiver_id == session.caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).with_for_update().first()
    if grant is None:
        raise HTTPException(status_code=403, detail="This caregiver no longer has access to this care record.")
    require_caregiver_permission(db, str(session.person_id), str(session.caregiver_id), "manage_members")
    return str(session.person_id), str(session.caregiver_id)


@router.get("/members")
def list_members(request: Request, db: Session = Depends(get_db)):
    person_id, _actor_id = _actor_scope(request, db)
    grants = (
        db.query(CaregiverAccessGrant, CaregiverProfile)
        .outerjoin(CaregiverProfile, CaregiverProfile.id == CaregiverAccessGrant.caregiver_profile_id)
        .filter(CaregiverAccessGrant.person_id == person_id)
        .order_by(CaregiverAccessGrant.granted_at.asc())
        .all()
    )
    return [{
        "caregiver_id": grant.caregiver_id,
        "caregiver_profile_id": grant.caregiver_profile_id,
        "name": profile.name if profile else "Caregiver",
        "email": profile.email if profile else None,
        "role": grant.role,
        "access_scope": grant.access_scope or "full_record",
        "status": grant.status,
        "can_manage_members": bool(grant.can_manage_members),
        "permissions": sorted(grant.permissions or []),
        "granted_at": grant.granted_at.isoformat() if grant.granted_at else None,
        "revoked_at": grant.revoked_at.isoformat() if grant.revoked_at else None,
    } for grant, profile in grants]



def _full_access_scope(request: Request, db: Session) -> tuple[str, str]:
    person_id = getattr(request.state, "scoped_person_id", None)
    caregiver_id = getattr(request.state, "scoped_caregiver_id", None)
    if not person_id or not caregiver_id:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise HTTPException(status_code=401, detail="A valid care-record session is required")
        token_hash = hashlib.sha256(token.strip().encode("utf-8")).hexdigest()
        session = db.query(AnonymousSession).filter(
            AnonymousSession.token_hash == token_hash,
            AnonymousSession.revoked_at.is_(None),
            AnonymousSession.expires_at > datetime.now(timezone.utc),
        ).first()
        if session is None:
            raise HTTPException(status_code=401, detail="Caregiver session is invalid or expired")
        person_id, caregiver_id = session.person_id, session.caregiver_id
    grant = db.query(CaregiverAccessGrant.id).filter(
        CaregiverAccessGrant.person_id == str(person_id),
        CaregiverAccessGrant.caregiver_id == str(caregiver_id),
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
        CaregiverAccessGrant.access_scope == "full_record",
    ).first()
    if grant is None:
        raise HTTPException(status_code=403, detail="Full care-record access is required")
    # This directory is used to assign care responsibilities. Full-record
    # scope alone is not an operation grant; require the corresponding SCAL
    # capability before exposing other caregivers' identities and eligibility.
    require_caregiver_permission(db, str(person_id), str(caregiver_id), "manage_responsibilities")
    return str(person_id), str(caregiver_id)


@router.get("/assignable-members")
def list_assignable_members(request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _full_access_scope(request, db)
    own_grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == str(person_id),
        CaregiverAccessGrant.caregiver_id == str(caregiver_id),
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
        CaregiverAccessGrant.access_scope == "full_record",
    ).first()
    if own_grant is None:
        raise HTTPException(status_code=403, detail="Full care-record access is required")
    rows = (
        db.query(CaregiverAccessGrant, CaregiverProfile)
        .outerjoin(CaregiverProfile, CaregiverProfile.id == CaregiverAccessGrant.caregiver_profile_id)
        .filter(
            CaregiverAccessGrant.person_id == str(person_id),
            CaregiverAccessGrant.status == "active",
            CaregiverAccessGrant.revoked_at.is_(None),
            CaregiverAccessGrant.access_scope == "full_record",
        )
        .order_by(CaregiverAccessGrant.granted_at.asc())
        .all()
    )
    return [{
        "caregiver_id": grant.caregiver_id,
        "is_current": str(grant.caregiver_id) == str(caregiver_id),
        "name": profile.name if profile and profile.name else "Caregiver",
        "role": grant.role,
        "can_complete_assigned_reminders": caregiver_has_permission(grant, "complete_assigned_reminders"),
    } for grant, profile in rows]


@router.post("/invitations", status_code=201)
def create_invitation(payload: InvitationCreate, request: Request, db: Session = Depends(get_db)):
    person_id, actor_id = _actor_scope(request, db)
    email = _validate_email(payload.email)
    if db.query(CaregiverAccessGrant).join(
        CaregiverProfile, CaregiverProfile.id == CaregiverAccessGrant.caregiver_profile_id
    ).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.status == "active",
        CaregiverProfile.email == email,
    ).first():
        raise HTTPException(status_code=409, detail="This email already has access to the care record.")

    # The database partial unique index covers every pending row, including
    # expired-but-not-yet-transitioned invitations. Retire those rows before
    # checking for an active invitation so a recipient can be re-invited after
    # expiry without weakening the uniqueness invariant.
    expired_pending = db.query(CaregiverInvitation).filter(
        CaregiverInvitation.person_id == person_id,
        CaregiverInvitation.email_normalized == email,
        CaregiverInvitation.status == "pending",
        CaregiverInvitation.expires_at <= datetime.now(timezone.utc),
    ).with_for_update().all()
    for expired_invitation in expired_pending:
        expired_invitation.status = "expired"
        db.add(_audit_event(
            actor_id,
            person_id,
            "caregiver.invitation.expired",
            "caregiver_invitation",
            expired_invitation.id,
            {"reason": "expired_before_recipient_reinvitation"},
        ))

    pending = db.query(CaregiverInvitation).filter(
        CaregiverInvitation.person_id == person_id,
        CaregiverInvitation.email_normalized == email,
        CaregiverInvitation.status == "pending",
        CaregiverInvitation.expires_at > datetime.now(timezone.utc),
    ).first()
    if pending:
        raise HTTPException(status_code=409, detail="An active invitation already exists for this email address.")

    inviter_grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id == actor_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).with_for_update().first()
    if inviter_grant is None:
        raise HTTPException(status_code=403, detail="An active membership is required to invite a caregiver.")
    delegated_permissions = _delegable_invitation_permissions(inviter_grant)

    raw_token = secrets.token_urlsafe(32)
    invitation = CaregiverInvitation(
        person_id=person_id,
        email_normalized=email,
        token_hash=hashlib.sha256(raw_token.encode("utf-8")).hexdigest(),
        invited_by_caregiver_id=actor_id,
        role="family",
        permissions=delegated_permissions,
        status="pending",
        expires_at=datetime.now(timezone.utc) + timedelta(days=payload.expires_in_days),
    )
    db.add(invitation)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        constraint_name = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
        if constraint_name == "uq_caregiver_invitation_pending_recipient":
            raise HTTPException(
                status_code=409,
                detail="An active invitation already exists for this email address.",
            ) from exc
        raise
    db.add(_audit_event(actor_id, person_id, "caregiver.invitation.created", "caregiver_invitation", invitation.id, {"recipient_email": email, "expires_at": invitation.expires_at.isoformat()}))
    db.commit()
    db.refresh(invitation)
    # The caller must deliver this secret through a trusted channel. SolenOS
    # does not claim that an email was sent; no delivery provider is invoked here.
    return {
        "invitation_id": invitation.id,
        "email": invitation.email_normalized,
        "status": invitation.status,
        "expires_at": invitation.expires_at.isoformat(),
        "invitation_token": raw_token,
        "delivery_status": "not_sent",
    }


@router.post("/invitations/accept", status_code=201)
def accept_invitation(payload: InvitationAccept, request: Request, response: Response, db: Session = Depends(get_db)):
    email = _validate_email(payload.email)
    token_hash = hashlib.sha256(payload.token.strip().encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc)
    invitation = db.query(CaregiverInvitation).filter(
        CaregiverInvitation.token_hash == token_hash,
        CaregiverInvitation.status == "pending",
        CaregiverInvitation.revoked_at.is_(None),
    ).with_for_update().first()
    if invitation is None:
        raise HTTPException(status_code=404, detail="This invitation is invalid, revoked or already used.")
    expiry = invitation.expires_at
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    if expiry <= now:
        invitation.status = "expired"
        db.commit()
        raise HTTPException(status_code=410, detail="This invitation has expired.")
    if not secrets.compare_digest(invitation.email_normalized, email):
        raise HTTPException(status_code=403, detail="This invitation was issued to a different email address.")
    inviter_grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == invitation.person_id,
        CaregiverAccessGrant.caregiver_id == invitation.invited_by_caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
        CaregiverAccessGrant.can_manage_members.is_(True),
        CaregiverAccessGrant.role == "primary",
    ).with_for_update().first()
    if (
        inviter_grant is None
        or not caregiver_has_permission(inviter_grant, "manage_members")
        or not _invitation_permissions_remain_authorized(
            invitation.permissions, inviter_grant
        )
    ):
        invitation.status = "revoked"
        invitation.revoked_at = now
        db.commit()
        raise HTTPException(status_code=410, detail="This invitation is no longer authorised. Ask an active care-record administrator for a new invitation.")
    if db.query(CaregiverAccount).filter(CaregiverAccount.email_normalized == email).first():
        raise HTTPException(status_code=409, detail="An account already uses this email address.")
    if db.query(Caregiver).filter(Caregiver.email == email).first():
        raise HTTPException(status_code=409, detail="This email is already linked to a caregiver identity.")

    caregiver = Caregiver(
        name=payload.name.strip(),
        email=email,
        relationship="Family",
        person_id=invitation.person_id,
    )
    db.add(caregiver)
    db.flush()
    profile = ensure_caregiver_profile_for_session(
        db,
        person_id=invitation.person_id,
        session_caregiver_id=caregiver.id,
        name=caregiver.name,
        relationship=caregiver.relationship,
        email=email,
    )
    account = CaregiverAccount(
        email_normalized=email,
        password_hash=_hash_password(payload.password),
        person_id=invitation.person_id,
        caregiver_id=caregiver.id,
    )
    db.add(account)
    db.flush()  # Assign the account primary key before linking the new session.
    grant = CaregiverAccessGrant(
        person_id=invitation.person_id,
        caregiver_id=caregiver.id,
        caregiver_profile_id=profile.id,
        role=invitation.role,
        permissions=list(invitation.permissions if invitation.permissions is not None else DEFAULT_FAMILY_PERMISSIONS),
        status="active",
        can_manage_members=False,
        granted_by_caregiver_id=invitation.invited_by_caregiver_id,
    )
    raw_session_token = secrets.token_urlsafe(32)
    expires_at = now + timedelta(days=SESSION_TTL_DAYS)
    session = AnonymousSession(
        person_id=invitation.person_id,
        caregiver_id=caregiver.id,
        account_id=account.id,
        token_hash=hashlib.sha256(raw_session_token.encode("utf-8")).hexdigest(),
        expires_at=expires_at,
    )
    invitation.status = "accepted"
    invitation.accepted_at = now
    invitation.accepted_caregiver_id = caregiver.id
    db.add_all([grant, session])
    db.add(_audit_event(caregiver.id, invitation.person_id, "caregiver.invitation.accepted", "caregiver_invitation", invitation.id, {"caregiver_id": caregiver.id, "role": invitation.role}))
    db.commit()
    cookie_issued = set_session_cookie(response, request, raw_session_token, expires_at)
    result = {
        "accepted": True,
        "person_id": invitation.person_id,
        "caregiver_id": caregiver.id,
        "caregiver_profile_id": profile.id,
        "account": {"email": email},
        "session_id": session.id,
        "token_type": "Bearer",
        "expires_at": expires_at.isoformat(),
        "access_scope": "family_care_record",
        "auth_mode": "http_only_cookie" if cookie_issued else "bearer",
    }
    if not cookie_issued:
        result["access_token"] = raw_session_token
    return result


@router.delete("/invitations/{invitation_id}")
def revoke_invitation(invitation_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, _actor_id = _actor_scope(request, db)
    invitation = db.query(CaregiverInvitation).filter(
        CaregiverInvitation.id == invitation_id,
        CaregiverInvitation.person_id == person_id,
        CaregiverInvitation.status == "pending",
    ).with_for_update().first()
    if invitation is None:
        raise HTTPException(status_code=404, detail="Pending invitation not found.")
    invitation.status = "revoked"
    invitation.revoked_at = datetime.now(timezone.utc)
    db.add(_audit_event(_actor_id, person_id, "caregiver.invitation.revoked", "caregiver_invitation", invitation.id))
    db.commit()
    return {"revoked": True, "invitation_id": invitation.id}



@router.patch("/members/{caregiver_id}/access-scope")
def update_member_access_scope(
    caregiver_id: str,
    payload: AccessScopeUpdate,
    request: Request,
    db: Session = Depends(get_db),
):
    person_id, actor_id = _actor_scope(request, db)
    grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id == caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).with_for_update().first()
    if grant is None:
        raise HTTPException(status_code=404, detail="Active caregiver access was not found.")
    if grant.role == "primary" and payload.access_scope != "full_record":
        raise HTTPException(status_code=409, detail="The primary caregiver must retain full care-record access.")
    grant.access_scope = payload.access_scope
    grant.updated_at = datetime.now(timezone.utc)
    db.add(_audit_event(actor_id, person_id, "caregiver.access_scope.updated", "caregiver_access_grant", grant.id, {
        "caregiver_id": caregiver_id,
        "access_scope": payload.access_scope,
    }))
    db.commit()
    return {"updated": True, "caregiver_id": caregiver_id, "access_scope": grant.access_scope}

class MembershipPermissionsUpdate(BaseModel):
    permissions: list[str] = Field(default_factory=list)


@router.patch("/members/{caregiver_id}/permissions")
def update_member_permissions(
    caregiver_id: str,
    payload: MembershipPermissionsUpdate,
    request: Request,
    db: Session = Depends(get_db),
):
    person_id, actor_id = _actor_scope(request, db)
    requested = set(payload.permissions)
    if requested - CAREGIVER_PERMISSION_KEYS:
        raise HTTPException(status_code=422, detail="One or more caregiver permissions are not recognised.")
    grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id == caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).with_for_update().first()
    if grant is None:
        raise HTTPException(status_code=404, detail="Active caregiver access was not found.")
    if grant.role == "primary" or grant.can_manage_members:
        raise HTTPException(status_code=409, detail="Primary care-record administration cannot be reassigned through ordinary permissions.")
    current_permissions = set(grant.permissions or [])
    if (
        "complete_assigned_reminders" in current_permissions
        and "complete_assigned_reminders" not in requested
    ):
        open_assigned_count = db.query(CareReminder.id).filter(
            CareReminder.person_id == person_id,
            CareReminder.assigned_to_caregiver_id == caregiver_id,
            CareReminder.status == "open",
        ).count()
        if open_assigned_count:
            raise HTTPException(
                status_code=409,
                detail="Reassign or close this caregiver's open reminders before removing their completion permission.",
            )
    grant.permissions = sorted(requested)
    grant.updated_at = datetime.now(timezone.utc)
    db.add(_audit_event(
        actor_id, person_id, "caregiver.permissions.updated",
        "caregiver_access_grant", grant.id,
        {"caregiver_id": caregiver_id, "permissions": sorted(requested)},
    ))
    db.commit()
    return {"updated": True, "caregiver_id": caregiver_id, "permissions": sorted(requested)}


@router.patch("/members/{caregiver_id}/status")
def update_member_status(
    caregiver_id: str,
    payload: MembershipStatusUpdate,
    request: Request,
    db: Session = Depends(get_db),
):
    person_id, actor_id = _actor_scope(request, db)
    if str(caregiver_id) == actor_id:
        raise HTTPException(status_code=409, detail="An administrator cannot suspend or restore their own access here.")
    grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id == caregiver_id,
        CaregiverAccessGrant.status.in_(("active", "suspended")),
    ).with_for_update().first()
    if grant is None:
        raise HTTPException(status_code=404, detail="Caregiver membership was not found.")
    if grant.role == "primary" and payload.status != "active":
        raise HTTPException(status_code=409, detail="Transfer primary caregiver authority before suspending this member.")
    if grant.status == payload.status:
        return {"updated": False, "caregiver_id": caregiver_id, "status": grant.status, "sessions_revoked": False}
    now = datetime.now(timezone.utc)
    grant.status = payload.status
    grant.updated_at = now
    sessions_revoked = False
    if payload.status == "suspended":
        db.query(AnonymousSession).filter(
            AnonymousSession.person_id == person_id,
            AnonymousSession.caregiver_id == caregiver_id,
            AnonymousSession.revoked_at.is_(None),
        ).update({AnonymousSession.revoked_at: now}, synchronize_session=False)
        sessions_revoked = True
    db.add(_audit_event(
        actor_id,
        person_id,
        "caregiver.access.suspended" if payload.status == "suspended" else "caregiver.access.restored",
        "caregiver_access_grant",
        grant.id,
        {"caregiver_id": caregiver_id, "status": payload.status, "sessions_revoked": sessions_revoked},
    ))
    db.commit()
    return {
        "updated": True,
        "caregiver_id": caregiver_id,
        "status": grant.status,
        "sessions_revoked": sessions_revoked,
        "reauthentication_required": payload.status == "active",
    }


@router.delete("/members/{caregiver_id}")
def revoke_member_access(caregiver_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, actor_id = _actor_scope(request, db)
    if str(caregiver_id) == actor_id:
        raise HTTPException(status_code=409, detail="An administrator cannot revoke their own access through this operation.")
    grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id == caregiver_id,
        CaregiverAccessGrant.status.in_(("active", "suspended")),
    ).with_for_update().first()
    if grant is None:
        raise HTTPException(status_code=404, detail="Active caregiver access was not found.")
    now = datetime.now(timezone.utc)
    grant.status = "revoked"
    grant.revoked_at = now
    db.query(AnonymousSession).filter(
        AnonymousSession.person_id == person_id,
        AnonymousSession.caregiver_id == caregiver_id,
        AnonymousSession.revoked_at.is_(None),
    ).update({AnonymousSession.revoked_at: now}, synchronize_session=False)
    # Revocation removes access, not historical ownership. Capture every still-active
    # responsibility before committing so the administrator can explicitly reassign
    # it. Never transfer or close these records as a side effect of access removal.
    caregiver_profile = db.query(CaregiverProfile).filter(
        CaregiverProfile.person_id == person_id,
        CaregiverProfile.session_caregiver_id == caregiver_id,
    ).first()
    responsibility_rows = []
    if caregiver_profile is not None:
        responsibility_rows = db.query(CaregiverResponsibility).filter(
            CaregiverResponsibility.person_id == person_id,
            CaregiverResponsibility.caregiver_id == caregiver_profile.id,
            CaregiverResponsibility.status.in_((
                ResponsibilityStatus.ACTIVE,
                ResponsibilityStatus.JOINT,
                ResponsibilityStatus.TEMPORARY,
            )),
        ).order_by(CaregiverResponsibility.effective_start.asc(), CaregiverResponsibility.id.asc()).with_for_update().all()
    open_loop_rows = db.query(OpenLoopRecord).filter(
        OpenLoopRecord.person_id == person_id,
        OpenLoopRecord.assigned_caregiver_id == caregiver_id,
        OpenLoopRecord.status.notin_(("closed", "cancelled", "canceled", "withdrawn")),
    ).order_by(OpenLoopRecord.created_at.asc(), OpenLoopRecord.id.asc()).with_for_update().all()
    reminder_rows = db.query(CareReminder).filter(
        CareReminder.person_id == person_id,
        CareReminder.assigned_to_caregiver_id == caregiver_id,
        CareReminder.status == "open",
    ).order_by(CareReminder.created_at.asc(), CareReminder.id.asc()).with_for_update().all()
    pending_reminder_transfers = []
    if caregiver_profile is not None:
        pending_recipient_transfers = db.query(CaregiverResponsibilityTransfer).filter(
            CaregiverResponsibilityTransfer.person_id == person_id,
            CaregiverResponsibilityTransfer.to_caregiver_profile_id == caregiver_profile.id,
            CaregiverResponsibilityTransfer.status == "pending",
        ).order_by(CaregiverResponsibilityTransfer.created_at.asc(), CaregiverResponsibilityTransfer.id.asc()).with_for_update().all()

    affected_responsibilities = [
        {
            "record_type": "caregiver_responsibility",
            "record_id": str(item.id),
            "responsibility_type": item.responsibility_type,
            "scope": item.scope,
            "status": getattr(item.status, "value", item.status),
            "acceptance_status": getattr(item.acceptance_status, "value", item.acceptance_status),
            "requires_explicit_reassignment": True,
        }
        for item in responsibility_rows
    ]
    affected_responsibilities.extend(
        {
            "record_type": "open_loop",
            "record_id": str(item.id),
            "title": item.title,
            "status": item.status,
            "requires_explicit_reassignment": True,
        }
        for item in open_loop_rows
    )
    affected_responsibilities.extend(
        {
            "record_type": "care_reminder",
            "record_id": str(item.id),
            "title": item.title,
            "status": item.status,
            "requires_explicit_reassignment": True,
        }
        for item in reminder_rows
    )
    for transfer in pending_recipient_transfers:
        transfer.status = "stale"
        transfer.stale_at = now
        transfer.stale_reason = "The proposed recipient's care-record access was revoked before accepting this responsibility transfer."
        record_type = transfer.related_record_type or "caregiver_responsibility"
        record_id = transfer.related_record_id or transfer.source_responsibility_id
        requires_new_owner = True
        item = {
            "record_type": record_type,
            "record_id": str(record_id),
            "status": "awaiting_acceptance_recipient_revoked",
            "transfer_id": str(transfer.id),
        }
        if record_type == "care_reminder":
            linked_reminder = db.query(CareReminder).filter(
                CareReminder.id == record_id,
                CareReminder.person_id == person_id,
            ).first()
            item["title"] = linked_reminder.title if linked_reminder else "Care reminder"
            requires_new_owner = linked_reminder is None or linked_reminder.assigned_to_caregiver_id is None
        elif record_type == "open_loop":
            linked_loop = db.query(OpenLoopRecord).filter(
                OpenLoopRecord.id == record_id,
                OpenLoopRecord.person_id == person_id,
            ).first()
            item["title"] = linked_loop.title if linked_loop else "Care follow-up"
            requires_new_owner = linked_loop is None or linked_loop.assigned_caregiver_id is None
        else:
            source = db.query(CaregiverResponsibility).filter(
                CaregiverResponsibility.id == transfer.source_responsibility_id,
                CaregiverResponsibility.person_id == person_id,
            ).first()
            source_status = getattr(source.status, "value", source.status) if source else None
            requires_new_owner = source is None or source_status in {"unassigned", "gap", "ambiguous", "conflicting"}
        item["requires_explicit_reassignment"] = requires_new_owner
        item["ownership_retained"] = not requires_new_owner
        affected_responsibilities.append(item)
    db.add(_audit_event(
        actor_id,
        person_id,
        "caregiver.access.revoked",
        "caregiver_access_grant",
        grant.id,
        {
            "caregiver_id": caregiver_id,
            "sessions_revoked": True,
            "responsibilities_requiring_reassignment": len(affected_responsibilities),
            "responsibility_ids": [item["record_id"] for item in affected_responsibilities],
            "responsibility_refs": [
                {"record_type": item["record_type"], "record_id": item["record_id"]}
                for item in affected_responsibilities
            ],
            "ownership_transferred": False,
            "responsibilities_completed": False,
        },
    ))
    db.commit()
    return {
        "revoked": True,
        "caregiver_id": caregiver_id,
        "sessions_revoked": True,
        "responsibilities_requiring_reassignment": affected_responsibilities,
        "reassignment_required": bool(affected_responsibilities),
        "ownership_transferred": False,
    }


class ResponsibilityReconfirmation(BaseModel):
    """Caregiver-authored confirmation of an existing legacy responsibility."""
    confirmation: str = Field(min_length=3, max_length=1000)

    @field_validator("confirmation")
    @classmethod
    def nonblank_confirmation(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if len(cleaned) < 3:
            raise ValueError("A short confirmation is required")
        return cleaned


class ResponsibilityTransferComplete(BaseModel):
    completion_evidence: str = Field(min_length=3, max_length=2000)

    @field_validator("completion_evidence")
    @classmethod
    def nonblank_completion_evidence(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if len(cleaned) < 3:
            raise ValueError("Completion evidence is required")
        return cleaned


class ResponsibilityTransferCreate(BaseModel):
    source_responsibility_id: str = Field(min_length=1, max_length=160)
    to_caregiver_profile_id: str = Field(min_length=1, max_length=160)
    related_record_type: str | None = Field(default=None, max_length=40)
    related_record_id: str | None = Field(default=None, max_length=160)
    reason: str | None = Field(default=None, max_length=1000)


class ResponsibilityTransferReject(BaseModel):
    reason: str | None = Field(default=None, min_length=3, max_length=1000)

    @field_validator("reason")
    @classmethod
    def nonblank_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = " ".join(value.split())
        if len(cleaned) < 3:
            raise ValueError("A short reason is required")
        return cleaned


def _responsibility_transfer_source_snapshot(source: CaregiverResponsibility) -> dict:
    def normalized(value):
        if value is None:
            return None
        enum_value = getattr(value, "value", None)
        if enum_value is not None:
            return str(enum_value)
        if hasattr(value, "isoformat"):
            return value.isoformat()
        return value

    fields = (
        "id", "person_id", "caregiver_id", "responsibility_type", "scope",
        "effective_start", "effective_end", "status", "acceptance_status",
        "assignment_source", "is_joint", "joint_with_caregiver_id",
        "schedule_pattern", "provenance", "version", "updated_at",
    )
    return {field: normalized(getattr(source, field, None)) for field in fields}


def _responsibility_transfer_source_fingerprint(source: CaregiverResponsibility) -> str:
    canonical = json.dumps(
        _responsibility_transfer_source_snapshot(source),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _current_profile(request: Request, db: Session) -> tuple[str, str, CaregiverProfile]:
    # Resolve the bearer session at the route boundary when request.state was
    # not propagated by the outer HTTP middleware.
    person_id, caregiver_id = _full_access_scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    try:
        profile = ensure_caregiver_profile_for_session(
            db, person_id=person_id, session_caregiver_id=caregiver_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="Caregiver identity is not linked to this care record") from exc
    return person_id, caregiver_id, profile


@router.post("/responsibilities/{responsibility_id}/confirm")
def confirm_legacy_responsibility(
    responsibility_id: str,
    payload: ResponsibilityReconfirmation,
    request: Request,
    db: Session = Depends(get_db),
):
    """Let only the recorded caregiver explicitly accept an unconfirmed legacy duty.

    This changes acceptance provenance only; it does not change assignment,
    schedule, scope, or assert that any care task has been completed.
    """
    person_id, session_caregiver_id, profile = _current_profile(request, db)
    require_caregiver_permission(db, person_id, session_caregiver_id, "manage_responsibilities")
    responsibility = db.query(CaregiverResponsibility).filter(
        CaregiverResponsibility.id == responsibility_id,
        CaregiverResponsibility.person_id == person_id,
        CaregiverResponsibility.caregiver_id == profile.id,
    ).with_for_update().first()
    if responsibility is None:
        raise HTTPException(status_code=404, detail="The responsibility assigned to this caregiver was not found.")
    status = getattr(responsibility.status, "value", responsibility.status)
    acceptance = getattr(responsibility.acceptance_status, "value", responsibility.acceptance_status)
    if status not in {"active", "joint", "temporary"}:
        raise HTTPException(status_code=409, detail="Only a current responsibility can be confirmed.")
    if acceptance == ResponsibilityAcceptanceStatus.EXPLICIT.value:
        raise HTTPException(status_code=409, detail="This responsibility has already been explicitly confirmed.")
    if acceptance == ResponsibilityAcceptanceStatus.REJECTED.value:
        raise HTTPException(status_code=409, detail="A declined responsibility cannot be confirmed. Review and reassign it instead.")
    now = datetime.now(timezone.utc)
    previous_acceptance = acceptance or ResponsibilityAcceptanceStatus.UNKNOWN.value
    responsibility.acceptance_status = ResponsibilityAcceptanceStatus.EXPLICIT
    responsibility.assignment_source = "caregiver_reconfirmed"
    prior_provenance = (responsibility.provenance or "").strip()
    confirmation_record = (
        f"Explicitly confirmed by assigned caregiver {session_caregiver_id} "
        f"at {now.isoformat()}: {payload.confirmation}"
    )
    responsibility.provenance = (
        f"{prior_provenance}\n{confirmation_record}" if prior_provenance else confirmation_record
    )
    db.add(_audit_event(
        session_caregiver_id,
        person_id,
        "caregiver.responsibility.reconfirmed",
        "caregiver_responsibility",
        responsibility.id,
        {
            "previous_acceptance_status": previous_acceptance,
            "new_acceptance_status": ResponsibilityAcceptanceStatus.EXPLICIT.value,
            "confirmation": payload.confirmation,
            "assignment_unchanged": True,
            "completion_claimed": False,
        },
    ))
    db.commit()
    db.refresh(responsibility)
    return {
        "confirmed": True,
        "responsibility_id": responsibility.id,
        "caregiver_profile_id": responsibility.caregiver_id,
        "acceptance_status": getattr(responsibility.acceptance_status, "value", responsibility.acceptance_status),
        "assignment_source": responsibility.assignment_source,
        "confirmed_at": now.isoformat(),
        "completion_claimed": False,
    }


@router.post("/responsibility-transfers", status_code=201)
def create_responsibility_transfer(
    payload: ResponsibilityTransferCreate,
    request: Request,
    db: Session = Depends(get_db),
):
    person_id, actor_id, _actor_profile = _current_profile(request, db)
    require_caregiver_permission(db, person_id, actor_id, "manage_responsibilities")
    source = db.query(CaregiverResponsibility).filter(
        CaregiverResponsibility.id == payload.source_responsibility_id,
        CaregiverResponsibility.person_id == person_id,
    ).with_for_update().first()
    if source is None:
        raise HTTPException(status_code=404, detail="The current responsibility was not found.")
    if getattr(source.status, "value", source.status) in {"historical", "gap"}:
        raise HTTPException(status_code=409, detail="This responsibility is no longer active.")
    target = db.query(CaregiverProfile).filter(
        CaregiverProfile.id == payload.to_caregiver_profile_id,
        CaregiverProfile.person_id == person_id,
    ).first()
    if target is None or not target.session_caregiver_id:
        raise HTTPException(status_code=404, detail="The invited caregiver identity was not found.")
    target_grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id == target.session_caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).first()
    if target_grant is None:
        raise HTTPException(status_code=403, detail="The receiving caregiver is not authorised for this care record.")
    require_caregiver_permission(db, person_id, target_grant.caregiver_id, "view_lcr")
    require_caregiver_permission(db, person_id, target_grant.caregiver_id, "manage_responsibilities")
    if str(source.caregiver_id) == str(target.id):
        raise HTTPException(status_code=409, detail="This responsibility is already assigned to that caregiver.")
    from_profile = db.query(CaregiverProfile).filter(
        CaregiverProfile.id == source.caregiver_id,
        CaregiverProfile.person_id == person_id,
    ).first()
    linked_open_loop = None
    if payload.related_record_type == "open_loop":
        if not payload.related_record_id:
            raise HTTPException(status_code=422, detail="An open-loop transfer requires the existing follow-up ID.")
        linked_open_loop = db.query(OpenLoopRecord).filter(
            OpenLoopRecord.id == payload.related_record_id,
            OpenLoopRecord.person_id == person_id,
        ).with_for_update().first()
        if linked_open_loop is None or from_profile is None or not from_profile.session_caregiver_id:
            raise HTTPException(status_code=404, detail="The existing follow-up or its assigned caregiver was not found.")
        current_assignment = linked_open_loop.assigned_caregiver_id or linked_open_loop.caregiver_id
        if str(current_assignment) != str(from_profile.session_caregiver_id):
            raise HTTPException(status_code=409, detail="The follow-up is no longer assigned to the caregiver named in this transfer.")
    pending = db.query(CaregiverResponsibilityTransfer).filter(
        CaregiverResponsibilityTransfer.person_id == person_id,
        CaregiverResponsibilityTransfer.source_responsibility_id == source.id,
        CaregiverResponsibilityTransfer.status == "pending",
    ).first()
    if pending:
        raise HTTPException(status_code=409, detail="A transfer for this responsibility is already awaiting a response.")

    source_snapshot = _responsibility_transfer_source_snapshot(source)
    source_fingerprint = _responsibility_transfer_source_fingerprint(source)
    transfer = CaregiverResponsibilityTransfer(
        person_id=person_id,
        source_responsibility_id=source.id,
        from_caregiver_profile_id=source.caregiver_id,
        to_caregiver_profile_id=target.id,
        created_by_caregiver_id=actor_id,
        related_record_type=payload.related_record_type,
        related_record_id=payload.related_record_id,
        reason=payload.reason,
        status="pending",
        source_snapshot=source_snapshot,
        source_fingerprint=source_fingerprint,
    )
    db.add(transfer)
    db.flush()
    db.add(_audit_event(actor_id, person_id, "caregiver.responsibility_transfer.requested", "caregiver_responsibility_transfer", transfer.id, {"to_caregiver_profile_id": target.id, "responsibility_id": source.id}))
    db.commit()
    db.refresh(transfer)
    return {
        "id": transfer.id,
        "status": transfer.status,
        "responsibility_type": source.responsibility_type,
        "from_caregiver_profile_id": transfer.from_caregiver_profile_id,
        "to_caregiver_profile_id": transfer.to_caregiver_profile_id,
        "related_record_type": transfer.related_record_type,
        "related_record_id": transfer.related_record_id,
        "created_at": transfer.created_at.isoformat() if transfer.created_at else None,
    }


@router.get("/responsibility-transfers")
def list_responsibility_transfers(request: Request, db: Session = Depends(get_db)):
    person_id, session_caregiver_id, profile = _current_profile(request, db)
    grant = require_caregiver_permission(db, person_id, session_caregiver_id, "view_lcr")
    query = db.query(CaregiverResponsibilityTransfer).filter(
        CaregiverResponsibilityTransfer.person_id == person_id
    )
    if not grant.can_manage_members:
        query = query.filter(or_(
            CaregiverResponsibilityTransfer.from_caregiver_profile_id == profile.id,
            CaregiverResponsibilityTransfer.to_caregiver_profile_id == profile.id,
        ))
    transfers = query.order_by(CaregiverResponsibilityTransfer.created_at.desc()).all()
    result = []
    for item in transfers:
        source = db.query(CaregiverResponsibility).filter(
            CaregiverResponsibility.id == item.source_responsibility_id,
            CaregiverResponsibility.person_id == person_id,
        ).first()
        from_profile = db.query(CaregiverProfile).filter(CaregiverProfile.id == item.from_caregiver_profile_id).first()
        to_profile = db.query(CaregiverProfile).filter(CaregiverProfile.id == item.to_caregiver_profile_id).first()
        result.append({
            "id": item.id,
            "source_responsibility_id": item.source_responsibility_id,
            "responsibility_type": source.responsibility_type if source else "Care responsibility",
            "from_caregiver_profile_id": item.from_caregiver_profile_id,
            "from_caregiver_id": from_profile.session_caregiver_id if from_profile else None,
            "from_caregiver_name": from_profile.name if from_profile else "Previous caregiver",
            "to_caregiver_profile_id": item.to_caregiver_profile_id,
            "to_caregiver_id": to_profile.session_caregiver_id if to_profile else None,
            "to_caregiver_name": to_profile.name if to_profile else "Caregiver",
            "related_record_type": item.related_record_type,
            "related_record_id": item.related_record_id,
            "reason": item.reason,
            "status": item.status,
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "accepted_at": item.accepted_at.isoformat() if item.accepted_at else None,
            "completed_at": item.completed_at.isoformat() if item.completed_at else None,
            "completed_by_caregiver_id": item.completed_by_caregiver_id,
            "completion_evidence": item.completion_evidence,
            "rejection_reason": item.rejection_reason,
            "rejected_at": item.rejected_at.isoformat() if item.rejected_at else None,
            "rejected_by_caregiver_id": item.rejected_by_caregiver_id,
            "stale_reason": item.stale_reason,
            "stale_at": item.stale_at.isoformat() if item.stale_at else None,
        })
    return result


@router.post("/responsibility-transfers/{transfer_id}/accept")
def accept_responsibility_transfer(transfer_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, session_caregiver_id, profile = _current_profile(request, db)
    require_caregiver_permission(db, person_id, session_caregiver_id, "manage_responsibilities")
    transfer = db.query(CaregiverResponsibilityTransfer).filter(
        CaregiverResponsibilityTransfer.id == transfer_id,
        CaregiverResponsibilityTransfer.person_id == person_id,
        CaregiverResponsibilityTransfer.to_caregiver_profile_id == profile.id,
    ).with_for_update().first()
    if transfer is None:
        raise HTTPException(status_code=404, detail="Responsibility transfer not found.")
    if transfer.status == "accepted" and str(transfer.accepted_by_caregiver_id or "") == str(session_caregiver_id):
        return {
            "accepted": True,
            "transfer_id": transfer.id,
            "related_record_type": transfer.related_record_type,
            "related_record_id": transfer.related_record_id,
            "idempotent_replay": True,
        }
    if transfer.status != "pending":
        raise HTTPException(status_code=409, detail="This responsibility transfer is no longer pending.")
    source = db.query(CaregiverResponsibility).filter(
        CaregiverResponsibility.id == transfer.source_responsibility_id,
        CaregiverResponsibility.person_id == person_id,
    ).with_for_update().first()
    now = datetime.now(timezone.utc)
    if source is None or str(source.caregiver_id) != str(transfer.from_caregiver_profile_id) or getattr(source.status, "value", source.status) in {"historical", "gap"}:
        transfer.status = "stale"
        transfer.stale_at = now
        transfer.stale_reason = "The original responsibility is no longer active with the same caregiver."
        db.add(_audit_event(
            session_caregiver_id, person_id, "caregiver.responsibility_transfer.stale",
            "caregiver_responsibility_transfer", transfer.id,
            {"reason": transfer.stale_reason},
        ))
        db.commit()
        raise HTTPException(status_code=409, detail="The original responsibility changed before this transfer was accepted.")
    current_source_fingerprint = _responsibility_transfer_source_fingerprint(source)
    if not transfer.source_fingerprint or current_source_fingerprint != transfer.source_fingerprint:
        transfer.status = "stale"
        transfer.stale_at = now
        transfer.stale_reason = (
            "The responsibility changed after this transfer was proposed. "
            "Review the current responsibility and create a new transfer."
        )
        db.add(_audit_event(
            session_caregiver_id, person_id, "caregiver.responsibility_transfer.stale",
            "caregiver_responsibility_transfer", transfer.id,
            {"reason": transfer.stale_reason, "source_fingerprint_mismatch": True},
        ))
        db.commit()
        raise HTTPException(status_code=409, detail="The responsibility changed after this transfer was proposed. Review it and create a new transfer.")
    linked_open_loop = None
    if transfer.related_record_type == "open_loop":
        linked_open_loop = db.query(OpenLoopRecord).filter(
            OpenLoopRecord.id == transfer.related_record_id,
            OpenLoopRecord.person_id == person_id,
        ).with_for_update().first()
        from_profile = db.query(CaregiverProfile).filter(
            CaregiverProfile.id == transfer.from_caregiver_profile_id,
            CaregiverProfile.person_id == person_id,
        ).first()
        unassigned_open_loop_proposal = (
            source.assignment_source == "unassigned_open_loop_proposal"
            and getattr(source.status, "value", source.status) == "unassigned"
        )
        if (
            linked_open_loop is None
            or from_profile is None
            or not from_profile.session_caregiver_id
            or not profile.session_caregiver_id
            or (
                unassigned_open_loop_proposal
                and linked_open_loop.assigned_caregiver_id is not None
            )
            or (
                not unassigned_open_loop_proposal
                and str(linked_open_loop.assigned_caregiver_id or "")
                    != str(from_profile.session_caregiver_id)
            )
            or _related_record_version_is_stale(transfer.source_snapshot, linked_open_loop.version)
        ):
            transfer.status = "stale"
            transfer.stale_at = now
            transfer.stale_reason = "The follow-up was assigned or otherwise changed before acceptance."
            db.add(_audit_event(
                session_caregiver_id, person_id, "caregiver.responsibility_transfer.stale",
                "caregiver_responsibility_transfer", transfer.id, {"reason": transfer.stale_reason},
            ))
            db.commit()
            raise HTTPException(status_code=409, detail="The linked follow-up changed before this transfer was accepted.")
        before_state = {
            "assigned_caregiver_id": linked_open_loop.assigned_caregiver_id,
            "creator_caregiver_id": linked_open_loop.caregiver_id,
            "assignment_origin": "unassigned" if unassigned_open_loop_proposal else "accepted_owner",
        }
        linked_open_loop.assigned_caregiver_id = profile.session_caregiver_id
        linked_open_loop.owner_label = profile.name
        linked_open_loop.updated_at = now
        linked_open_loop.version = int(linked_open_loop.version or 0) + 1
        existing_context = db.query(OpenLoopIntelligence).filter(
            OpenLoopIntelligence.person_id == person_id,
            OpenLoopIntelligence.loop_id == linked_open_loop.id,
        ).with_for_update().first()
        if existing_context is not None:
            seed_task_context_contract(
                db,
                loop=linked_open_loop,
                caregiver_id=session_caregiver_id,
                context_refs=[],
                expectations=list(existing_context.expectations or []),
                context_note=existing_context.context_note or "",
                change_reason="Receiving caregiver explicitly accepted ownership of this open responsibility.",
                owner_caregiver_id=profile.session_caregiver_id,
            )
        db.add(OpenLoopEvent(
            loop_id=linked_open_loop.id,
            person_id=person_id,
            caregiver_id=session_caregiver_id,
            event_type="responsibility_transferred",
            before_state=before_state,
            after_state={
                "assigned_caregiver_id": linked_open_loop.assigned_caregiver_id,
                "creator_caregiver_id": linked_open_loop.caregiver_id,
                "transfer_id": transfer.id,
            },
            evidence=[{"type": "caregiver_responsibility_transfer", "transfer_id": transfer.id}],
            actor=session_caregiver_id,
        ))
    elif transfer.related_record_type == "care_reminder":
        linked_reminder = db.query(CareReminder).filter(
            CareReminder.id == transfer.related_record_id,
            CareReminder.person_id == person_id,
        ).with_for_update().first()
        from_profile = db.query(CaregiverProfile).filter(
            CaregiverProfile.id == transfer.from_caregiver_profile_id,
            CaregiverProfile.person_id == person_id,
        ).first()
        unassigned_proposal = (
            source.assignment_source == "unassigned_reminder_proposal"
            and getattr(source.status, "value", source.status) == "unassigned"
        )
        if (
            linked_reminder is None
            or linked_reminder.status != "open"
            or from_profile is None
            or not from_profile.session_caregiver_id
            or (
                linked_reminder.assigned_to_caregiver_id is not None
                and unassigned_proposal
            )
            or (
                not unassigned_proposal
                and str(linked_reminder.assigned_to_caregiver_id or "")
                    != str(from_profile.session_caregiver_id)
            )
            or _related_record_version_is_stale(transfer.source_snapshot, linked_reminder.version)
        ):
            transfer.status = "stale"
            transfer.stale_at = now
            transfer.stale_reason = "The reminder was completed, cancelled, assigned, or otherwise changed before acceptance."
            db.add(_audit_event(
                session_caregiver_id, person_id, "caregiver.responsibility_transfer.stale",
                "caregiver_responsibility_transfer", transfer.id, {"reason": transfer.stale_reason},
            ))
            db.commit()
            raise HTTPException(status_code=409, detail="The reminder changed before this assignment could be accepted.")
        previous_owner_id = str(linked_reminder.assigned_to_caregiver_id) if linked_reminder.assigned_to_caregiver_id else None
        if linked_reminder.action_id:
            linked_action = db.query(Action).filter(
                Action.id == linked_reminder.action_id,
                Action.person_id == person_id,
            ).with_for_update().first()
            if linked_action is None or linked_action.status in {"completed", "cancelled"}:
                raise HTTPException(status_code=409, detail="The linked care action is no longer active; no assignment was transferred.")
            previous_action_owner = (
                str(linked_action.responsible_caregiver_id)
                if linked_action.responsible_caregiver_id else None
            )
            if unassigned_proposal:
                if previous_action_owner is not None:
                    raise HTTPException(status_code=409, detail="The linked action already has an owner. Review both records before transferring.")
            elif previous_action_owner != previous_owner_id:
                raise HTTPException(status_code=409, detail="The linked action and reminder no longer have the same owner. Review both before transferring.")
            linked_action.responsible_caregiver_id = session_caregiver_id
            db.add(AuditLogEvent(
                actor_id=session_caregiver_id, subject_id=person_id, person_id=person_id,
                caregiver_id=session_caregiver_id,
                action="care.action.responsibility_assigned" if previous_action_owner is None else "care.action.responsibility_reassigned",
                target_type="registered_action", target_id=linked_action.id,
                occurred_at=now, outcome="success", policy_version="registered-action-responsibility-v1",
                record_metadata={
                    "previous_responsible_caregiver_id": previous_action_owner,
                    "responsible_caregiver_id": session_caregiver_id,
                    "linked_reminder_id": linked_reminder.id,
                    "transfer_id": transfer.id,
                },
            ))
        from app.api.reminders import _resolve_previous_assignee_notifications, _assignment_audit
        if previous_owner_id:
            _resolve_previous_assignee_notifications(db, linked_reminder.id, previous_owner_id)
        linked_reminder.assigned_to_caregiver_id = session_caregiver_id
        linked_reminder.delivery_generation = (linked_reminder.delivery_generation or 0) + 1
        linked_reminder.notification_deferred_until = None
        db.add(_assignment_audit(
            person_id, session_caregiver_id, linked_reminder.id,
            previous_owner_id, session_caregiver_id,
        ))
    source.status = ResponsibilityStatus.HISTORICAL
    source.effective_end = now
    replacement = CaregiverResponsibility(
        person_id=person_id,
        caregiver_id=profile.id,
        responsibility_type=source.responsibility_type,
        scope=source.scope,
        effective_start=now,
        effective_end=None,
        status=ResponsibilityStatus.ACTIVE,
        acceptance_status=ResponsibilityAcceptanceStatus.EXPLICIT,
        assignment_source="accepted_caregiver_transfer",
        is_joint=False,
        joint_with_caregiver_id=None,
        schedule_pattern=source.schedule_pattern,
        provenance=source.provenance,
    )
    transfer.status = "accepted"
    transfer.accepted_at = now
    transfer.accepted_by_caregiver_id = session_caregiver_id
    # Keep the access-transfer workflow and the longitudinal caregiver handoff
    # record in one transaction. The handoff is accepted, but not completed:
    # accepting responsibility does not prove the underlying care task was done.
    db.add(CaregiverHandoff(
        from_caregiver_id=str(transfer.from_caregiver_profile_id),
        to_caregiver_id=str(profile.id),
        person_id=str(person_id),
        responsibility_type=str(source.responsibility_type),
        scope=source.scope,
        timestamp=now,
        effective_time=now,
        context=transfer.reason,
        acceptance_status=HandoffAcceptanceStatus.ACCEPTED,
        acceptance_evidence=f"Accepted through caregiver responsibility transfer {transfer.id}.",
        is_completed=False,
        provenance=f"caregiver_access.responsibility_transfer:{transfer.id}",
    ))
    db.add(replacement)
    db.add(_audit_event(session_caregiver_id, person_id, "caregiver.responsibility_transfer.accepted", "caregiver_responsibility_transfer", transfer.id, {"new_responsibility_id": replacement.id, "previous_responsibility_id": source.id}))
    db.commit()
    db.refresh(replacement)
    return {
        "accepted": True,
        "transfer_id": transfer.id,
        "previous_responsibility_id": source.id,
        "new_responsibility_id": replacement.id,
        "responsibility_type": replacement.responsibility_type,
        "related_record_type": transfer.related_record_type,
        "related_record_id": transfer.related_record_id,
        "idempotent_replay": False,
    }


@router.post("/responsibility-transfers/{transfer_id}/reject")
def reject_responsibility_transfer(
    transfer_id: str,
    request: Request,
    db: Session = Depends(get_db),
    payload: ResponsibilityTransferReject | None = None,
):
    person_id, session_caregiver_id, profile = _current_profile(request, db)
    require_caregiver_permission(db, person_id, session_caregiver_id, "manage_responsibilities")
    transfer = db.query(CaregiverResponsibilityTransfer).filter(
        CaregiverResponsibilityTransfer.id == transfer_id,
        CaregiverResponsibilityTransfer.person_id == person_id,
        CaregiverResponsibilityTransfer.to_caregiver_profile_id == profile.id,
    ).with_for_update().first()
    if transfer is None:
        raise HTTPException(status_code=404, detail="Responsibility transfer not found.")
    if transfer.status == "rejected" and str(transfer.rejected_by_caregiver_id or "") == str(session_caregiver_id):
        return {
            "rejected": True,
            "transfer_id": transfer.id,
            "rejection_reason": transfer.rejection_reason,
            "rejected_at": transfer.rejected_at.isoformat() if transfer.rejected_at else None,
            "idempotent_replay": True,
        }
    if transfer.status != "pending":
        raise HTTPException(status_code=409, detail="This responsibility transfer is no longer pending.")
    now = datetime.now(timezone.utc)
    transfer.status = "rejected"
    transfer.rejection_reason = payload.reason if payload is not None else None
    transfer.rejected_at = now
    transfer.rejected_by_caregiver_id = session_caregiver_id
    db.add(_audit_event(
        session_caregiver_id, person_id, "caregiver.responsibility_transfer.rejected",
        "caregiver_responsibility_transfer", transfer.id,
        {"reason": transfer.rejection_reason, "reason_provided": bool(transfer.rejection_reason)},
    ))
    db.commit()
    return {
        "rejected": True,
        "transfer_id": transfer.id,
        "rejection_reason": transfer.rejection_reason,
        "rejected_at": transfer.rejected_at.isoformat() if transfer.rejected_at else None,
        "idempotent_replay": False,
    }


class PrimaryTransferCreate(BaseModel):
    to_caregiver_id: str = Field(min_length=1, max_length=160)
    reason: str | None = Field(default=None, max_length=1000)


@router.post("/responsibility-transfers/{transfer_id}/complete")
def complete_responsibility_transfer(
    transfer_id: str,
    payload: ResponsibilityTransferComplete,
    request: Request,
    db: Session = Depends(get_db),
):
    """Record that the receiving caregiver has operationalized an accepted transfer.

    This is deliberately separate from acceptance. It never closes a linked
    Open Loop or claims that the underlying care action/outcome is complete.
    """
    person_id, session_caregiver_id, profile = _current_profile(request, db)
    require_caregiver_permission(db, person_id, session_caregiver_id, "manage_responsibilities")
    transfer = db.query(CaregiverResponsibilityTransfer).filter(
        CaregiverResponsibilityTransfer.id == transfer_id,
        CaregiverResponsibilityTransfer.person_id == person_id,
        CaregiverResponsibilityTransfer.to_caregiver_profile_id == profile.id,
    ).with_for_update().first()
    if transfer is None:
        raise HTTPException(status_code=404, detail="Responsibility transfer not found.")
    if transfer.status != "accepted" or transfer.accepted_by_caregiver_id != session_caregiver_id:
        raise HTTPException(status_code=409, detail="Only the caregiver who accepted this transfer can complete its handover.")
    if transfer.completed_at is not None or transfer.completed_by_caregiver_id is not None:
        raise HTTPException(status_code=409, detail="This responsibility transfer has already been marked complete.")

    linked_open_loop = None
    if transfer.related_record_type == "open_loop":
        linked_open_loop = db.query(OpenLoopRecord).filter(
            OpenLoopRecord.id == transfer.related_record_id,
            OpenLoopRecord.person_id == person_id,
        ).with_for_update().first()
        if linked_open_loop is None:
            raise HTTPException(status_code=409, detail="The follow-up linked to this transfer is no longer available.")
        current_owner = linked_open_loop.assigned_caregiver_id or linked_open_loop.caregiver_id
        if str(current_owner) != str(session_caregiver_id):
            raise HTTPException(status_code=409, detail="The linked follow-up is no longer assigned to you. Review its current owner before completing this handover.")

    handoff = db.query(CaregiverHandoff).filter(
        CaregiverHandoff.person_id == person_id,
        CaregiverHandoff.from_caregiver_id == transfer.from_caregiver_profile_id,
        CaregiverHandoff.to_caregiver_id == transfer.to_caregiver_profile_id,
        CaregiverHandoff.provenance == f"caregiver_access.responsibility_transfer:{transfer.id}",
    ).with_for_update().first()
    if handoff is None or getattr(handoff.acceptance_status, "value", handoff.acceptance_status) != HandoffAcceptanceStatus.ACCEPTED.value:
        raise HTTPException(status_code=409, detail="The accepted handover record is unavailable. Review the transfer before completing it.")
    if handoff.is_completed or handoff.completed_at is not None:
        raise HTTPException(status_code=409, detail="The linked handover is already marked complete.")

    now = datetime.now(timezone.utc)
    transfer.completed_at = now
    transfer.completed_by_caregiver_id = session_caregiver_id
    transfer.completion_evidence = payload.completion_evidence
    handoff.is_completed = True
    handoff.completion_evidence = payload.completion_evidence
    handoff.completed_by_caregiver_id = profile.id
    handoff.completed_at = now
    handoff.updated_by_caregiver_id = profile.id
    db.add(_audit_event(
        session_caregiver_id,
        person_id,
        "caregiver.responsibility_transfer.completed",
        "caregiver_responsibility_transfer",
        transfer.id,
        {
            "completed_by_caregiver_profile_id": profile.id,
            "completion_evidence": payload.completion_evidence,
            "linked_handoff_id": handoff.id,
            "linked_open_loop_id": linked_open_loop.id if linked_open_loop is not None else None,
            "linked_open_loop_version": linked_open_loop.version if linked_open_loop is not None else None,
            "underlying_care_action_completed": False,
        },
    ))
    db.commit()
    db.refresh(transfer)
    db.refresh(handoff)
    return {
        "completed": True,
        "transfer_id": transfer.id,
        "status": transfer.status,
        "completed_at": transfer.completed_at.isoformat() if transfer.completed_at else None,
        "completed_by_caregiver_id": transfer.completed_by_caregiver_id,
        "completion_evidence": transfer.completion_evidence,
        "handoff_id": handoff.id,
        "handoff_is_completed": handoff.is_completed,
        "underlying_care_action_completed": False,
    }


@router.post("/primary-transfers", status_code=201)
def create_primary_transfer(payload: PrimaryTransferCreate, request: Request, db: Session = Depends(get_db)):
    person_id, actor_id = _actor_scope(request, db)
    current_grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id == actor_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.role == "primary",
        CaregiverAccessGrant.can_manage_members.is_(True),
    ).with_for_update().first()
    if current_grant is None:
        raise HTTPException(status_code=403, detail="Only the current primary caregiver can transfer primary authority.")
    target_grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id == payload.to_caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).first()
    if target_grant is None or str(target_grant.caregiver_id) == actor_id:
        raise HTTPException(status_code=404, detail="The receiving caregiver does not have active access.")
    require_caregiver_permission(db, person_id, target_grant.caregiver_id, "view_lcr")
    pending = db.query(CaregiverPrimaryTransfer).filter(
        CaregiverPrimaryTransfer.person_id == person_id,
        CaregiverPrimaryTransfer.status == "pending",
    ).first()
    if pending:
        raise HTTPException(status_code=409, detail="A primary caregiver transfer is already awaiting acceptance.")
    transfer = CaregiverPrimaryTransfer(
        person_id=person_id,
        from_caregiver_id=actor_id,
        to_caregiver_id=target_grant.caregiver_id,
        reason=payload.reason,
        status="pending",
    )
    db.add(transfer)
    db.flush()
    db.add(_audit_event(actor_id, person_id, "caregiver.primary_transfer.requested", "caregiver_primary_transfer", transfer.id, {"to_caregiver_id": transfer.to_caregiver_id}))
    db.commit()
    db.refresh(transfer)
    return {"id": transfer.id, "status": transfer.status, "from_caregiver_id": transfer.from_caregiver_id,
            "to_caregiver_id": transfer.to_caregiver_id, "reason": transfer.reason,
            "created_at": transfer.created_at.isoformat() if transfer.created_at else None}


@router.get("/primary-transfers")
def list_primary_transfers(request: Request, db: Session = Depends(get_db)):
    person_id, session_caregiver_id, _profile = _current_profile(request, db)
    # Derive visibility from the current database grant, never from middleware
    # request.state. The latter is a cached request attribute and is not the
    # authority for a privileged cross-member listing.
    grant = require_caregiver_permission(db, person_id, session_caregiver_id, "view_lcr")
    query = db.query(CaregiverPrimaryTransfer).filter(CaregiverPrimaryTransfer.person_id == person_id)
    if not bool(grant.can_manage_members):
        query = query.filter(CaregiverPrimaryTransfer.to_caregiver_id == session_caregiver_id)
    result = []
    for item in query.order_by(CaregiverPrimaryTransfer.created_at.desc()).all():
        from_profile = db.query(CaregiverProfile).filter(
            CaregiverProfile.person_id == person_id,
            CaregiverProfile.session_caregiver_id == item.from_caregiver_id,
        ).first()
        to_profile = db.query(CaregiverProfile).filter(
            CaregiverProfile.person_id == person_id,
            CaregiverProfile.session_caregiver_id == item.to_caregiver_id,
        ).first()
        result.append({
            "id": item.id,
            "from_caregiver_id": item.from_caregiver_id,
            "from_caregiver_name": from_profile.name if from_profile else "Previous caregiver",
            "to_caregiver_id": item.to_caregiver_id,
            "to_caregiver_name": to_profile.name if to_profile else "Caregiver",
            "reason": item.reason,
            "status": item.status,
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "accepted_at": item.accepted_at.isoformat() if item.accepted_at else None,
        })
    return result


@router.post("/primary-transfers/{transfer_id}/accept")
def accept_primary_transfer(transfer_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, session_caregiver_id, _profile = _current_profile(request, db)
    transfer = db.query(CaregiverPrimaryTransfer).filter(
        CaregiverPrimaryTransfer.id == transfer_id,
        CaregiverPrimaryTransfer.person_id == person_id,
        CaregiverPrimaryTransfer.to_caregiver_id == session_caregiver_id,
        CaregiverPrimaryTransfer.status == "pending",
    ).with_for_update().first()
    if transfer is None:
        raise HTTPException(status_code=404, detail="Pending primary caregiver transfer not found.")
    old_grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id == transfer.from_caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.role == "primary",
        CaregiverAccessGrant.can_manage_members.is_(True),
    ).with_for_update().first()
    new_grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id == session_caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).with_for_update().first()
    if old_grant is None or new_grant is None:
        transfer.status = "stale"
        db.commit()
        raise HTTPException(status_code=409, detail="The primary caregiver authority changed before this transfer was accepted.")
    now = datetime.now(timezone.utc)
    old_grant.role = "family"
    old_grant.can_manage_members = False
    old_grant.updated_at = now
    new_grant.role = "primary"
    new_grant.access_scope = "full_record"
    new_grant.can_manage_members = True
    new_grant.updated_at = now
    transfer.status = "accepted"
    transfer.accepted_at = now
    transfer.accepted_by_caregiver_id = session_caregiver_id
    db.add(_audit_event(session_caregiver_id, person_id, "caregiver.primary_transfer.accepted", "caregiver_primary_transfer", transfer.id, {"previous_primary_caregiver_id": transfer.from_caregiver_id}))
    db.commit()
    return {"accepted": True, "transfer_id": transfer.id, "new_primary_caregiver_id": session_caregiver_id,
            "previous_primary_caregiver_id": transfer.from_caregiver_id,
            "previous_caregiver_access_retained": old_grant.status == "active"}


@router.post("/primary-transfers/{transfer_id}/reject")
def reject_primary_transfer(transfer_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, session_caregiver_id, _profile = _current_profile(request, db)
    transfer = db.query(CaregiverPrimaryTransfer).filter(
        CaregiverPrimaryTransfer.id == transfer_id,
        CaregiverPrimaryTransfer.person_id == person_id,
        CaregiverPrimaryTransfer.to_caregiver_id == session_caregiver_id,
        CaregiverPrimaryTransfer.status == "pending",
    ).with_for_update().first()
    if transfer is None:
        raise HTTPException(status_code=404, detail="Pending primary caregiver transfer not found.")
    transfer.status = "rejected"
    db.add(_audit_event(session_caregiver_id, person_id, "caregiver.primary_transfer.rejected", "caregiver_primary_transfer", transfer.id))
    db.commit()
    return {"rejected": True, "transfer_id": transfer.id}
