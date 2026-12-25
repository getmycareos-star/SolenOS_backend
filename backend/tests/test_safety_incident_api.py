import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base, get_db
from app.main import app
from app.models.anonymous_session import AnonymousSession
from app.models.care import Caregiver, Evidence, Person
from app.models.care_continuity import CareAssertion
from app.models.caregiver_access import CaregiverAccessGrant


engine = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(
    autocommit=False, autoflush=False, bind=engine, expire_on_commit=False,
)


def override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture(autouse=True)
def safety_api_database():
    Base.metadata.create_all(bind=engine)
    app.dependency_overrides[get_db] = override_get_db
    yield
    app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=engine)


def authorized_client(person_id: str, caregiver_id: str = "caregiver-1") -> TestClient:
    token = f"safety-test-token-{person_id}"
    db = TestingSessionLocal()
    try:
        person = Person(id=person_id, name="Test Care Recipient")
        caregiver = Caregiver(
            id=caregiver_id, name="Test Caregiver", relationship="family",
            person_id=person_id,
        )
        secondary_caregiver = Caregiver(
            id="caregiver-2", name="Zed Caregiver", relationship="family",
            person_id=person_id,
        )
        grant = CaregiverAccessGrant(
            id=f"grant-{person_id}-{caregiver_id}",
            person_id=person_id,
            caregiver_id=caregiver_id,
            role="primary",
            access_scope="full_record",
            status="active",
            permissions=["view_lcr", "add_evidence", "correct_records", "manage_handoffs"],
            can_manage_members=True,
            granted_by_caregiver_id=caregiver_id,
        )
        secondary_grant = CaregiverAccessGrant(
            id=f"grant-{person_id}-caregiver-2",
            person_id=person_id,
            caregiver_id="caregiver-2",
            role="family",
            access_scope="full_record",
            status="active",
            permissions=["view_lcr", "add_evidence", "correct_records", "manage_handoffs"],
            can_manage_members=False,
            granted_by_caregiver_id=caregiver_id,
        )
        session = AnonymousSession(
            person_id=person_id,
            caregiver_id=caregiver_id,
            token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        )
        db.add_all([person, caregiver, secondary_caregiver, grant, secondary_grant, session])
        db.commit()
    finally:
        db.close()
    client = TestClient(app)
    client.headers.update({"Authorization": f"Bearer {token}"})
    return client


