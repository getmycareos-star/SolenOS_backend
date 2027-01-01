import base64
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.core.database import get_db
from app.core.session_policy import ACCOUNT_SESSION_TTL_DAYS
from app.core.session_cookies import (
    clear_session_cookie, cookie_request_origin_is_valid,
    request_session_token, set_session_cookie,
)
from app.models.anonymous_session import AnonymousSession
from app.services.caregiver_profile_identity import ensure_caregiver_profile_for_session
from app.models.caregiver_account import CaregiverAccount
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.caregiver_intelligence import CaregiverProfile
from app.models.identity_security import LoginAttemptLimit, AccountSecurityEvent, AccountRecoveryEvent, RecoveryCodeSet

router = APIRouter(prefix="/accounts", tags=["caregiver accounts"])
PASSWORD_ITERATIONS = 600_000

class AccountCreate(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=12, max_length=256)


class AccountLogin(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=256)


class AccountDelete(BaseModel):
    password: str = Field(min_length=1, max_length=256)


class AccountRecover(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    recovery_code: str = Field(min_length=32, max_length=200)
    new_password: str = Field(min_length=12, max_length=256)


def _email(value: str) -> str:
    return value.strip().casefold()


def _validate_email(value: str) -> str:
    normalized = _email(value)
    if len(normalized) > 320 or normalized.count('@') != 1:
        raise HTTPException(status_code=422, detail='Enter a valid email address.')
    local, _, domain = normalized.partition('@')
    if not local or not domain or '.' not in domain or domain.startswith('.') or domain.endswith('.'):
        raise HTTPException(status_code=422, detail='Enter a valid email address.')
    return normalized


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS)
    salt_text = base64.urlsafe_b64encode(salt).decode("ascii")
    digest_text = base64.urlsafe_b64encode(digest).decode("ascii")
    return "pbkdf2_sha256$" + str(PASSWORD_ITERATIONS) + "$" + salt_text + "$" + digest_text


def _verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, rounds, salt_text, digest_text = stored.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        salt = base64.urlsafe_b64decode(salt_text.encode("ascii"))
        expected = base64.urlsafe_b64decode(digest_text.encode("ascii"))
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(rounds))
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


# Initialize once per process after the password hasher is defined. A valid
# PBKDF2 encoding ensures unknown accounts incur the same expensive KDF path.
DUMMY_PASSWORD_HASH = _hash_password(secrets.token_urlsafe(32))


def _get_or_create_locked_attempt_limit(db: Session, key_hash: str, now: datetime) -> LoginAttemptLimit:
    """Create the throttle bucket race-safely, then serialize updates on its row.

    The unique key arbitrates first-use races; SELECT FOR UPDATE serializes
    existing-bucket checks and counter changes on PostgreSQL. SQLite's test
    backend accepts the same upsert but does not provide equivalent row locks.
    """
    dialect = db.get_bind().dialect.name
    values = {
        "key_hash": key_hash,
        "attempts": 0,
        "window_started_at": now,
        "updated_at": now,
    }
    if dialect == "postgresql":
        statement = pg_insert(LoginAttemptLimit).values(**values).on_conflict_do_nothing(
            index_elements=[LoginAttemptLimit.key_hash]
        )
    elif dialect == "sqlite":
        statement = sqlite_insert(LoginAttemptLimit).values(**values).on_conflict_do_nothing(
            index_elements=[LoginAttemptLimit.key_hash]
        )
    else:
        existing = db.query(LoginAttemptLimit).filter(
            LoginAttemptLimit.key_hash == key_hash
        ).with_for_update().first()
        if existing is not None:
            return existing
        existing = LoginAttemptLimit(**values)
        db.add(existing)
        db.flush()
        return existing
    db.execute(statement)
    limit = db.query(LoginAttemptLimit).filter(
        LoginAttemptLimit.key_hash == key_hash
    ).with_for_update().first()
    if limit is None:
        raise RuntimeError("login_attempt_limit_unavailable")
    return limit


