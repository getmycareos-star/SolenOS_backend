"""Regression tests for durable Open Loop dependency coordination."""
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.core.database import Base, get_db, SessionLocal as DefaultSessionLocal
from app.main import app
from app.models.open_loop import OpenLoopRecord

pytestmark = pytest.mark.session_security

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


def _session(client):
    response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Coordination test", "caregiver_name": "Family caregiver"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    return {"Authorization": f"Bearer {body['access_token']}"}


def _loop(client, headers, title):
    response = client.post(
        "/api/v1/open-loops",
        headers=headers,
        json={
            "loop_type": "unresolved_concern",
            "title": title,
            "description": f"Unresolved coordination matter: {title}",
            "evidence": [{"kind": "caregiver_report", "text": "Test report"}],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _add_dependency(client, headers, dependent_id, prerequisite_id):
    return client.post(
        f"/api/v1/open-loops/{dependent_id}/dependencies",
        headers=headers,
        json={"prerequisite_id": prerequisite_id, "mandatory": True},
    )


def test_dependency_cycle_is_rejected_for_the_complete_existing_path():
    client = TestClient(app)
    headers = _session(client)
    first = _loop(client, headers, "First prerequisite")
    second = _loop(client, headers, "Second step")
    third = _loop(client, headers, "Third step")

    assert _add_dependency(client, headers, second["id"], first["id"]).status_code == 200
    assert _add_dependency(client, headers, third["id"], second["id"]).status_code == 200

    cycle = _add_dependency(client, headers, first["id"], third["id"])
    assert cycle.status_code == 409, cycle.text
    assert "cycle" in cycle.json()["detail"].lower()


def test_reopening_prerequisite_reblocks_its_assigned_dependent():
    client = TestClient(app)
    headers = _session(client)
    prerequisite = _loop(client, headers, "Clinic response")
    dependent = _loop(client, headers, "Arrange next appointment")

    linked = _add_dependency(client, headers, dependent["id"], prerequisite["id"])
    assert linked.status_code == 200, linked.text
    assert linked.json()["blocked"] is True

    # Simulate an earlier, independently verified closure. The reopen endpoint
    # is the real API boundary under test; the direct setup avoids weakening
    # the production closure-evidence requirement just to construct history.
    db = TestSessionLocal()
    try:
        row = db.query(OpenLoopRecord).filter_by(id=prerequisite["id"]).one()
        row.status = "closed"
        row.closure_result = "verified"
        row.closed_at = datetime.now(timezone.utc)
        db.commit()
    finally:
        db.close()

    reassessed = client.post("/api/v1/open-loops/reassess", headers=headers, json={})
    assert reassessed.status_code == 200, reassessed.text
    current = client.get(f"/api/v1/open-loops/{dependent['id']}", headers=headers)
    assert current.status_code == 200, current.text
    assert current.json()["loop"]["status"] == "open"

    prerequisite_now = client.get(f"/api/v1/open-loops/{prerequisite['id']}", headers=headers).json()["loop"]
    reopened = client.post(
        f"/api/v1/open-loops/{prerequisite['id']}/reopen",
        headers=headers,
        json={
            "text": "The earlier closure needs to be reviewed because the clinic response changed.",
            "expected_version": prerequisite_now["version"],
        },
    )
    assert reopened.status_code == 200, reopened.text

    refreshed = client.get(f"/api/v1/open-loops/{dependent['id']}", headers=headers)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["loop"]["status"] == "blocked"


def test_reassessment_does_not_clear_a_non_dependency_block():
    client = TestClient(app)
    headers = _session(client)
    loop = _loop(client, headers, "Clarify the current support instructions")

    blocked = client.patch(
        f"/api/v1/open-loops/{loop['id']}",
        headers=headers,
        json={
            "status": "blocked",
            "reason": "The available information needs clarification before this can proceed.",
            "expected_version": loop["version"],
        },
    )
    assert blocked.status_code == 200, blocked.text
    assert blocked.json()["status"] == "blocked"

    reassessed = client.post("/api/v1/open-loops/reassess", headers=headers, json={})
    assert reassessed.status_code == 200, reassessed.text

    refreshed = client.get(f"/api/v1/open-loops/{loop['id']}", headers=headers)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["loop"]["status"] == "blocked"

def test_appointment_followup_refresh_cannot_clear_a_mandatory_dependency_block():
    from app.services.appointment_followup_sync import sync_appointment_followups

    client = TestClient(app)
    session_response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Appointment coordination test", "caregiver_name": "Family caregiver"},
    )
    assert session_response.status_code == 201, session_response.text
    session_body = session_response.json()
    headers = {"Authorization": f"Bearer {session_body['access_token']}"}
    person_id = session_body["person"]["id"]
    caregiver_id = session_body["caregiver"]["id"]
    workspace_id = "coordination-workspace-test"

    payload = {
        "followUps": [{
            "id": "stable-follow-up-id",
            "action": "Call the clinic to confirm the next appointment",
            "status": "open",
        }]
    }
    db = TestSessionLocal()
    try:
        sync_appointment_followups(
            db,
            person_id=person_id,
            caregiver_id=caregiver_id,
            workspace_id=workspace_id,
            payload=payload,
        )
        db.commit()
        follow_up = db.query(OpenLoopRecord).filter(
            OpenLoopRecord.person_id == person_id,
            OpenLoopRecord.source_type == "appointment_workspace_follow_up",
            OpenLoopRecord.source_id.like(f"{workspace_id}:%"),
        ).one()
        follow_up_id = follow_up.id
    finally:
        db.close()

    prerequisite = _loop(client, headers, "Clinic response must be recorded first")
    linked = _add_dependency(client, headers, follow_up_id, prerequisite["id"])
    assert linked.status_code == 200, linked.text
    assert linked.json()["blocked"] is True

    db = TestSessionLocal()
    try:
        sync_appointment_followups(
            db,
            person_id=person_id,
            caregiver_id=caregiver_id,
            workspace_id=workspace_id,
            payload=payload,
        )
        db.commit()
        refreshed = db.query(OpenLoopRecord).filter_by(id=follow_up_id).one()
        assert refreshed.status == "blocked"
        assert refreshed.dependency_blocked is True
    finally:
        db.close()

    current = client.get(f"/api/v1/open-loops/{follow_up_id}", headers=headers)
    assert current.status_code == 200, current.text
    attempted_open = client.patch(
        f"/api/v1/open-loops/{follow_up_id}",
        headers=headers,
        json={
            "status": "open",
            "expected_version": current.json()["loop"]["version"],
        },
    )
    assert attempted_open.status_code == 409, attempted_open.text

