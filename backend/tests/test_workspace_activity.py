import hashlib
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

import app.main as main_module
from app.core.database import Base, get_db, SessionLocal as DefaultSessionLocal
from app.main import app

pytestmark = pytest.mark.session_security

_test_database_url = os.environ.get("TEST_POSTGRES_URL")
if not _test_database_url or not _test_database_url.startswith(("postgresql://", "postgresql+")):
    raise RuntimeError("Workspace activity integration tests require PostgreSQL via TEST_POSTGRES_URL.")
if make_url(_test_database_url).host not in {"localhost", "127.0.0.1", "::1"}:
    raise RuntimeError("Integration tests refuse non-local PostgreSQL hosts.")
TEST_SCHEMA = "workspace_activity_" + uuid.uuid4().hex[:12]
admin_engine = create_engine(_test_database_url, pool_pre_ping=True)
with admin_engine.begin() as connection:
    connection.exec_driver_sql(f'CREATE SCHEMA "{TEST_SCHEMA}"')
engine = create_engine(
    _test_database_url, pool_pre_ping=True,
    connect_args={"options": f"-csearch_path={TEST_SCHEMA},public"},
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


def teardown_module():
    engine.dispose()
    with admin_engine.begin() as connection:
        connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{TEST_SCHEMA}" CASCADE')
    admin_engine.dispose()


def _create_session(client):
    response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Workspace activity test", "caregiver_name": "Primary caregiver"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _open(client, token, visit_id):
    return client.post(
        "/api/v1/workspace-activity/open",
        json={"visit_id": str(visit_id)},
        headers={"Authorization": f"Bearer {token}"},
    )




def _acknowledge(client, token, visit_id):
    return client.post(
        "/api/v1/workspace-activity/acknowledge",
        json={"visit_id": str(visit_id)},
        headers={"Authorization": f"Bearer {token}"},
    )


def test_first_visit_establishes_baseline_and_later_visit_shows_real_care_updates():
    from app.models.care import CareEvent, Correction, Evidence
    from app.models.collaboration import EvidenceUpload
    import hashlib
    client = TestClient(app)
    created = _create_session(client)
    token = created["access_token"]
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]

    first_visit_id = uuid.uuid4()
    first = _open(client, token, first_visit_id)
    assert first.status_code == 200, first.text
    assert first.json()["first_visit"] is True
    assert first.json()["activity"] == []
    assert first.json()["requires_acknowledgement"] is True
    first_ack = _acknowledge(client, token, first_visit_id)
    assert first_ack.status_code == 200, first_ack.text

    db = TestSessionLocal()
    try:
        event_time = db.execute(text("SELECT clock_timestamp()")).scalar_one()
        correction_time = event_time
        document_time = event_time
        event_id = str(uuid.uuid4())
        db.add(CareEvent(
            id=event_id,
            person_id=person_id,
            event_type="daily_care_update",
            status="recorded",
            title="A new care update",
            description="Synthetic test data only.",
            created_by_caregiver_id=caregiver_id,
            recorded_at=event_time,
        ))
        db.add(Correction(
            person_id=person_id,
            target_type="care_event",
            target_id=event_id,
            original_text="Original synthetic care update.",
            corrected_text="Corrected synthetic care update.",
            caregiver_id=caregiver_id,
            processing_status="completed",
            processed_at=correction_time,
        ))
        evidence_id = str(uuid.uuid4())
        db.add(Evidence(
            id=evidence_id,
            person_id=person_id,
            type="document",
            source_text="Synthetic document text for integration testing.",
            uploaded_by_caregiver_id=caregiver_id,
            uploaded_at=document_time,
        ))
        db.flush()
        db.add(EvidenceUpload(
            evidence_id=evidence_id,
            filename="synthetic-discharge-summary.pdf",
            mime_type="application/pdf",
            size_bytes=1,
            sha256=hashlib.sha256(b"x").hexdigest(),
        ))
        archived_id = str(uuid.uuid4())
        db.add(Evidence(
            id=archived_id,
            person_id=person_id,
            type="document",
            source_text="Archived synthetic document.",
            uploaded_by_caregiver_id=caregiver_id,
            uploaded_at=document_time,
            evidence_status="archived",
        ))
        db.flush()
        db.add(EvidenceUpload(
            evidence_id=archived_id,
            filename="archived-document.pdf",
            mime_type="application/pdf",
            size_bytes=1,
            sha256=hashlib.sha256(b"archived").hexdigest(),
        ))
        db.commit()
    finally:
        db.close()

    second_visit_id = uuid.uuid4()
    second = _open(client, token, second_visit_id)
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["first_visit"] is False
    assert {item["title"] for item in body["activity"]} == {
        "A new care update", "A care update was corrected", "synthetic-discharge-summary.pdf"
    }
    assert {item["type"] for item in body["activity"]} == {
        "care_update", "care_update_corrected", "document_added"
    }
    assert body["documents_visible"] is True
    assert body["activity_complete"] is True
    assert body["requires_acknowledgement"] is True

    # Retrying the same page-open request must not move the boundary or
    # duplicate a visit record.
    retry = _open(client, token, second_visit_id)
    assert retry.status_code == 200, retry.text
    assert retry.json()["previous_visit_at"] == body["previous_visit_at"]
    assert retry.json()["activity"] == body["activity"]

    second_ack = _acknowledge(client, token, second_visit_id)
    assert second_ack.status_code == 200, second_ack.text
    assert second_ack.json()["acknowledged"] is True
    repeated_ack = _acknowledge(client, token, second_visit_id)
    assert repeated_ack.status_code == 200, repeated_ack.text

    acknowledged_retry = _open(client, token, second_visit_id)
    assert acknowledged_retry.status_code == 200, acknowledged_retry.text
    assert acknowledged_retry.json()["activity"] == []
    assert acknowledged_retry.json()["requires_acknowledgement"] is False

    third = _open(client, token, uuid.uuid4())
    assert third.status_code == 200, third.text
    assert third.json()["activity"] == []
    assert third.json()["first_visit"] is False


