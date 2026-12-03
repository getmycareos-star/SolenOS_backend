"""Authorization regression tests for the legacy /api document extractor.

The extractor is mounted outside /api/v1, so it must enforce the live
caregiver grant itself rather than relying on the scoped-session middleware.
"""
from datetime import datetime, timezone

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.core.database import Base, get_db, SessionLocal as DefaultSessionLocal
from app.main import app
from app.models.caregiver_access import CaregiverAccessGrant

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


def create_primary(client):
    response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Margaret", "caregiver_name": "Sarah"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_document_extraction_requires_an_active_document_grant():
    client = TestClient(app)
    primary = create_primary(client)
    headers = {"Authorization": f"Bearer {primary['access_token']}"}

    allowed = client.post(
        "/api/extract",
        headers=headers,
        files={"file": ("care-note.txt", b"Care note: slept well.", "text/plain")},
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["document"]["extracted_text"] == "Care note: slept well."

    db = TestSessionLocal()
    try:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=primary["person"]["id"],
            caregiver_id=primary["caregiver"]["id"],
        ).one()
        grant.status = "revoked"
        grant.revoked_at = datetime.now(timezone.utc)
        db.commit()
    finally:
        db.close()

    # Keep the session live deliberately: the endpoint must reject the revoked
    # grant independently, not rely on session revocation as a side effect.
    denied = client.post(
        "/api/extract",
        headers=headers,
        files={"file": ("care-note.txt", b"Private content.", "text/plain")},
    )
    assert denied.status_code == 403, denied.text
    assert "permission" in denied.text.lower()


def test_document_extraction_rejects_missing_bearer_session():
    client = TestClient(app)
    denied = client.post(
        "/api/extract",
        files={"file": ("care-note.txt", b"Private content.", "text/plain")},
    )
    assert denied.status_code == 401, denied.text