def _scoped_ids(request: Request, db: Session) -> tuple[str, str]:
    # Account endpoints independently resolve the server-issued bearer. Do not
    # rely on request.state being propagated by an outer ASGI middleware layer.
    raw_token, authentication_source = request_session_token(request)
    if raw_token is None:
        raise HTTPException(status_code=401, detail="A valid care-record session is required")
    if authentication_source == "cookie" and not cookie_request_origin_is_valid(request):
        raise HTTPException(status_code=403, detail="The browser session request origin could not be verified.")
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    session = db.query(AnonymousSession).filter(
        AnonymousSession.token_hash == token_hash,
        AnonymousSession.revoked_at.is_(None),
        AnonymousSession.expires_at > datetime.now(timezone.utc),
    ).first()
    if session is None:
        raise HTTPException(status_code=401, detail="Caregiver session is invalid or expired")
    grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == session.person_id,
        CaregiverAccessGrant.caregiver_id == session.caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).first()
    if grant is None:
        raise HTTPException(status_code=403, detail="This caregiver no longer has access to this care record.")
    request.state.anonymous_session_id = session.id
    request.state.scoped_person_id = str(session.person_id)
    request.state.scoped_caregiver_id = str(session.caregiver_id)
    request.state.caregiver_access_grant_id = grant.id
    request.state.caregiver_access_role = grant.role
    request.state.caregiver_access_scope = grant.access_scope or "full_record"
    request.state.caregiver_can_manage_members = bool(grant.can_manage_members)
    return str(session.person_id), str(session.caregiver_id)


def _account_json(account: CaregiverAccount):
    return {"id": account.id, "email": account.email_normalized, "created_at": account.created_at.isoformat() if account.created_at else None}


@router.get("/me")
def get_my_account(request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scoped_ids(request, db)
    account = db.query(CaregiverAccount).filter(
        CaregiverAccount.person_id == person_id,
        CaregiverAccount.caregiver_id == caregiver_id,
    ).first()
    return {"account": _account_json(account) if account else None}


@router.post("", status_code=201)
def create_account(payload: AccountCreate, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scoped_ids(request, db)
    email = _validate_email(payload.email)
    if db.query(CaregiverAccount).filter(CaregiverAccount.email_normalized == email).first():
        raise HTTPException(
            status_code=409,
            detail="We couldn't create this account with those details. Please review the information and try again.",
        )
    account = CaregiverAccount(
        email_normalized=email,
        password_hash=_hash_password(payload.password),
        person_id=person_id,
        caregiver_id=caregiver_id,
    )
    recovery_code = secrets.token_urlsafe(32)
    db.add(account)
    try:
        db.flush()
        session_id = getattr(request.state, "anonymous_session_id", None)
        session = db.query(AnonymousSession).filter(AnonymousSession.id == session_id).first() if session_id else None
        if not session or session.person_id != person_id or session.caregiver_id != caregiver_id:
            db.rollback()
            raise HTTPException(status_code=401, detail="Your care-record session could not be confirmed.")
        try:
            caregiver_profile = ensure_caregiver_profile_for_session(
                db, person_id=person_id, session_caregiver_id=caregiver_id, email=email
            )
        except ValueError as exc:
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail="We couldn't create this account with those details. Please review the information and try again.",
            ) from exc
        session.account_id = account.id
        db.add(RecoveryCodeSet(
            account_id=account.id,
            code_hash=hashlib.sha256(recovery_code.encode("utf-8")).hexdigest(),
        ))
        db.add(AccountSecurityEvent(
            account_id=account.id, caregiver_id=caregiver_id,
            event_type="account_created_with_recovery_code",
        ))
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="We couldn't create this account with those details. Please review the information and try again.",
        )
    db.refresh(account)
    return {
        "account": _account_json(account),
        "caregiver_profile_id": caregiver_profile.id,
        "recovery_code": recovery_code,
        "message": "Account created and linked to this care record. Store the recovery code somewhere private; it is shown only once.",
    }