def test_visit_requires_a_server_authenticated_caregiver():
    client = TestClient(app)
    response = client.post(
        "/api/v1/workspace-activity/open",
        json={"visit_id": str(uuid.uuid4())},
    )
    assert response.status_code == 401, response.text


def test_visit_boundaries_are_not_shared_between_caregivers():
    from app.models.anonymous_session import AnonymousSession
    from app.models.care import Caregiver
    from app.models.caregiver_access import CaregiverAccessGrant

    client = TestClient(app)
    created = _create_session(client)
    primary_token = created["access_token"]
    person_id = created["person"]["id"]
    primary_caregiver_id = created["caregiver"]["id"]

    primary_visit_id = uuid.uuid4()
    first = _open(client, primary_token, primary_visit_id)
    assert first.status_code == 200, first.text
    assert _acknowledge(client, primary_token, primary_visit_id).status_code == 200

    secondary_id = str(uuid.uuid4())
    secondary_token = str(uuid.uuid4()) + str(uuid.uuid4())
    db = TestSessionLocal()
    try:
        db.add(Caregiver(
            id=secondary_id,
            name="Second caregiver",
            relationship="family",
            person_id=person_id,
        ))
        db.flush()
        db.add(CaregiverAccessGrant(
            person_id=person_id,
            caregiver_id=secondary_id,
            role="family",
            access_scope="full_record",
            status="active",
            permissions=["view_lcr", "view_documents"],
            granted_by_caregiver_id=primary_caregiver_id,
        ))
        db.add(AnonymousSession(
            person_id=person_id,
            caregiver_id=secondary_id,
            token_hash=hashlib.sha256(secondary_token.encode()).hexdigest(),
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        ))
        db.commit()
    finally:
        db.close()

    second_caregiver_visit = _open(client, secondary_token, uuid.uuid4())
    assert second_caregiver_visit.status_code == 200, second_caregiver_visit.text
    assert second_caregiver_visit.json()["first_visit"] is True
    assert second_caregiver_visit.json()["activity"] == []



