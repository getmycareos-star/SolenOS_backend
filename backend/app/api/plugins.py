"""Caregiver-controlled plugins. Google Calendar v1 is strictly read-only."""
from __future__ import annotations
import hashlib, secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode
from typing import Any
import httpx
from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.core.config import get_settings
from app.core.database import get_db
from app.models.cuaf import CuafAuditEvent, CuafPermissionGrant
from app.models.plugins import PluginConnection, PluginOAuthState
from app.models.calendar_intelligence import CalendarSyncState, ExternalCalendarEvent
from app.services.caregiver_permissions import require_request_caregiver_permission
from app.services.cuaf import CUAF_POLICY_VERSION, require_standing_permission

def _google_calendar_enabled() -> bool:
    return bool(get_settings().google_calendar_enabled)


def _google_calendar_available() -> bool:
    """Only advertise availability when the operator flag and all secrets are usable."""
    settings = get_settings()
    if not settings.google_calendar_enabled:
        return False
    provider_values = (
        settings.google_oauth_client_id,
        settings.google_oauth_client_secret,
        settings.google_oauth_redirect_uri,
    )
    if not all(
        isinstance(value, str) and value.strip() and value == value.strip()
        for value in provider_values
    ):
        return False
    encryption_keys = [settings.plugin_token_encryption_key.strip()]
    encryption_keys.extend(
        value.strip()
        for value in settings.plugin_token_encryption_previous_keys.split(",")
        if value.strip()
    )
    if not encryption_keys[0]:
        return False
    try:
        for key in encryption_keys:
            Fernet(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        return False
    return True


def require_google_calendar_enabled() -> None:
    """Fail closed for every operational Google Calendar endpoint."""
    if not _google_calendar_enabled():
        raise HTTPException(503, "Google Calendar is temporarily unavailable.")
    if not _google_calendar_available():
        raise HTTPException(503, "Google Calendar is not configured yet.")


router = APIRouter(prefix="/plugins", tags=["caregiver plugins"])
INTEGRATION = "google_calendar"
GOOGLE_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
PLUGIN_MANIFEST = {
    "id": INTEGRATION,
    "version": "1.0.0",
    "name": "Google Calendar",
    "category": "Calendar",
    "description": "Read selected calendars and upcoming events.",
    "provider": "Google",
    "oauth_scopes": [GOOGLE_SCOPE],
    "capabilities": ["calendar.read"],
    "access_mode": "read_only",
    "marketplace_distribution": False,
}
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_API = "https://www.googleapis.com/calendar/v3"

class OAuthCallback(BaseModel):
    code: str = Field(min_length=10, max_length=4096)
    state: str = Field(min_length=20, max_length=512)

def _identity(request: Request, db: Session, permission: str = "view_lcr"):
    person = getattr(request.state, "scoped_person_id", None)
    caregiver = getattr(request.state, "scoped_caregiver_id", None)
    if not person or not caregiver:
        raise HTTPException(401, "A verified caregiver session is required.")
    require_request_caregiver_permission(request, db, permission)
    return str(person), str(caregiver)

def _settings():
    s = get_settings()
    if not s.google_calendar_enabled:
        raise HTTPException(503, "Google Calendar is temporarily unavailable.")
    if not _google_calendar_available():
        raise HTTPException(503, "Google Calendar is not configured yet.")
    return s

def _fernet_keys():
    settings = _settings()
    raw_keys = [settings.plugin_token_encryption_key.strip()]
    raw_keys.extend(
        value.strip() for value in settings.plugin_token_encryption_previous_keys.split(",")
        if value.strip()
    )
    try:
        return [Fernet(value.encode("ascii")) for value in raw_keys]
    except (ValueError, UnicodeEncodeError):
        raise HTTPException(503, "Secure integration storage is not configured.") from None

def _fernet():
    return _fernet_keys()[0]

def _enc(v: str):
    return _fernet().encrypt(v.encode()).decode("ascii")

def _dec(v: str | None):
    if not v:
        raise HTTPException(409, "Reconnect Google Calendar to continue.")
    try:
        ciphertext = v.encode("ascii")
        for cipher in _fernet_keys():
            try:
                return cipher.decrypt(ciphertext).decode()
            except InvalidToken:
                continue
    except (ValueError, UnicodeEncodeError):
        pass
    raise HTTPException(503, "The saved connection cannot be opened securely.") from None

def _rotate_ciphertext(value: str | None) -> str | None:
    """Rewrap ciphertext with the active key while accepting the configured previous keyring."""
    if not value:
        return value
    try:
        rotated = MultiFernet(_fernet_keys()).rotate(value.encode("ascii"))
        return rotated.decode("ascii")
    except (InvalidToken, ValueError, UnicodeEncodeError):
        raise HTTPException(503, "Encrypted integration data could not be rotated safely.") from None


def _connection(db, person, caregiver):
    row = db.query(PluginConnection).filter_by(person_id=person, caregiver_id=caregiver, integration=INTEGRATION, status="connected", revoked_at=None).first()
    if row is None: raise HTTPException(404, "Connect Google Calendar first.")
    return row

def _audit(db, person, caregiver, kind, outcome, details):
    db.add(CuafAuditEvent(person_id=person, caregiver_id=caregiver, event_type=kind, outcome=outcome, policy_version=CUAF_POLICY_VERSION, details=details))

async def _token(db, row):
    now = datetime.now(timezone.utc)
    if row.token_expires_at and row.token_expires_at > now + timedelta(seconds=90):
        access_token = _dec(row.access_token_ciphertext)
        refresh_token = _dec(row.refresh_token_ciphertext)
        row.access_token_ciphertext = _enc(access_token)
        row.refresh_token_ciphertext = _enc(refresh_token)
        db.add(row)
        return access_token
    s = _settings()
    refresh_token = _dec(row.refresh_token_ciphertext)
    row.refresh_token_ciphertext = _enc(refresh_token)
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(GOOGLE_TOKEN, data={"client_id":s.google_oauth_client_id,"client_secret":s.google_oauth_client_secret,"refresh_token":refresh_token,"grant_type":"refresh_token"})
    if r.status_code != 200:
        row.status, row.last_error_code = "reauth_required", "google_token_refresh_failed"
        db.add(row); db.commit()
        raise HTTPException(409, "Reconnect Google Calendar to continue.")
    data = r.json()
    if not isinstance(data.get("access_token"), str): raise HTTPException(502, "Google did not return a usable access token.")
    row.access_token_ciphertext = _enc(data["access_token"])
    row.token_expires_at = now + timedelta(seconds=max(60, int(data.get("expires_in",3600))))
    row.last_error_code = None
    db.add(row)
    return data["access_token"]

async def _google_get(url, token, params=None):
    async with httpx.AsyncClient(timeout=25) as client:
        r = await client.get(url, headers={"Authorization":f"Bearer {token}"}, params=params)
    if r.status_code == 401: raise HTTPException(409, "Reconnect Google Calendar to continue.")
    if r.status_code == 403: raise HTTPException(403, "Google Calendar access was not granted.")
    if r.status_code >= 400: raise HTTPException(502, "Google Calendar is temporarily unavailable.")
    data = r.json()
    if not isinstance(data, dict): raise HTTPException(502, "Google Calendar returned an unexpected response.")
    return data

def _purge_expired_calendar_grants(db, person: str, caregiver: str) -> int:
    """Expire standing grants and delete their retained provider content."""
    now = datetime.now(timezone.utc)
    grants = db.query(CuafPermissionGrant).filter(
        CuafPermissionGrant.person_id == person,
        CuafPermissionGrant.caregiver_id == caregiver,
        CuafPermissionGrant.integration == INTEGRATION,
        CuafPermissionGrant.revoked_at.is_(None),
        CuafPermissionGrant.expires_at.is_not(None),
        CuafPermissionGrant.expires_at <= now,
    ).with_for_update().all()
    for grant in grants:
        calendar_id = grant.resource_scope.get("calendar_id") if isinstance(grant.resource_scope, dict) else None
        grant.revoked_at = now
        grant.revocation_reason = "permission_expired"
        if isinstance(calendar_id, str) and calendar_id:
            db.query(ExternalCalendarEvent).filter_by(
                person_id=person, caregiver_id=caregiver, integration=INTEGRATION, calendar_id=calendar_id,
            ).delete(synchronize_session=False)
            db.query(CalendarSyncState).filter_by(
                person_id=person, caregiver_id=caregiver, integration=INTEGRATION, calendar_id=calendar_id,
            ).delete(synchronize_session=False)
            _audit(db, person, caregiver, "plugin.permission.expired", "expired", {
                "integration": INTEGRATION,
                "calendar_id_sha256": hashlib.sha256(calendar_id.encode()).hexdigest(),
                "local_calendar_data_deleted": True,
            })
    if grants:
        db.commit()
    return len(grants)


@router.get("")
def registry(request: Request, db: Session = Depends(get_db)):
    person, caregiver = _identity(request, db, "view_lcr")
    if not _google_calendar_available():
        # Do not run expiry cleanup or mutate existing grants/data while paused or unconfigured.
        reason = "temporarily_paused" if not _google_calendar_enabled() else "not_configured"
        return {"plugins":[{**PLUGIN_MANIFEST,"status":"unavailable","available":False,"unavailable_reason":reason,"connected_at":None,"last_sync_at":None}],"marketplace_enabled":False}
    _purge_expired_calendar_grants(db, person, caregiver)
    row = db.query(PluginConnection).filter_by(person_id=person, caregiver_id=caregiver, integration=INTEGRATION).first()
    return {"plugins":[{**PLUGIN_MANIFEST,"status":row.status if row else "not_connected","available":True,"connected_at":row.connected_at.isoformat() if row and row.connected_at else None,"last_sync_at":row.last_sync_at.isoformat() if row and row.last_sync_at else None}],"marketplace_enabled":False}


@router.get("/activity")
def plugin_activity(request: Request, db: Session = Depends(get_db)):
    person, caregiver = _identity(request, db, "view_lcr")
    rows = db.query(CuafAuditEvent).filter(
        CuafAuditEvent.person_id == person,
        CuafAuditEvent.caregiver_id == caregiver,
        CuafAuditEvent.event_type.like("plugin.%"),
    ).order_by(CuafAuditEvent.created_at.desc()).limit(30).all()
    return {"items": [{
        "event_type": row.event_type,
        "outcome": row.outcome,
        "occurred_at": row.created_at.isoformat() if row.created_at else None,
        "details": row.details if isinstance(row.details, dict) else {},
    } for row in rows]}

@router.post("/google/oauth/start" , dependencies=[Depends(require_google_calendar_enabled)])
def oauth_start(request: Request, db: Session = Depends(get_db)):
    person, caregiver = _identity(request, db)
    s = _settings(); _fernet(); state = secrets.token_urlsafe(36)
    db.query(PluginOAuthState).filter(
        PluginOAuthState.person_id == person,
        PluginOAuthState.caregiver_id == caregiver,
        PluginOAuthState.expires_at <= datetime.now(timezone.utc),
    ).delete(synchronize_session=False)
    db.add(PluginOAuthState(state_sha256=hashlib.sha256(state.encode()).hexdigest(),person_id=person,caregiver_id=caregiver,integration=INTEGRATION,redirect_uri=s.google_oauth_redirect_uri,expires_at=datetime.now(timezone.utc)+timedelta(minutes=10)))
    _audit(db,person,caregiver,"plugin.oauth.started","pending",{"integration":INTEGRATION}); db.commit()
    params={"client_id":s.google_oauth_client_id,"redirect_uri":s.google_oauth_redirect_uri,"response_type":"code","scope":GOOGLE_SCOPE,"access_type":"offline","prompt":"consent","include_granted_scopes":"true","state":state}
    return {"authorization_url":"https://accounts.google.com/o/oauth2/v2/auth?"+urlencode(params),"expires_in_seconds":600}

@router.post("/google/oauth/callback" , dependencies=[Depends(require_google_calendar_enabled)])
async def oauth_callback(payload: OAuthCallback, request: Request, db: Session = Depends(get_db)):
    person, caregiver = _identity(request, db); s = _settings(); _fernet()
    row = db.query(PluginOAuthState).filter_by(state_sha256=hashlib.sha256(payload.state.encode()).hexdigest(),person_id=person,caregiver_id=caregiver,integration=INTEGRATION).filter(PluginOAuthState.consumed_at.is_(None),PluginOAuthState.expires_at>datetime.now(timezone.utc)).with_for_update().first()
    if row is None or row.redirect_uri != s.google_oauth_redirect_uri: raise HTTPException(400,"This connection request expired. Start again.")
    row.consumed_at=datetime.now(timezone.utc); db.add(row); db.commit()
    async with httpx.AsyncClient(timeout=25) as client:
        r=await client.post(GOOGLE_TOKEN,data={"code":payload.code,"client_id":s.google_oauth_client_id,"client_secret":s.google_oauth_client_secret,"redirect_uri":s.google_oauth_redirect_uri,"grant_type":"authorization_code"})
    if r.status_code != 200: raise HTTPException(502,"Google could not complete the connection. Please try again.")
    data=r.json(); access=data.get("access_token"); refresh=data.get("refresh_token")
    returned_scopes = set(str(data.get("scope") or GOOGLE_SCOPE).split())
    if GOOGLE_SCOPE not in returned_scopes:
        raise HTTPException(502,"Google did not grant the required read-only calendar access.")
    if not isinstance(access,str) or not access or not isinstance(refresh,str) or not refresh: raise HTTPException(502,"Google did not provide secure offline access.")
    db.execute(text("SELECT set_config('app.current_person_id', :p, true), set_config('app.current_caregiver_id', :c, true)"),{"p":person,"c":caregiver})
    connection=db.query(PluginConnection).filter_by(person_id=person,caregiver_id=caregiver,integration=INTEGRATION).with_for_update().first()
    if connection is None: connection=PluginConnection(person_id=person,caregiver_id=caregiver,integration=INTEGRATION)
    connection.status="connected"; connection.connected_at=datetime.now(timezone.utc)
    connection.access_token_ciphertext=_enc(access); connection.refresh_token_ciphertext=_enc(refresh)
    connection.token_expires_at=datetime.now(timezone.utc)+timedelta(seconds=max(60,int(data.get("expires_in",3600))))
    connection.granted_scopes=[x for x in str(data.get("scope") or GOOGLE_SCOPE).split() if x]
    connection.revoked_at=None; connection.last_error_code=None; db.add(connection)
    _audit(db,person,caregiver,"plugin.connected","success",{"integration":INTEGRATION,"access_mode":"read_only"}); db.commit()
    return {"connected":True,"integration":INTEGRATION,"status":"connected","access_mode":"read_only"}

@router.get("/google/calendars" , dependencies=[Depends(require_google_calendar_enabled)])
async def calendars(request: Request, db: Session = Depends(get_db)):
    person, caregiver=_identity(request,db); row=_connection(db,person,caregiver)
    data=await _google_get(f"{GOOGLE_API}/users/me/calendarList",await _token(db,row),{"maxResults":250}); db.commit()
    return {"calendars":[{"id":str(x["id"])[:240],"name":str(x.get("summary") or "Calendar")[:200],"primary":x.get("primary") is True,"access_role":str(x.get("accessRole"))} for x in data.get("items",[]) if isinstance(x,dict) and x.get("id") and x.get("accessRole") in {"owner","writer","reader"}]}

@router.post("/google/calendars/{calendar_id}/permission" , dependencies=[Depends(require_google_calendar_enabled)])
async def grant_calendar(calendar_id: str, request: Request, db: Session = Depends(get_db)):
    person, caregiver=_identity(request,db); connection=_connection(db,person,caregiver)
    if not calendar_id or len(calendar_id)>240: raise HTTPException(422,"Choose a valid calendar.")
    provider_calendars=await _google_get(f"{GOOGLE_API}/users/me/calendarList",await _token(db,connection),{"maxResults":250})
    if not any(isinstance(item,dict) and str(item.get("id"))==calendar_id for item in provider_calendars.get("items",[])):
        raise HTTPException(404,"That calendar is not available in the connected Google account.")
    row=db.query(CuafPermissionGrant).filter_by(person_id=person,caregiver_id=caregiver,integration=INTEGRATION,capability="calendar.read",revoked_at=None).filter(CuafPermissionGrant.resource_scope["calendar_id"].astext==calendar_id).with_for_update().first()
    expiry=datetime.now(timezone.utc)+timedelta(days=90)
    if row is None: row=CuafPermissionGrant(person_id=person,caregiver_id=caregiver,integration=INTEGRATION,capability="calendar.read",resource_scope={"calendar_id":calendar_id},granted_by_caregiver_id=caregiver,expires_at=expiry)
    else: row.expires_at=expiry
    db.add(row); _audit(db,person,caregiver,"plugin.permission.granted","granted",{"integration":INTEGRATION,"capability":"calendar.read","calendar_id_sha256":hashlib.sha256(calendar_id.encode()).hexdigest(),"expires_at":expiry.isoformat()}); db.commit()
    return {"granted":True,"expires_at":expiry.isoformat()}

def _require_calendar_grant(db, person, caregiver, calendar_id):
    return require_standing_permission(
        db, person_id=person, caregiver_id=caregiver,
        integration=INTEGRATION, capability="calendar.read",
        resource_id=calendar_id,
    )

@router.delete("/google/calendars/{calendar_id}/permission" , dependencies=[Depends(require_google_calendar_enabled)])
def revoke_calendar(calendar_id: str, request: Request, db: Session = Depends(get_db)):
    person,caregiver=_identity(request,db)
    row=db.query(CuafPermissionGrant).filter_by(person_id=person,caregiver_id=caregiver,integration=INTEGRATION,capability="calendar.read",revoked_at=None).filter(CuafPermissionGrant.resource_scope["calendar_id"].astext==calendar_id).with_for_update().first()
    if row is None: raise HTTPException(404,"Calendar permission not found.")
    row.revoked_at=datetime.now(timezone.utc); row.revocation_reason="caregiver_revoked"
    # Revoking a calendar also deletes its locally retained external event content and sync checkpoint.
    db.query(ExternalCalendarEvent).filter_by(person_id=person, caregiver_id=caregiver, integration=INTEGRATION, calendar_id=calendar_id).delete(synchronize_session=False)
    db.query(CalendarSyncState).filter_by(person_id=person, caregiver_id=caregiver, integration=INTEGRATION, calendar_id=calendar_id).delete(synchronize_session=False)
    _audit(db,person,caregiver,"plugin.permission.revoked","revoked",{"integration":INTEGRATION,"calendar_id_sha256":hashlib.sha256(calendar_id.encode()).hexdigest(),"local_calendar_data_deleted":True}); db.commit()
    return {"revoked":True}

@router.get("/google/events" , dependencies=[Depends(require_google_calendar_enabled)])
async def events(request: Request, calendar_id: str=Query(min_length=1,max_length=240), time_min: datetime|None=None, time_max: datetime|None=None, db: Session=Depends(get_db)):
    person,caregiver=_identity(request,db,"view_lcr"); _require_calendar_grant(db,person,caregiver,calendar_id)
    start=time_min or datetime.now(timezone.utc); end=time_max or start+timedelta(days=30)
    if start.tzinfo is None or end.tzinfo is None or end<=start or end-start>timedelta(days=90): raise HTTPException(422,"Choose a valid date range of 90 days or less.")
    row=_connection(db,person,caregiver); data=await _google_get(f"{GOOGLE_API}/calendars/{quote(calendar_id, safe='')}/events",await _token(db,row),{"timeMin":start.isoformat(),"timeMax":end.isoformat(),"singleEvents":"true","orderBy":"startTime","maxResults":100})
    row.last_sync_at=datetime.now(timezone.utc); row.last_error_code=None; db.add(row)
    items=data.get("items",[]) if isinstance(data.get("items"),list) else []
    _audit(db,person,caregiver,"plugin.calendar.read","success",{"integration":INTEGRATION,"calendar_id_sha256":hashlib.sha256(calendar_id.encode()).hexdigest(),"event_count":len(items)}); db.commit()
    return {"calendar_id":calendar_id,"events":[{"id":str(x["id"]),"summary":str(x.get("summary") or "Untitled event")[:300],"start":x.get("start") or {},"end":x.get("end") or {},"location":str(x.get("location") or "")[:500],"status":x.get("status") or "unknown","updated":x.get("updated"),"source":"Google Calendar","record_status":"external_unreviewed"} for x in items if isinstance(x,dict) and x.get("id")]}

@router.delete("/google/connection" , dependencies=[Depends(require_google_calendar_enabled)])
async def disconnect(request: Request, db: Session=Depends(get_db)):
    person,caregiver=_identity(request,db)
    row=db.query(PluginConnection).filter_by(person_id=person,caregiver_id=caregiver,integration=INTEGRATION).with_for_update().first()
    if row is None: return {"disconnected":True}
    token=None
    try: token=_dec(row.access_token_ciphertext)
    except HTTPException: pass
    row.status="revoked"; row.revoked_at=datetime.now(timezone.utc); row.access_token_ciphertext=None; row.refresh_token_ciphertext=None; row.token_expires_at=None
    grants=db.query(CuafPermissionGrant).filter_by(person_id=person,caregiver_id=caregiver,integration=INTEGRATION,revoked_at=None).with_for_update().all()
    for grant in grants: grant.revoked_at=datetime.now(timezone.utc); grant.revocation_reason="integration_disconnected"
    # Disconnection removes retained external calendar content and provider sync cursors.
    deleted_events=db.query(ExternalCalendarEvent).filter_by(person_id=person,caregiver_id=caregiver,integration=INTEGRATION).delete(synchronize_session=False)
    deleted_sync_states=db.query(CalendarSyncState).filter_by(person_id=person,caregiver_id=caregiver,integration=INTEGRATION).delete(synchronize_session=False)
    _audit(db,person,caregiver,"plugin.disconnected","revoked",{"integration":INTEGRATION,"local_events_deleted":deleted_events,"sync_states_deleted":deleted_sync_states}); db.commit()
    if token:
        try:
            async with httpx.AsyncClient(timeout=8) as client: await client.post("https://oauth2.googleapis.com/revoke",data={"token":token})
        except Exception: pass
    return {"disconnected":True,"permissions_revoked":len(grants)}