@router.post("/login")
def login(payload: AccountLogin, request: Request, response: Response, db: Session = Depends(get_db)):
    email = _email(payload.email)
    ip = request.client.host if request.client else "unknown"
    key_hash = hashlib.sha256(("login:" + ip + ":" + email).encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc)
    limit = _get_or_create_locked_attempt_limit(db, key_hash, now)
    blocked_until = limit.blocked_until
    if blocked_until and blocked_until.tzinfo is None:
        blocked_until = blocked_until.replace(tzinfo=timezone.utc)
    if blocked_until and blocked_until > now:
        raise HTTPException(status_code=429, detail="Too many sign-in attempts. Try again later.")
    window_started = limit.window_started_at
    if window_started and window_started.tzinfo is None:
        window_started = window_started.replace(tzinfo=timezone.utc)
    if not window_started or (now - window_started).total_seconds() > 900:
        limit.window_started_at = now
        limit.attempts = 0
        limit.blocked_until = None
    account = db.query(CaregiverAccount).filter(CaregiverAccount.email_normalized == email).first()
    # Always run password verification, including for unknown accounts. The
    # generic response alone is insufficient: skipping PBKDF2 for unknown
    # emails creates a measurable account-enumeration timing oracle.
    candidate_hash = account.password_hash if account else DUMMY_PASSWORD_HASH
    password_valid = _verify_password(payload.password, candidate_hash)
    if not account or not password_valid:
        limit.attempts = int(limit.attempts or 0) + 1
        limit.updated_at = now
        if limit.attempts >= 8:
            limit.blocked_until = now.replace(microsecond=0) + timedelta(minutes=15)
        db.add(AccountSecurityEvent(account_id=account.id if account else None, caregiver_id=account.caregiver_id if account else None, event_type="login_failed"))
        db.commit()
        raise HTTPException(status_code=401, detail="Email or password is incorrect.")
    grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == account.person_id,
        CaregiverAccessGrant.caregiver_id == account.caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).first()
    if grant is None:
        raise HTTPException(status_code=403, detail="This caregiver has not been authorised to access that care record.")

    try:
        caregiver_profile = ensure_caregiver_profile_for_session(
            db,
            person_id=account.person_id,
            session_caregiver_id=account.caregiver_id,
            email=account.email_normalized,
        )
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="This caregiver identity cannot be linked safely.") from exc
    limit.attempts = 0
    limit.blocked_until = None
    limit.updated_at = now
    db.add(AccountSecurityEvent(account_id=account.id, caregiver_id=account.caregiver_id, event_type="login_succeeded"))
    raw_token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(days=ACCOUNT_SESSION_TTL_DAYS)
    session = AnonymousSession(
        person_id=account.person_id,
        caregiver_id=account.caregiver_id,
        account_id=account.id,
        token_hash=hashlib.sha256(raw_token.encode("utf-8")).hexdigest(),
        expires_at=expires_at,
    )
    db.add(session)
    db.commit()
    cookie_issued = set_session_cookie(response, request, raw_token, expires_at)
    result = {
        "account": _account_json(account),
        "session_id": session.id,
        "person_id": account.person_id,
        "caregiver_id": account.caregiver_id,
        "caregiver_profile_id": caregiver_profile.id,
        "token_type": "Bearer",
        "expires_at": expires_at.isoformat(),
        "expires_in_seconds": ACCOUNT_SESSION_TTL_DAYS * 24 * 60 * 60,
        "auth_mode": "http_only_cookie" if cookie_issued else "bearer",
    }
    if not cookie_issued:
        result["access_token"] = raw_token
    return result


@router.post("/recovery-code")
def rotate_recovery_code(request: Request, db: Session = Depends(get_db)):
    """Issue a new one-time offline recovery code to an authenticated caregiver."""
    person_id, caregiver_id = _scoped_ids(request, db)
    # Serialize recovery-code rotation and recovery against the account row.
    # Locking only existing code rows cannot protect the empty-set/insert race.
    account = db.query(CaregiverAccount).filter(
        CaregiverAccount.person_id == person_id,
        CaregiverAccount.caregiver_id == caregiver_id,
    ).with_for_update().first()
    if not account:
        raise HTTPException(status_code=404, detail="Create an optional account before generating a recovery code.")
    now = datetime.now(timezone.utc)
    db.query(RecoveryCodeSet).filter(
        RecoveryCodeSet.account_id == account.id,
        RecoveryCodeSet.used_at.is_(None),
    ).update({RecoveryCodeSet.used_at: now}, synchronize_session=False)
    recovery_code = secrets.token_urlsafe(32)
    db.add(RecoveryCodeSet(
        account_id=account.id,
        code_hash=hashlib.sha256(recovery_code.encode("utf-8")).hexdigest(),
    ))
    db.add(AccountSecurityEvent(
        account_id=account.id, caregiver_id=caregiver_id,
        event_type="recovery_code_rotated",
    ))
    db.commit()
    return {
        "recovery_code": recovery_code,
        "message": "New recovery code created. Previous unused recovery codes are no longer valid. Store this code somewhere private; it is shown only once.",
    }