def test_recent_documents_are_hidden_when_caregiver_lacks_document_permission():
    from app.models.care import CareEvent, Evidence
    from app.models.caregiver_access import CaregiverAccessGrant
    from app.models.collaboration import EvidenceUpload

    client = TestClient(app)
    created = _create_session(client)
    token = created["access_token"]
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]

    first = _open(client, token, uuid.uuid4())
    assert first.status_code == 200, first.text

    db = TestSessionLocal()
    try:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=person_id, caregiver_id=caregiver_id
        ).one()
        grant.permissions = ["view_lcr"]
        db.flush()

        db.add(CareEvent(
            person_id=person_id,
            event_type="daily_care_update",
            status="recorded",
            title="Visible care update",
            description="Synthetic test data only.",
            created_by_caregiver_id=caregiver_id,
            recorded_at=datetime.now(timezone.utc) + timedelta(seconds=2),
        ))
        evidence_id = str(uuid.uuid4())
        db.add(Evidence(
            id=evidence_id,
            person_id=person_id,
            type="document",
            source_text="Restricted synthetic document text.",
            uploaded_by_caregiver_id=caregiver_id,
            uploaded_at=datetime.now(timezone.utc) + timedelta(seconds=1),
        ))
        db.flush()
        db.add(EvidenceUpload(
            evidence_id=evidence_id,
            filename="restricted-test-document.pdf",
            mime_type="application/pdf",
            size_bytes=1,
            sha256=hashlib.sha256(b"restricted").hexdigest(),
        ))
        db.commit()
    finally:
        db.close()

    response = _open(client, token, uuid.uuid4())
    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["title"] for item in body["activity"]] == ["Visible care update"]
    assert body["documents_visible"] is False
    assert body["activity_complete"] is False

def test_unacknowledged_page_open_cannot_hide_updates_on_the_next_visit():
    from app.models.care import CareEvent

    client = TestClient(app)
    created = _create_session(client)
    token = created["access_token"]
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]

    first_id = uuid.uuid4()
    first = _open(client, token, first_id)
    assert first.status_code == 200, first.text
    assert first.json()["requires_acknowledgement"] is True
    # Simulate a response that was received but never acknowledged.

    db = TestSessionLocal()
    try:
        db.add(CareEvent(
            person_id=person_id,
            event_type="daily_care_update",
            status="recorded",
            title="Update after an unconfirmed visit",
            description="Synthetic test data only.",
            created_by_caregiver_id=caregiver_id,
            recorded_at=db.execute(text("SELECT clock_timestamp()")).scalar_one(),
        ))
        db.commit()
    finally:
        db.close()

    second_id = uuid.uuid4()
    second = _open(client, token, second_id)
    assert second.status_code == 200, second.text
    assert second.json()["first_visit"] is True
    assert [item["title"] for item in second.json()["activity"]] == [
        "Update after an unconfirmed visit"
    ]
    assert _acknowledge(client, token, second_id).status_code == 200

    third = _open(client, token, uuid.uuid4())
    assert third.status_code == 200, third.text
    assert third.json()["activity"] == []

def test_only_follow_ups_changed_since_the_last_visit_are_summarized():
    import hashlib
    from app.models.open_loop import OpenLoopRecord

    client = TestClient(app)
    created = _create_session(client)
    token = created["access_token"]
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]

    db = TestSessionLocal()
    try:
        old_time = db.execute(text("SELECT clock_timestamp() - interval '10 minutes'")).scalar_one()
        db.add(OpenLoopRecord(
            person_id=person_id,
            caregiver_id=caregiver_id,
            loop_type="follow_up",
            title="Older unresolved follow-up",
            description="Synthetic test data only.",
            status="open",
            source_fingerprint=hashlib.sha256(b"old-loop").hexdigest(),
            created_at=old_time,
            updated_at=old_time,
        ))
        db.commit()
    finally:
        db.close()

    first_id = uuid.uuid4()
    first = _open(client, token, first_id)
    assert first.status_code == 200, first.text
    assert first.json()["follow_ups"] == []
    assert _acknowledge(client, token, first_id).status_code == 200

    db = TestSessionLocal()
    try:
        changed_at = db.execute(text("SELECT clock_timestamp()")).scalar_one()
        db.add(OpenLoopRecord(
            person_id=person_id,
            caregiver_id=caregiver_id,
            assigned_caregiver_id=caregiver_id,
            loop_type="follow_up",
            title="Call the clinic",
            description="Synthetic test data only.",
            status="waiting",
            source_fingerprint=hashlib.sha256(b"new-loop").hexdigest(),
            created_at=changed_at,
            updated_at=changed_at,
        ))
        db.add(OpenLoopRecord(
            person_id=person_id,
            caregiver_id=caregiver_id,
            loop_type="follow_up",
            title="Already closed follow-up",
            description="Synthetic test data only.",
            status="closed",
            source_fingerprint=hashlib.sha256(b"closed-loop").hexdigest(),
            created_at=changed_at,
            updated_at=changed_at,
        ))
        db.commit()
    finally:
        db.close()

    second = _open(client, token, uuid.uuid4())
    assert second.status_code == 200, second.text
    assert [item["title"] for item in second.json()["follow_ups"]] == ["Call the clinic"]