def create_incident(
    client: TestClient,
    person_id: str,
    category: str,
    summary: str,
    reporter_kind: str = "unsure",
    reporter_label: str | None = None,
) -> dict:
    response = client.post(
        f"/api/v1/safety/incidents/{person_id}",
        json={
            "category": category,
            "summary": summary,
            "event_occurred_at": None,
            "event_time_precision": "unknown",
            "reporter_kind": reporter_kind,
            "reporter_label": reporter_label,
            "evidence_ids": [],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_safety_incident_keeps_external_reporter_separate_from_authenticated_recorder():
    client = authorized_client("person-1")
    incident = create_incident(
        client,
        "person-1",
        "fall_or_near_fall",
        "Aunt Mary reported a fall near the bed.",
        reporter_kind="family_member",
        reporter_label="Aunt Mary",
    )
    assert incident["created_by_label"] == "Test Caregiver"
    assert incident["recorded_by_caregiver_id"] == "caregiver-1"
    assert incident["reported_by_label"] == "Aunt Mary"
    assert incident["reported_by_caregiver_id"] is None


def test_safety_incident_supervision_and_follow_up_lifecycle_is_scoped_and_gated():
    client = authorized_client("person-1")
    incident = create_incident(
        client, "person-1", "supervision_or_left_alone",
        "Caregiver reports an overnight supervision gap.",
    )
    incident_id = incident["id"]
    assert incident["created_by_label"] == "Test Caregiver"
    assert incident["recorded_by_caregiver_id"] == "caregiver-1"
    assert incident["reported_by_caregiver_id"] is None
    assert incident["reported_by_label"] == "Not sure"

    supervision = client.patch(
        f"/api/v1/safety/incidents/{incident_id}",
        json={
            "action": "record_supervision_review",
            "supervision_need": "continuous_presence",
            "coverage_status": "gap",
            "left_alone_outcome": "unsafe_situation_reported",
            "coverage_window_start": "2026-12-01T20:00:00+00:00",
            "coverage_window_end": "2026-12-02T06:00:00+00:00",
            "context": "Family member was not available for the overnight period.",
            "evidence_ids": [],
        },
    )
    assert supervision.status_code == 200, supervision.text
    current = supervision.json()
    assert current["current_supervision_reviews"][0]["coverage_status"] == "gap"
    assert current["current_supervision_reviews"][0]["reported_by_label"] == "Test Caregiver"

    assigned_caregivers = client.get("/api/v1/safety/caregivers/person-1")
    assert assigned_caregivers.status_code == 200, assigned_caregivers.text
    assert assigned_caregivers.json()["caregivers"][0]["id"] == "caregiver-1"

    follow_up = client.patch(
        f"/api/v1/safety/incidents/{incident_id}",
        json={
            "action": "record_follow_up",
            "next_step": "Confirm the overnight check-in arrangement with the family.",
            "assigned_to": "caregiver-1",
            "related_supervision_review_id": current["current_supervision_reviews"][0]["review_id"],
            "evidence_ids": [],
        },
    )
    assert follow_up.status_code == 200, follow_up.text
    follow_up_id = follow_up.json()["follow_ups"][0]["follow_up_id"]
    assert follow_up.json()["follow_ups"][0]["status"] == "awaiting_acceptance"

    reassigned = client.patch(
        f"/api/v1/safety/incidents/{incident_id}",
        json={
            "action": "reassign_follow_up",
            "follow_up_id": follow_up_id,
            "assigned_to": "caregiver-2",
            "assignment_note": "The original owner is unavailable for this follow-up.",
        },
    )
    assert reassigned.status_code == 200, reassigned.text
    assert reassigned.json()["follow_ups"][0]["assigned_to"] == "caregiver-2"
    assert reassigned.json()["follow_ups"][0]["status"] == "awaiting_acceptance"

    reassigned_back = client.patch(
        f"/api/v1/safety/incidents/{incident_id}",
        json={
            "action": "reassign_follow_up",
            "follow_up_id": follow_up_id,
            "assigned_to": "caregiver-1",
            "assignment_note": "The primary caregiver is taking responsibility again.",
        },
    )
    assert reassigned_back.status_code == 200, reassigned_back.text
    assert reassigned_back.json()["follow_ups"][0]["assigned_to"] == "caregiver-1"

    premature_resolution = client.patch(
        f"/api/v1/safety/incidents/{incident_id}",
        json={
            "action": "change_status",
            "status": "resolved",
            "resolution_note": "Attempted premature resolution.",
        },
    )
    assert premature_resolution.status_code == 422, premature_resolution.text

    accepted = client.patch(
        f"/api/v1/safety/incidents/{incident_id}",
        json={"action": "update_follow_up", "follow_up_id": follow_up_id, "status": "accepted"},
    )
    assert accepted.status_code == 200, accepted.text
    completed = client.patch(
        f"/api/v1/safety/incidents/{incident_id}",
        json={
            "action": "update_follow_up",
            "follow_up_id": follow_up_id,
            "status": "completed",
            "note": "The family confirmed the overnight check-in arrangement.",
        },
    )
    assert completed.status_code == 200, completed.text

    resolved = client.patch(
        f"/api/v1/safety/incidents/{incident_id}",
        json={
            "action": "change_status",
            "status": "resolved",
            "resolution_note": "The coverage arrangement was confirmed and the follow-up was completed.",
        },
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["status"] == "resolved"

    cross_person_read = client.get("/api/v1/safety/incidents/person-2")
    assert cross_person_read.status_code == 403
    cross_person_write = client.post(
        "/api/v1/safety/incidents/person-2",
        json={
            "category": "fall_or_near_fall",
            "summary": "Attempted cross-person write",
            "event_time_precision": "unknown",
            "evidence_ids": [],
        },
    )
    assert cross_person_write.status_code == 403


def test_hazard_verification_requires_accepted_care_record_evidence_and_reopens_on_withdrawal(monkeypatch):
    client = authorized_client("person-1")
    incident = create_incident(
        client, "person-1", "environmental_hazard",
        "Loose rug at the bathroom entrance.",
    )
    incident_id = incident["id"]
    evidence_id = "hazard-verification-evidence"

    db = TestingSessionLocal()
    try:
        db.add(Evidence(
            id=evidence_id,
            person_id="person-1",
            type="note",
            source_text="Caregiver checked the entrance after removing the loose rug.",
            uploaded_by_caregiver_id="caregiver-1",
            source_type="caregiver_report",
            evidence_status="active",
        ))
        db.add(CareAssertion(
            id="reported-hazard-assertion",
            person_id="person-1",
            subject_type="environment",
            subject_id="bathroom-entrance",
            field="hazard_mitigation",
            assertion_kind="current_state",
            asserted_value="Loose rug removed and entrance checked",
            source_label="Caregiver report",
            source_text="Caregiver checked the entrance after removing the loose rug.",
            source_context={},
            evidence_ids=[evidence_id],
            assertion_status="reported",
            epistemic_state="reported",
            created_by_caregiver_id="caregiver-1",
        ))
        db.commit()
    finally:
        db.close()

    unaccepted_verification = client.patch(
        f"/api/v1/safety/incidents/{incident_id}",
        json={
            "action": "record_hazard_mitigation",
            "action_taken": "Loose rug removed and entrance checked.",
            "status": "verified_complete",
            "verification_note": "The entrance was checked after removal.",
            "evidence_ids": [evidence_id],
        },
    )
    assert unaccepted_verification.status_code == 422, unaccepted_verification.text

    db = TestingSessionLocal()
    try:
        assertion = db.query(CareAssertion).filter_by(id="reported-hazard-assertion").one()
        assertion.assertion_status = "accepted"
        assertion.epistemic_state = "observed"
        db.commit()
    finally:
        db.close()

    monkeypatch.setattr(
        "app.api.safety.load_current_assertion_ids",
        lambda _db, _person_id: (set(), False),
    )
    unavailable_lineage = client.patch(
        f"/api/v1/safety/incidents/{incident_id}",
        json={
            "action": "record_hazard_mitigation",
            "action_taken": "Loose rug removed and entrance checked.",
            "status": "verified_complete",
            "verification_note": "The entrance was checked after removal.",
            "evidence_ids": [evidence_id],
        },
    )
    assert unavailable_lineage.status_code == 503, unavailable_lineage.text
    monkeypatch.undo()

    verified = client.patch(
        f"/api/v1/safety/incidents/{incident_id}",
        json={
            "action": "record_hazard_mitigation",
            "action_taken": "Loose rug removed and entrance checked.",
            "status": "verified_complete",
            "verification_note": "The entrance was checked after removal.",
            "evidence_ids": [evidence_id],
        },
    )
    assert verified.status_code == 200, verified.text
    assert verified.json()["hazard_mitigation"]["status"] == "verified_complete"

    db = TestingSessionLocal()
    try:
        db.query(Evidence).filter_by(id=evidence_id).update(
            {"evidence_status": "withdrawn"}, synchronize_session=False,
        )
        db.commit()
    finally:
        db.close()

    refreshed = client.get("/api/v1/safety/incidents/person-1")
    assert refreshed.status_code == 200, refreshed.text
    current = refreshed.json()["incidents"][0]
    assert current["source_review_state"] == "review_required"
    blocked_resolution = client.patch(
        f"/api/v1/safety/incidents/{incident_id}",
        json={
            "action": "change_status",
            "status": "resolved",
            "resolution_note": "Attempted resolution after source withdrawal.",
        },
    )
    assert blocked_resolution.status_code == 422, blocked_resolution.text
