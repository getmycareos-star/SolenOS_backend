"""Browser-session cookie behavior and CSRF/origin boundary tests."""
import hashlib

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.core.database import Base, get_db, SessionLocal as DefaultSessionLocal
from app.main import app
from app.models.anonymous_session import AnonymousSession
from app.models.session_upload_capability import SessionUploadCapability


engine = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
TRUSTED_ORIGIN = "https://solenosai.netlify.app"


def override_get_db():
    db = TestSessionLocal()
    try:
        yield db
    finally:
        db.close()


def setup_function():
    Base.metadata.create_all(bind=engine)
    app.dependency_overrides[get_db] = override_get_db
    main_module.SessionLocal = TestSessionLocal


def teardown_function():
    app.dependency_overrides.clear()
    main_module.SessionLocal = DefaultSessionLocal
    Base.metadata.drop_all(bind=engine)


def test_browser_session_is_http_only_rotatable_and_never_returned_in_json(monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    client = TestClient(app, base_url=TRUSTED_ORIGIN)
    created = client.post(
        "/api/v1/sessions/anonymous",
        headers={"Origin": TRUSTED_ORIGIN, "Sec-Fetch-Site": "same-origin"},
        json={"name": "Cookie recipient", "caregiver_name": "Cookie caregiver"},
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["auth_mode"] == "http_only_cookie"
    assert "access_token" not in body
    set_cookie = created.headers.get("set-cookie", "")
    assert "solenos_session=" in set_cookie
    assert "httponly" in set_cookie.lower()
    assert "secure" in set_cookie.lower()
    assert "samesite=strict" in set_cookie.lower()

    original_cookie = client.cookies.get("solenos_session")
    assert original_cookie
    current = client.get(
        "/api/v1/sessions/current",
        headers={
            "Authorization": "Bearer cookie-session",
            "Origin": TRUSTED_ORIGIN,
            "Sec-Fetch-Site": "same-origin",
        },
    )
    assert current.status_code == 200, current.text
    current_body = current.json()
    assert current_body["auth_mode"] == "http_only_cookie"
    assert current_body["person"]["id"] == body["person"]["id"]
    assert current_body["caregiver"]["id"] == body["caregiver"]["id"]
    assert "access_token" not in current_body

    refreshed = client.post(
        "/api/v1/sessions/refresh",
        headers={
            "Authorization": "Bearer cookie-session",
            "Origin": TRUSTED_ORIGIN,
            "Sec-Fetch-Site": "same-origin",
        },
    )
    assert refreshed.status_code == 200, refreshed.text
    refreshed_body = refreshed.json()
    assert refreshed_body["auth_mode"] == "http_only_cookie"
    assert "access_token" not in refreshed_body
    rotated_cookie = client.cookies.get("solenos_session")
    assert rotated_cookie and rotated_cookie != original_cookie

    with TestSessionLocal() as db:
        row = db.query(AnonymousSession).filter_by(id=body["session_id"]).one()
        assert row.token_hash == hashlib.sha256(rotated_cookie.encode("utf-8")).hexdigest()
        assert row.token_hash != hashlib.sha256(original_cookie.encode("utf-8")).hexdigest()

    stale_bearer = client.get(
        f"/api/v1/persons/{body['person']['id']}",
        headers={"Authorization": f"Bearer {original_cookie}"},
    )
    assert stale_bearer.status_code == 401, stale_bearer.text

    revoked = client.post(
        "/api/v1/sessions/revoke",
        headers={
            "Authorization": "Bearer cookie-session",
            "Origin": TRUSTED_ORIGIN,
            "Sec-Fetch-Site": "same-origin",
        },
    )
    assert revoked.status_code == 200, revoked.text
    assert "solenos_session=" in revoked.headers.get("set-cookie", "")
    assert client.cookies.get("solenos_session") is None


def test_cookie_auth_rejects_cross_site_and_missing_origin_mutations(monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    client = TestClient(app, base_url=TRUSTED_ORIGIN)
    created = client.post(
        "/api/v1/sessions/anonymous",
        headers={"Origin": TRUSTED_ORIGIN, "Sec-Fetch-Site": "same-origin"},
        json={"name": "Origin recipient", "caregiver_name": "Origin caregiver"},
    )
    assert created.status_code == 201, created.text
    assert client.cookies.get("solenos_session")

    cross_site = client.post(
        "/api/v1/sessions/refresh",
        headers={
            "Authorization": "Bearer cookie-session",
            "Origin": "https://evil.example",
            "Sec-Fetch-Site": "cross-site",
        },
    )
    assert cross_site.status_code == 403, cross_site.text

    cross_site_document_write = client.post(
        "/api/v1/upload",
        headers={
            "Authorization": "Bearer cookie-session",
            "Origin": "https://evil.example",
            "Sec-Fetch-Site": "cross-site",
        },
        data={"person_id": "attacker-person", "caregiver_id": "attacker-caregiver", "evidence_type": "document"},
        files={"file": ("attack.txt", b"Cross-site write must be rejected.", "text/plain")},
    )
    assert cross_site_document_write.status_code == 403, cross_site_document_write.text

    missing_origin = client.post(
        "/api/v1/sessions/refresh",
        headers={
            "Authorization": "Bearer cookie-session",
            "Sec-Fetch-Site": "same-origin",
        },
    )
    assert missing_origin.status_code == 403, missing_origin.text

    cross_site_read = client.get(
        "/api/v1/sessions/current",
        headers={
            "Authorization": "Bearer cookie-session",
            "Sec-Fetch-Site": "cross-site",
        },
    )
    assert cross_site_read.status_code == 403, cross_site_read.text


def test_non_browser_bearer_clients_keep_compatibility_without_cookie_issuance(monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    client = TestClient(app, base_url="http://testserver")
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Bearer recipient", "caregiver_name": "Bearer caregiver"},
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["auth_mode"] == "bearer"
    assert body["access_token"]
    assert "solenos_session=" not in created.headers.get("set-cookie", "")



def test_account_login_issues_cookie_without_returning_browser_bearer(monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    client = TestClient(app, base_url=TRUSTED_ORIGIN)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Account recipient", "caregiver_name": "Account caregiver"},
    )
    assert created.status_code == 201, created.text
    anonymous = created.json()
    assert anonymous["access_token"]

    account = client.post(
        "/api/v1/accounts",
        headers={"Authorization": f"Bearer {anonymous['access_token']}"},
        json={"email": "cookie-login@example.test", "password": "Strong-test-password-2026!"},
    )
    assert account.status_code == 201, account.text

    login = client.post(
        "/api/v1/accounts/login",
        headers={"Origin": TRUSTED_ORIGIN, "Sec-Fetch-Site": "same-origin"},
        json={"email": "cookie-login@example.test", "password": "Strong-test-password-2026!"},
    )
    assert login.status_code == 200, login.text
    assert login.json()["auth_mode"] == "http_only_cookie"
    assert "access_token" not in login.json()
    assert "httponly" in login.headers.get("set-cookie", "").lower()

    current = client.get(
        "/api/v1/sessions/current",
        headers={
            "Authorization": "Bearer cookie-session",
            "Origin": TRUSTED_ORIGIN,
            "Sec-Fetch-Site": "same-origin",
        },
    )
    assert current.status_code == 200, current.text
    assert current.json()["person"]["id"] == anonymous["person"]["id"]
    assert current.json()["caregiver"]["id"] == anonymous["caregiver"]["id"]
    assert "access_token" not in current.json()



def test_invitation_acceptance_issues_http_only_cookie_without_browser_bearer(monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    client = TestClient(app, base_url=TRUSTED_ORIGIN)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Invitation recipient", "caregiver_name": "Primary caregiver"},
    )
    assert created.status_code == 201, created.text
    primary = created.json()
    primary_headers = {"Authorization": f"Bearer {primary['access_token']}"}

    invitation = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=primary_headers,
        json={"email": "invited-cookie@example.test", "expires_in_days": 7},
    )
    assert invitation.status_code == 201, invitation.text

    accepted = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        headers={"Origin": TRUSTED_ORIGIN, "Sec-Fetch-Site": "same-origin"},
        json={
            "token": invitation.json()["invitation_token"],
            "email": "invited-cookie@example.test",
            "password": "Strong-invited-password-2026!",
            "name": "Invited caregiver",
        },
    )
    assert accepted.status_code == 201, accepted.text
    assert accepted.json()["auth_mode"] == "http_only_cookie"
    assert "access_token" not in accepted.json()
    assert "httponly" in accepted.headers.get("set-cookie", "").lower()

    current = client.get(
        "/api/v1/sessions/current",
        headers={
            "Authorization": "Bearer cookie-session",
            "Origin": TRUSTED_ORIGIN,
            "Sec-Fetch-Site": "same-origin",
        },
    )
    assert current.status_code == 200, current.text
    assert current.json()["person"]["id"] == primary["person"]["id"]
    assert current.json()["caregiver"]["id"] == accepted.json()["caregiver_id"]
    assert "access_token" not in current.json()



def test_revoked_cookie_is_distinguished_from_absent_first_visit_cookie(monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setenv("APP_ENV", "test")
    client = TestClient(app, base_url=TRUSTED_ORIGIN)
    created = client.post(
        "/api/v1/sessions/anonymous",
        headers={"Origin": TRUSTED_ORIGIN, "Sec-Fetch-Site": "same-origin"},
        json={"name": "Revoked cookie recipient", "caregiver_name": "Caregiver"},
    )
    assert created.status_code == 201, created.text
    with TestSessionLocal() as db:
        session = db.query(AnonymousSession).filter_by(
            id=created.json()["session_id"]
        ).one()
        session.revoked_at = datetime.now(timezone.utc)
        db.commit()

    current = client.get(
        "/api/v1/sessions/current",
        headers={
            "Authorization": "Bearer cookie-session",
            "Origin": TRUSTED_ORIGIN,
            "Sec-Fetch-Site": "same-origin",
        },
    )
    assert current.status_code == 401
    assert current.headers.get("X-SolenOS-Session-State") == "invalid"



def test_document_upload_capability_is_single_use_and_restricted_to_upload_route(monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    client = TestClient(app, base_url=TRUSTED_ORIGIN)
    created = client.post(
        "/api/v1/sessions/anonymous",
        headers={"Origin": TRUSTED_ORIGIN, "Sec-Fetch-Site": "same-origin"},
        json={"name": "Upload recipient", "caregiver_name": "Upload caregiver"},
    )
    assert created.status_code == 201, created.text
    session = created.json()
    capability_response = client.post(
        "/api/v1/sessions/document-upload-capability",
        headers={
            "Authorization": "Bearer cookie-session",
            "Origin": TRUSTED_ORIGIN,
            "Sec-Fetch-Site": "same-origin",
        },
    )
    assert capability_response.status_code == 201, capability_response.text
    capability = capability_response.json()
    assert capability["purpose"] == "single_document_upload"
    assert capability["expires_in_seconds"] == 120
    upload_token = capability["upload_token"]
    second_capability_response = client.post(
        "/api/v1/sessions/document-upload-capability",
        headers={
            "Authorization": "Bearer cookie-session",
            "Origin": TRUSTED_ORIGIN,
            "Sec-Fetch-Site": "same-origin",
        },
    )
    assert second_capability_response.status_code == 201, second_capability_response.text
    second_upload_token = second_capability_response.json()["upload_token"]

    # The same opaque capability is not a session credential and cannot be
    # used to read session identity or any other protected API.
    wrong_route = client.get(
        "/api/v1/sessions/current",
        headers={"Authorization": f"Bearer {upload_token}"},
    )
    assert wrong_route.status_code == 401

    upload_data = {
        "person_id": session["person"]["id"],
        "caregiver_id": session["caregiver"]["id"],
        "evidence_type": "document",
    }
    uploaded = client.post(
        "/api/v1/upload",
        headers={"Authorization": f"Bearer {upload_token}"},
        data=upload_data,
        files={"file": ("care-note.txt", b"Care note: follow-up date not stated.", "text/plain")},
    )
    assert uploaded.status_code == 201, uploaded.text
    assert uploaded.json()["persisted"] is True

    second_upload = client.post(
        "/api/v1/upload",
        headers={"Authorization": f"Bearer {second_upload_token}"},
        data=upload_data,
        files={"file": ("care-note-second.txt", b"Second upload has distinct content.", "text/plain")},
    )
    assert second_upload.status_code == 201, second_upload.text

    replay = client.post(
        "/api/v1/upload",
        headers={"Authorization": f"Bearer {upload_token}"},
        data=upload_data,
        files={"file": ("replay.txt", b"Replay must not be accepted.", "text/plain")},
    )
    assert replay.status_code == 401, replay.text

    with TestSessionLocal() as db:
        rows = db.query(SessionUploadCapability).filter_by(
            session_id=session["session_id"]
        ).all()
        assert len(rows) == 2
        assert all(row.consumed_at is not None for row in rows)



def test_session_cookie_security_attributes_are_strict_in_production(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from starlette.requests import Request
    from starlette.responses import Response
    from app.core.session_cookies import set_session_cookie

    monkeypatch.setenv("APP_ENV", "production")
    request = Request({
        "type": "http",
        "method": "POST",
        "scheme": "https",
        "path": "/api/v1/sessions/anonymous",
        "query_string": b"",
        "headers": [(b"origin", TRUSTED_ORIGIN.encode("ascii"))],
        "server": ("solenosai.netlify.app", 443),
        "client": ("127.0.0.1", 54321),
    })
    response = Response()
    issued = set_session_cookie(
        response,
        request,
        "non-readable-session-secret",
        datetime.now(timezone.utc) + timedelta(days=365),
    )
    assert issued is True
    cookie = response.headers["set-cookie"].lower()
    assert "secure" in cookie
    assert "httponly" in cookie
    assert "samesite=strict" in cookie
    assert "path=/" in cookie
    assert "domain=" not in cookie



def test_session_refresh_invalidates_every_outstanding_upload_capability(monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    client = TestClient(app, base_url=TRUSTED_ORIGIN)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Rotation recipient", "caregiver_name": "Rotation caregiver"},
    )
    assert created.status_code == 201, created.text
    token = created.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    first = client.post(
        "/api/v1/sessions/document-upload-capability",
        headers=headers,
    )
    second = client.post(
        "/api/v1/sessions/document-upload-capability",
        headers=headers,
    )
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text

    refreshed = client.post("/api/v1/sessions/refresh", headers=headers)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["access_token"] != token

    with TestSessionLocal() as db:
        capabilities = db.query(SessionUploadCapability).filter_by(
            session_id=created.json()["session_id"]
        ).all()
        assert len(capabilities) == 2
        assert all(item.consumed_at is not None for item in capabilities)

    stale_capability = client.post(
        "/api/v1/upload",
        headers={"Authorization": f"Bearer {first.json()['upload_token']}"},
        data={
            "person_id": created.json()["person"]["id"],
            "caregiver_id": created.json()["caregiver"]["id"],
            "evidence_type": "document",
        },
        files={"file": ("stale.txt", b"Must not be accepted.", "text/plain")},
    )
    assert stale_capability.status_code == 401