@router.post("/recover")
def recover_account(payload: AccountRecover, request: Request, response: Response, db: Session = Depends(get_db)):
    """Reset account credentials using the one-time offline recovery code."""
    email = _validate_email(payload.email)
    ip = request.client.host if request.client else "unknown"
    key_hash = hashlib.sha256(("recovery:" + ip + ":" + email).encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc)
    limit = _get_or_create_locked_attempt_limit(db, key_hash, now)
    blocked_until = limit.blocked_until
    if blocked_until and blocked_until.tzinfo is None:
        blocked_until = blocked_until.replace(tzinfo=timezone.utc)
    if blocked_until and blocked_until > now:
        raise HTTPException(status_code=429, detail="Too many recovery attempts. Try again later.")
    window_started = limit.window_started_at
    if window_started and window_started.tzinfo is None:
        window_started = window_started.replace(tzinfo=timezone.utc)
    if not window_started or (now - window_started).total_seconds() > 900:
        limit.window_started_at = now
        limit.attempts = 0
        limit.blocked_until = None
    # Lock the account before consuming a recovery code. This shares the
    # serialization point with authenticated recovery-code rotation.
    account = db.query(CaregiverAccount).filter(
        CaregiverAccount.email_normalized == email
    ).with_for_update().first()
    code_hash = hashlib.sha256(payload.recovery_code.strip().encode("utf-8")).hexdigest()
    recovery = db.query(RecoveryCodeSet).filter(
        RecoveryCodeSet.code_hash == code_hash,
        RecoveryCodeSet.used_at.is_(None),
    ).with_for_update().first()
    # Same response for unknown email, unknown code, expired/reused code, or
    # a code belonging to a different account.
    if not account or not recovery or recovery.account_id != account.id:
        limit.attempts = int(limit.attempts or 0) + 1
        limit.updated_at = now
        if limit.attempts >= 8:
            limit.blocked_until = now.replace(microsecond=0) + timedelta(minutes=15)
        db.add(AccountSecurityEvent(
            account_id=account.id if account else None,
            caregiver_id=account.caregiver_id if account else None,
            event_type="recovery_failed",
        ))
        db.commit()
        raise HTTPException(status_code=401, detail="The account email or recovery code is incorrect.")
    limit.attempts = 0
    limit.blocked_until = None
    limit.updated_at = now
    recovery.used_at = now
    account.password_hash = _hash_password(payload.new_password)
    db.query(AnonymousSession).filter(
        AnonymousSession.account_id == account.id,
        AnonymousSession.revoked_at.is_(None),
    ).update({AnonymousSession.revoked_at: now}, synchronize_session=False)
    replacement_code = secrets.token_urlsafe(32)
    db.add(RecoveryCodeSet(
        account_id=account.id,
        code_hash=hashlib.sha256(replacement_code.encode("utf-8")).hexdigest(),
    ))
    db.add(AccountRecoveryEvent(
        recovery_request_id=None,
        actor_account_id=account.id,
        event_type="recovery_code_used",
        details={"sessions_revoked": True, "replacement_code_issued": True},
    ))
    db.add(AccountSecurityEvent(
        account_id=account.id, caregiver_id=account.caregiver_id,
        event_type="account_recovered",
        details={"method": "one_time_offline_recovery_code"},
    ))
    db.commit()
    clear_session_cookie(response, request)
    return {
        "recovered": True,
        "message": "Password reset. All existing sessions were revoked. Sign in again on this device to restore access.",
        "recovery_code": replacement_code,
    }


@router.delete("/me")
def delete_my_account(payload: AccountDelete, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scoped_ids(request, db)
    account = db.query(CaregiverAccount).filter(
        CaregiverAccount.person_id == person_id,
        CaregiverAccount.caregiver_id == caregiver_id,
    ).first()
    if not account:
        raise HTTPException(status_code=404, detail="There is no account linked to this care record.")
    if not _verify_password(payload.password, account.password_hash):
        raise HTTPException(status_code=401, detail="Password is incorrect. The account was not deleted.")
    current_session_id = getattr(request.state, "anonymous_session_id", None)
    linked_sessions = db.query(AnonymousSession).filter(
        AnonymousSession.account_id == account.id,
        AnonymousSession.revoked_at.is_(None),
    ).all()
    now = datetime.now(timezone.utc)
    for linked_session in linked_sessions:
        if linked_session.id == current_session_id:
            linked_session.account_id = None
        else:
            linked_session.revoked_at = now
    # Account deletion removes the account email from the linked caregiver
    # profile while retaining the anonymous care-record identity and history.
    profile = db.query(CaregiverProfile).filter(
        CaregiverProfile.person_id == person_id,
        CaregiverProfile.session_caregiver_id == caregiver_id,
    ).first()
    if profile and profile.email and profile.email.casefold() == account.email_normalized.casefold():
        profile.email = None
    db.delete(account)
    db.commit()
    return {
        "deleted": True,
        "care_record_retained": True,
        "other_sessions_revoked": True,
        "message": "Account deleted. Other account-linked sessions were revoked; this device remains in its anonymous care-record session.",
    }
