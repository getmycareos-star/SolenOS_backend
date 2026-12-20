"""Server-generated request correlation IDs must match session lifecycle audit rows."""
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.core.database import Base, get_db, SessionLocal as DefaultSessionLocal
from app.main import app
from app.models.privacy_delivery import AuditLogEvent


engine = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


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


def _audit_request_id(session_id, action):
    with TestSessionLocal() as db:
        event = db.query(AuditLogEvent).filter_by(
            target_type="anonymous_session",
            target_id=session_id,
            action=action,
        ).one()
        return event.request_id


def test_session_lifecycle_audit_uses_server_generated_response_correlation_id():
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Audit recipient", "caregiver_name": "Audit caregiver"},
    )
    assert created.status_code == 201, created.text
    session = created.json()
    create_request_id = created.headers["X-Request-ID"]
    uuid.UUID(create_request_id)
    assert _audit_request_id(
        session["session_id"], "anonymous_session.created"
    ) == create_request_id

    refreshed = client.post(
        "/api/v1/sessions/refresh",
        headers={"Authorization": f"Bearer {session['access_token']}"},
    )
    assert refreshed.status_code == 200, refreshed.text
    refresh_request_id = refreshed.headers["X-Request-ID"]
    uuid.UUID(refresh_request_id)
    assert _audit_request_id(
        session["session_id"], "anonymous_session.refreshed"
    ) == refresh_request_id

    revoked = client.post(
        "/api/v1/sessions/revoke",
        headers={"Authorization": f"Bearer {refreshed.json()['access_token']}"},
    )
    assert revoked.status_code == 200, revoked.text
    revoke_request_id = revoked.headers["X-Request-ID"]
    uuid.UUID(revoke_request_id)
    assert _audit_request_id(
        session["session_id"], "anonymous_session.revoked"
    ) == revoke_request_id
    assert len({create_request_id, refresh_request_id, revoke_request_id}) == 3
