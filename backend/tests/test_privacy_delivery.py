import hashlib
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.core.database import Base, get_db, SessionLocal as DefaultSessionLocal
from app.main import app
from app.models.notifications import CareNotification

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


def create_session(client, name):
    response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": name, "caregiver_name": f"{name} caregiver"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def add_caregiver_session(person_id, relationship="family caregiver"):
    from app.models.anonymous_session import AnonymousSession
    from app.models.care import Caregiver
    from app.models.caregiver_access import CaregiverAccessGrant

    caregiver_id = str(uuid.uuid4())
    token = "test-token-" + str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    db = TestSessionLocal()
    try:
        db.add(Caregiver(
            id=caregiver_id,
            name="Second caregiver",
            relationship=relationship,
            person_id=person_id,
            timezone="UTC",
        ))
        db.flush()
        db.add(AnonymousSession(
            id=str(uuid.uuid4()),
            person_id=person_id,
            caregiver_id=caregiver_id,
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
            expires_at=now + timedelta(hours=1),
            created_at=now,
        ))
        db.add(CaregiverAccessGrant(
            person_id=person_id,
            caregiver_id=caregiver_id,
            role="family",
            access_scope="full_record",
            status="active",
            can_manage_members=False,
        ))
        db.commit()
    finally:
        db.close()
    return caregiver_id, token


def accept_required_consent(person_id, caregiver_id):
    from app.models.collaboration import ConsentRecord

    db = TestSessionLocal()
    try:
        consent = db.query(ConsentRecord).filter_by(
            person_id=person_id, caregiver_id=caregiver_id
        ).first()
        if consent is None:
            consent = ConsentRecord(person_id=person_id, caregiver_id=caregiver_id)
            db.add(consent)
        consent.medical_disclaimer_acknowledged = True
        consent.privacy_model_acknowledged = True
        consent.multi_caregiver_acknowledged = True
        consent.no_advertising_acknowledged = True
        consent.accepted_terms_version = "2026-10"
        consent.accepted_at = datetime.now(timezone.utc)
        consent.revoked_at = None
        db.commit()
    finally:
        db.close()


def revoke_required_consent(person_id, caregiver_id):
    from app.models.collaboration import ConsentRecord

    db = TestSessionLocal()
    try:
        consent = db.query(ConsentRecord).filter_by(
            person_id=person_id, caregiver_id=caregiver_id
        ).one()
        consent.revoked_at = datetime.now(timezone.utc)
        db.commit()
    finally:
        db.close()


def test_handoff_create_accept_acknowledge_revoke_persists_and_audits():
    from app.models.privacy_delivery import AuditLogEvent, HandoffAcknowledgement, HandoffAccessLog

    client = TestClient(app)
    owner = create_session(client, "Recipient")
    recipient_id, recipient_token = add_caregiver_session(owner["person"]["id"])
    accept_required_consent(owner["person"]["id"], owner["caregiver"]["id"])
    accept_required_consent(owner["person"]["id"], recipient_id)
    owner_headers = {"Authorization": f"Bearer {owner['access_token']}"}
    recipient_headers = {"Authorization": f"Bearer {recipient_token}"}
    create_headers = {**owner_headers, "X-Request-ID": "ci-handoff-create-idempotency-0001"}
    create_payload = {
        "person_id": owner["person"]["id"],
        "recipient_caregiver_ids": [recipient_id],
        "scope": ["lcr_summary", "open_loops"],
    }

    created = client.post("/api/v1/handoffs", headers=create_headers, json=create_payload)
    assert created.status_code == 201, created.text
    handoff = created.json()
    assert handoff["status"] == "pending"
    assert handoff["delivery_status"] == "in_app_notification_enqueued"
    assert handoff["notification_enqueued_at"]
    assert handoff["scope"] == ["lcr_summary", "open_loops"]
    assert handoff["recipients"][0]["status"] == "pending"

    # Simulate retry after the original create committed but its HTTP response
    # was lost. The same request ID must return the original handoff.
    replayed = client.post("/api/v1/handoffs", headers=create_headers, json=create_payload)
    assert replayed.status_code == 201, replayed.text
    assert replayed.json()["id"] == handoff["id"]

    # A request ID cannot be repurposed for a different handoff payload.
    conflicting_replay = client.post(
        "/api/v1/handoffs",
        headers=create_headers,
        json={**create_payload, "scope": ["appointments"]},
    )
    assert conflicting_replay.status_code == 409, conflicting_replay.text

    # Summary references must resolve to real records belonging to this person.
    from app.models.care import CareEvent, Evidence
    other_owner = create_session(client, "Separate care record")
    db = TestSessionLocal()
    try:
        db.add(Evidence(
            id="handoff-summary-evidence-owned",
            person_id=owner["person"]["id"],
            type="document",
            source_text="Caregiver-reported changes in the original note.",
            uploaded_by_caregiver_id=owner["caregiver"]["id"],
        ))
        db.add(CareEvent(
            id="handoff-summary-event-owned",
            person_id=owner["person"]["id"],
            event_type="observation",
            status="recorded",
            occurred_at=datetime.now(timezone.utc),
            title="Caregiver-reported observation",
            description="A source-linked observation for handoff validation.",
            created_by_caregiver_id=owner["caregiver"]["id"],
        ))
        db.add(Evidence(
            id="handoff-summary-evidence-other-person",
            person_id=other_owner["person"]["id"],
            type="document",
            source_text="Private evidence from a different care record.",
            uploaded_by_caregiver_id=other_owner["caregiver"]["id"],
        ))
        # Cross-table ID collisions must not silently choose a source type.
        db.add(Evidence(
            id="handoff-summary-ambiguous",
            person_id=owner["person"]["id"],
            type="document",
            source_text="One record with an ambiguous identifier.",
            uploaded_by_caregiver_id=owner["caregiver"]["id"],
        ))
        db.add(CareEvent(
            id="handoff-summary-ambiguous",
            person_id=owner["person"]["id"],
            event_type="observation",
            status="recorded",
            occurred_at=datetime.now(timezone.utc),
            title="Second record sharing the identifier",
            description="Must be rejected as an ambiguous source reference.",
            created_by_caregiver_id=owner["caregiver"]["id"],
        ))
        db.commit()
    finally:
        db.close()

    # The recipient gets a durable in-app notification without care details.
    from app.models.notifications import CareNotification
    db = TestSessionLocal()
    try:
        notification = db.query(CareNotification).filter_by(
            person_id=owner["person"]["id"],
            caregiver_id=recipient_id,
            source_event_id=handoff["id"],
            category="handoff",
        ).one()
        assert notification.title == "New care handoff"
        assert "summary" in notification.body.lower()
        assert owner["caregiver"]["id"] != notification.caregiver_id
    finally:
        db.close()

    out_of_scope = client.put(
        f"/api/v1/handoffs/{handoff['id']}/summary",
        headers=owner_headers,
        json={
            "sections": {"appointments": "This section was not approved for sharing."},
            "source_record_ids": ["record-1"],
            "caregiver_reviewed": True,
        },
    )
    assert out_of_scope.status_code == 403

    unreviewed = client.put(
        f"/api/v1/handoffs/{handoff['id']}/summary",
        headers=owner_headers,
        json={
            "sections": {"lcr_summary": "Draft not reviewed."},
            "source_record_ids": ["record-1"],
            "caregiver_reviewed": False,
        },
    )
    assert unreviewed.status_code == 422

    unknown_source = client.put(
        f"/api/v1/handoffs/{handoff['id']}/summary",
        headers=owner_headers,
        json={
            "sections": {"lcr_summary": "This text has no resolvable source."},
            "source_record_ids": ["made-up-record-id"],
            "caregiver_reviewed": True,
        },
    )
    assert unknown_source.status_code == 422

    cross_person_source = client.put(
        f"/api/v1/handoffs/{handoff['id']}/summary",
        headers=owner_headers,
        json={
            "sections": {"lcr_summary": "This source belongs to another care record."},
            "source_record_ids": ["handoff-summary-evidence-other-person"],
            "caregiver_reviewed": True,
        },
    )
    assert cross_person_source.status_code == 422

    ambiguous_source = client.put(
        f"/api/v1/handoffs/{handoff['id']}/summary",
        headers=owner_headers,
        json={
            "sections": {"lcr_summary": "This ID matches more than one record type."},
            "source_record_ids": ["handoff-summary-ambiguous"],
            "caregiver_reviewed": True,
        },
    )
    assert ambiguous_source.status_code == 422

    attached = client.put(
        f"/api/v1/handoffs/{handoff['id']}/summary",
        headers=owner_headers,
        json={
            "sections": {
                "lcr_summary": "Caregiver-reported changes.",
                "open_loops": "Question to confirm at the next visit.",
            },
            "source_record_ids": ["handoff-summary-evidence-owned", "handoff-summary-event-owned"],
            "caregiver_reviewed": True,
        },
    )
    assert attached.status_code == 200, attached.text
    assert len(attached.json()["content_sha256"]) == 64

    duplicate_attach = client.put(
        f"/api/v1/handoffs/{handoff['id']}/summary",
        headers=owner_headers,
        json={
            "sections": {"lcr_summary": "A later replacement."},
            "source_record_ids": ["handoff-summary-evidence-owned"],
            "caregiver_reviewed": True,
        },
    )
    assert duplicate_attach.status_code == 409

    before_accept = client.get(
        f"/api/v1/handoffs/{handoff['id']}",
        headers=recipient_headers,
    )
    assert before_accept.status_code == 404
    pending_summary = client.get(
        f"/api/v1/handoffs/{handoff['id']}/summary",
        headers=recipient_headers,
    )
    assert pending_summary.status_code == 200, pending_summary.text
    assert pending_summary.json()["summary"]["sections"]["lcr_summary"] == "Caregiver-reported changes."

    accepted = client.post(
        f"/api/v1/handoffs/{handoff['id']}/accept",
        headers=recipient_headers,
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["recipients"][0]["status"] == "accepted"

    recipient_summary = client.get(
        f"/api/v1/handoffs/{handoff['id']}/summary",
        headers=recipient_headers,
    )
    assert recipient_summary.status_code == 200, recipient_summary.text
    assert recipient_summary.json()["summary"]["person_name"] == owner["person"]["name"]
    assert recipient_summary.json()["summary"]["sections"]["lcr_summary"] == "Caregiver-reported changes."
    assert recipient_summary.json()["summary"]["review_attestation"] == "client_declared_not_server_verified"
    assert recipient_summary.json()["summary"]["source_id_validation"] == "server_verified_person_scope_and_record_existence"
    assert recipient_summary.json()["summary"]["source_record_tables"]["handoff-summary-evidence-owned"] == ["evidence"]
    assert recipient_summary.json()["summary"]["source_record_tables"]["handoff-summary-event-owned"] == ["care_events"]
    assert recipient_summary.json()["summary"]["semantic_grounding_status"] == "not_automatically_verified"

    from app.models.privacy_delivery import HandoffRecord
    db = TestSessionLocal()
    try:
        stored_handoff = db.query(HandoffRecord).filter_by(id=handoff["id"]).one()
        tampered_snapshot = dict(stored_handoff.summary_snapshot)
        tampered_sections = dict(tampered_snapshot["sections"])
        tampered_sections["lcr_summary"] = "Changed without a new caregiver review."
        tampered_snapshot["sections"] = tampered_sections
        stored_handoff.summary_snapshot = tampered_snapshot
        db.commit()
    finally:
        db.close()
    tampered_read = client.get(
        f"/api/v1/handoffs/{handoff['id']}/summary",
        headers=recipient_headers,
    )
    assert tampered_read.status_code == 409

    acknowledged = client.post(
        f"/api/v1/handoffs/{handoff['id']}/acknowledge",
        headers=recipient_headers,
        json={"acknowledgement": "I have received this care handoff.", "note": "Follow up tomorrow."},
    )
    assert acknowledged.status_code == 200, acknowledged.text
    assert acknowledged.json()["acknowledged"] is True

    revoked = client.post(
        f"/api/v1/handoffs/{handoff['id']}/revoke",
        headers=owner_headers,
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["status"] == "revoked"

    blocked = client.get(
        f"/api/v1/handoffs/{handoff['id']}",
        headers=recipient_headers,
    )
    assert blocked.status_code == 404
    blocked_summary = client.get(
        f"/api/v1/handoffs/{handoff['id']}/summary",
        headers=recipient_headers,
    )
    assert blocked_summary.status_code == 404

    db = TestSessionLocal()
    try:
        assert db.query(HandoffAcknowledgement).filter_by(handoff_id=handoff["id"]).count() == 1
        assert db.query(HandoffAccessLog).filter_by(handoff_id=handoff["id"]).count() >= 5
        assert db.query(AuditLogEvent).filter_by(target_id=handoff["id"]).count() >= 5
    finally:
        db.close()


def test_handoff_requires_current_consent_for_creator_and_recipient():
    from app.models.privacy_delivery import AuditLogEvent

    client = TestClient(app)
    owner = create_session(client, "Consent owner")
    recipient_id, recipient_token = add_caregiver_session(owner["person"]["id"])
    owner_headers = {"Authorization": f"Bearer {owner['access_token']}"}
    recipient_headers = {"Authorization": f"Bearer {recipient_token}"}
    payload = {
        "person_id": owner["person"]["id"],
        "recipient_caregiver_ids": [recipient_id],
        "scope": ["lcr_summary"],
    }

    denied_create = client.post("/api/v1/handoffs", headers=owner_headers, json=payload)
    assert denied_create.status_code == 403
    db = TestSessionLocal()
    try:
        denied_event = db.query(AuditLogEvent).filter_by(
            person_id=owner["person"]["id"], action="handoff.create", outcome="denied"
        ).one()
        assert denied_event.record_metadata["reason_code"] == "required_consent_missing"
    finally:
        db.close()

    accept_required_consent(owner["person"]["id"], owner["caregiver"]["id"])
    still_denied = client.post("/api/v1/handoffs", headers=owner_headers, json=payload)
    assert still_denied.status_code == 403, still_denied.text
    accept_required_consent(owner["person"]["id"], recipient_id)
    created = client.post("/api/v1/handoffs", headers=owner_headers, json=payload)
    assert created.status_code == 201, created.text
    handoff_id = created.json()["id"]

    revoke_required_consent(owner["person"]["id"], recipient_id)
    from app.models.collaboration import ConsentRecord
    db = TestSessionLocal()
    try:
        revoked_consent = db.query(ConsentRecord).filter_by(
            person_id=owner["person"]["id"], caregiver_id=recipient_id
        ).one()
        assert revoked_consent.revoked_at is not None, "consent revocation must persist before handoff acceptance is attempted"
    finally:
        db.close()
    denied_accept = client.post(f"/api/v1/handoffs/{handoff_id}/accept", headers=recipient_headers)
    assert denied_accept.status_code == 404, denied_accept.text

    accept_required_consent(owner["person"]["id"], recipient_id)
    missing_summary_accept = client.post(f"/api/v1/handoffs/{handoff_id}/accept", headers=recipient_headers)
    assert missing_summary_accept.status_code == 409

    attached = client.put(
        f"/api/v1/handoffs/{handoff_id}/summary",
        headers=owner_headers,
        json={
            "sections": {"lcr_summary": "Reviewed handoff summary."},
            "source_record_ids": [],
            "caregiver_reviewed": True,
        },
    )
    assert attached.status_code == 200, attached.text
    accepted = client.post(f"/api/v1/handoffs/{handoff_id}/accept", headers=recipient_headers)
    assert accepted.status_code == 200, accepted.text

    revoke_required_consent(owner["person"]["id"], recipient_id)
    denied_read = client.get(f"/api/v1/handoffs/{handoff_id}", headers=recipient_headers)
    assert denied_read.status_code == 404

    second_recipient_id, second_recipient_token = add_caregiver_session(owner["person"]["id"])
    accept_required_consent(owner["person"]["id"], second_recipient_id)
    second_handoff = client.post(
        "/api/v1/handoffs",
        headers=owner_headers,
        json={
            "person_id": owner["person"]["id"],
            "recipient_caregiver_ids": [second_recipient_id],
            "scope": ["lcr_summary"],
        },
    )
    assert second_handoff.status_code == 201, second_handoff.text
    revoke_required_consent(owner["person"]["id"], owner["caregiver"]["id"])
    creator_revoked_accept = client.post(
        f"/api/v1/handoffs/{second_handoff.json()['id']}/accept",
        headers={"Authorization": f"Bearer {second_recipient_token}"},
    )
    assert creator_revoked_accept.status_code == 404


def test_handoff_recipient_directory_is_scoped_and_consent_aware():
    from app.models.privacy_delivery import AuditLogEvent

    client = TestClient(app)
    owner = create_session(client, "Directory owner")
    recipient_id, _ = add_caregiver_session(owner["person"]["id"])
    unrelated = create_session(client, "Unrelated person")
    headers = {"Authorization": f"Bearer {owner['access_token']}"}

    denied = client.get("/api/v1/handoffs/directory/recipients", headers=headers)
    assert denied.status_code == 403

    accept_required_consent(owner["person"]["id"], owner["caregiver"]["id"])
    listed = client.get("/api/v1/handoffs/directory/recipients", headers=headers)
    assert listed.status_code == 200, listed.text
    assert listed.json()["count"] == 1
    assert listed.json()["items"][0]["caregiver_id"] == recipient_id
    assert listed.json()["items"][0]["can_receive_handoff"] is False
    assert all(item["caregiver_id"] != unrelated["caregiver"]["id"] for item in listed.json()["items"])

    accept_required_consent(owner["person"]["id"], recipient_id)
    listed_after_consent = client.get("/api/v1/handoffs/directory/recipients", headers=headers)
    assert listed_after_consent.status_code == 200
    assert listed_after_consent.json()["items"][0]["can_receive_handoff"] is True

    db = TestSessionLocal()
    try:
        assert db.query(AuditLogEvent).filter_by(
            person_id=owner["person"]["id"], action="handoff.recipients.list"
        ).count() == 3
    finally:
        db.close()


def test_handoff_inbox_is_scoped_and_requires_summary_before_acceptance():
    client = TestClient(app)
    owner = create_session(client, "Inbox owner")
    recipient_id, recipient_token = add_caregiver_session(owner["person"]["id"])
    unrelated = create_session(client, "Unrelated inbox")
    owner_headers = {"Authorization": f"Bearer {owner['access_token']}"}
    recipient_headers = {"Authorization": f"Bearer {recipient_token}"}
    unrelated_headers = {"Authorization": f"Bearer {unrelated['access_token']}"}
    accept_required_consent(owner["person"]["id"], owner["caregiver"]["id"])
    accept_required_consent(owner["person"]["id"], recipient_id)
    accept_required_consent(unrelated["person"]["id"], unrelated["caregiver"]["id"])

    created = client.post(
        "/api/v1/handoffs",
        headers=owner_headers,
        json={
            "person_id": owner["person"]["id"],
            "recipient_caregiver_ids": [recipient_id],
            "scope": ["lcr_summary"],
        },
    )
    assert created.status_code == 201, created.text
    handoff_id = created.json()["id"]
    attached = client.put(
        f"/api/v1/handoffs/{handoff_id}/summary",
        headers=owner_headers,
        json={
            "sections": {"lcr_summary": "Summary for the next caregiver."},
            "source_record_ids": [],
            "caregiver_reviewed": True,
        },
    )
    assert attached.status_code == 200, attached.text

    inbox = client.get("/api/v1/handoffs/inbox", headers=recipient_headers)
    assert inbox.status_code == 200, inbox.text
    assert inbox.json()["count"] == 1
    assert inbox.json()["items"][0]["id"] == handoff_id
    assert inbox.json()["items"][0]["has_summary"] is True
    assert inbox.json()["items"][0]["status"] == "pending"

    unrelated_inbox = client.get("/api/v1/handoffs/inbox", headers=unrelated_headers)
    assert unrelated_inbox.status_code == 200
    assert unrelated_inbox.json()["items"] == []

    accepted = client.post(f"/api/v1/handoffs/{handoff_id}/accept", headers=recipient_headers)
    assert accepted.status_code == 200, accepted.text
    accepted_inbox = client.get("/api/v1/handoffs/inbox", headers=recipient_headers)
    assert accepted_inbox.json()["items"][0]["status"] == "accepted"
    assert accepted_inbox.json()["items"][0]["acknowledged"] is False

    first_ack = client.post(
        f"/api/v1/handoffs/{handoff_id}/acknowledge",
        headers=recipient_headers,
        json={"acknowledgement": "I reviewed and received this handoff."},
    )
    assert first_ack.status_code == 200, first_ack.text
    assert first_ack.json()["already_acknowledged"] is False
    second_ack = client.post(
        f"/api/v1/handoffs/{handoff_id}/acknowledge",
        headers=recipient_headers,
        json={"acknowledgement": "Repeated request."},
    )
    assert second_ack.status_code == 200, second_ack.text
    assert second_ack.json()["already_acknowledged"] is True
    acknowledged_inbox = client.get("/api/v1/handoffs/inbox", headers=recipient_headers)
    assert acknowledged_inbox.json()["items"][0]["acknowledged"] is True

    from app.models.privacy_delivery import HandoffAcknowledgement
    db = TestSessionLocal()
    try:
        assert db.query(HandoffAcknowledgement).filter_by(
            handoff_id=handoff_id, recipient_id=recipient_id
        ).count() == 1
    finally:
        db.close()

    revoked = client.post(f"/api/v1/handoffs/{handoff_id}/revoke", headers=owner_headers)
    assert revoked.status_code == 200, revoked.text
    empty_inbox = client.get("/api/v1/handoffs/inbox", headers=recipient_headers)
    assert empty_inbox.status_code == 200
    assert empty_inbox.json()["items"] == []


def test_handoff_rejects_recipient_from_another_person():
    client = TestClient(app)
    owner = create_session(client, "First person")
    accept_required_consent(owner["person"]["id"], owner["caregiver"]["id"])
    unrelated = create_session(client, "Second person")
    response = client.post(
        "/api/v1/handoffs",
        headers={"Authorization": f"Bearer {owner['access_token']}"},
        json={
            "person_id": owner["person"]["id"],
            "recipient_caregiver_ids": [unrelated["caregiver"]["id"]],
            "scope": ["lcr_summary"],
        },
    )
    assert response.status_code == 404


def test_handoff_rejects_spoofed_person_scope_and_invalid_expiry():
    client = TestClient(app)
    owner = create_session(client, "First person")
    other = create_session(client, "Second person")
    headers = {"Authorization": f"Bearer {owner['access_token']}"}
    wrong_person = client.post(
        "/api/v1/handoffs",
        headers=headers,
        json={
            "person_id": other["person"]["id"],
            "recipient_caregiver_ids": [other["caregiver"]["id"]],
            "scope": ["lcr_summary"],
        },
    )
    assert wrong_person.status_code == 403
    accept_required_consent(owner["person"]["id"], owner["caregiver"]["id"])
    recipient_id, _ = add_caregiver_session(owner["person"]["id"])
    accept_required_consent(owner["person"]["id"], recipient_id)
    expired = client.post(
        "/api/v1/handoffs",
        headers=headers,
        json={
            "person_id": owner["person"]["id"],
            "recipient_caregiver_ids": [recipient_id],
            "scope": ["lcr_summary"],
            "expires_at": "2020-01-01T00:00:00Z",
        },
    )
    assert expired.status_code == 422



def test_required_consent_acceptance_and_revocation_are_audited():
    from app.models.privacy_delivery import AuditLogEvent

    client = TestClient(app)
    owner = create_session(client, "Consent audit recipient")
    person_id = owner["person"]["id"]
    caregiver_id = owner["caregiver"]["id"]
    headers = {"Authorization": f"Bearer {owner['access_token']}"}

    accepted = client.post(
        "/api/v1/consent",
        headers=headers,
        json={
            "person_id": person_id,
            "caregiver_id": caregiver_id,
            "medical_disclaimer_acknowledged": True,
            "privacy_model_acknowledged": True,
            "multi_caregiver_acknowledged": True,
            "no_advertising_acknowledged": True,
            "data_improvement_consent": False,
            "accepted_terms_version": "2026-10",
        },
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["verified"] is True

    revoked = client.post(
        "/api/v1/consent",
        headers=headers,
        json={"person_id": person_id, "caregiver_id": caregiver_id, "action": "revoke"},
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["verified"] is False

    db = TestSessionLocal()
    try:
        assert db.query(AuditLogEvent).filter_by(
            person_id=person_id, action="consent.accepted"
        ).count() == 1
        assert db.query(AuditLogEvent).filter_by(
            person_id=person_id, action="consent.revoked"
        ).count() == 1
        accepted_event = db.query(AuditLogEvent).filter_by(
            person_id=person_id, action="consent.accepted"
        ).one()
        assert accepted_event.target_id is not None
    finally:
        db.close()


def test_notification_read_receipt_and_preferences_are_persisted_and_scoped():
    from app.models.notifications import CareNotification, CareNotificationPreference
    from app.models.privacy_delivery import AuditLogEvent, NotificationReadReceipt

    client = TestClient(app)
    owner = create_session(client, "Notification recipient")
    person_id = owner["person"]["id"]
    caregiver_id = owner["caregiver"]["id"]
    headers = {"Authorization": f"Bearer {owner['access_token']}"}
    db = TestSessionLocal()
    try:
        notification = CareNotification(
            id=str(uuid.uuid4()), person_id=person_id, caregiver_id=caregiver_id,
            title="Care update", body="A caregiver recorded a new care event.",
            category="care_update", priority="normal",
        )
        db.add(notification)
        db.commit()
        notification_id = notification.id
    finally:
        db.close()

    listed = client.get("/api/v1/notifications?unread_only=true", headers=headers)
    assert listed.status_code == 200, listed.text
    listed_payload = listed.json()
    assert set(listed_payload) == {"items", "total", "limit", "offset", "unread_only"}
    assert listed_payload["total"] == len(listed_payload["items"])
    assert listed_payload["limit"] == 50
    assert listed_payload["offset"] == 0
    assert listed_payload["unread_only"] is True
    assert any(item["id"] == notification_id and item["is_read"] is False for item in listed_payload["items"])

    marked = client.patch(f"/api/v1/notifications/{notification_id}/read", headers=headers)
    assert marked.status_code == 200, marked.text
    assert marked.json()["is_read"] is True

    # Marking the same notification read again must be idempotent.
    marked_again = client.patch(f"/api/v1/notifications/{notification_id}/read", headers=headers)
    assert marked_again.status_code == 200, marked_again.text
    unread_after_read = client.get("/api/v1/notifications?unread_only=true", headers=headers)
    assert unread_after_read.status_code == 200, unread_after_read.text
    assert unread_after_read.json()["items"] == []
    assert unread_after_read.json()["total"] == 0

    preferences_before = client.get("/api/v1/notifications/preferences", headers=headers)
    assert preferences_before.status_code == 200
    assert preferences_before.json()["configured"] is False
    preferences_saved = client.put(
        "/api/v1/notifications/preferences",
        headers=headers,
        json={"quiet_hours_enabled": True, "reminders_enabled": False},
    )
    assert preferences_saved.status_code == 200, preferences_saved.text
    assert preferences_saved.json()["quiet_hours_enabled"] is True
    assert preferences_saved.json()["reminders_enabled"] is False

    db = TestSessionLocal()
    try:
        assert db.query(NotificationReadReceipt).filter_by(notification_id=notification_id, reader_id=caregiver_id).count() == 1
        assert db.query(CareNotificationPreference).filter_by(person_id=person_id, caregiver_id=caregiver_id).one().reminders_enabled is False
        assert db.query(AuditLogEvent).filter_by(target_id=notification_id, action="notification.read").count() == 1
        assert db.query(AuditLogEvent).filter_by(action="notification.list", person_id=person_id).count() >= 2
        assert db.query(AuditLogEvent).filter_by(action="notification.preferences.update", person_id=person_id).count() == 1
        audit_events = db.query(AuditLogEvent).filter_by(person_id=person_id).all()
        assert all("A caregiver recorded a new care event." not in str(event.record_metadata) for event in audit_events)
    finally:
        db.close()


def test_notification_read_isolated_between_caregiver_sessions():
    from app.models.notifications import CareNotification

    client = TestClient(app)
    first = create_session(client, "First recipient")
    second = create_session(client, "Second recipient")
    db = TestSessionLocal()
    try:
        notification = CareNotification(
            id=str(uuid.uuid4()), person_id=first["person"]["id"],
            caregiver_id=first["caregiver"]["id"], title="Private update",
            body="Scoped notification.", category="care_update", priority="normal",
        )
        db.add(notification)
        db.commit()
        notification_id = notification.id
    finally:
        db.close()
    response = client.patch(
        f"/api/v1/notifications/{notification_id}/read",
        headers={"Authorization": f"Bearer {second['access_token']}"},
    )
    assert response.status_code == 404



def test_handoff_outbox_is_owner_scoped_and_tracks_revocation():
    client = TestClient(app)
    owner = create_session(client, "Outbox recipient")
    recipient_id, recipient_token = add_caregiver_session(owner["person"]["id"])
    accept_required_consent(owner["person"]["id"], owner["caregiver"]["id"])
    accept_required_consent(owner["person"]["id"], recipient_id)
    owner_headers = {"Authorization": f"Bearer {owner['access_token']}"}
    recipient_headers = {"Authorization": f"Bearer {recipient_token}"}

    created = client.post(
        "/api/v1/handoffs",
        headers=owner_headers,
        json={
            "person_id": owner["person"]["id"],
            "recipient_caregiver_ids": [recipient_id],
            "scope": ["lcr_summary"],
        },
    )
    assert created.status_code == 201, created.text
    handoff_id = created.json()["id"]

    owner_outbox = client.get("/api/v1/handoffs/outbox", headers=owner_headers)
    assert owner_outbox.status_code == 200, owner_outbox.text
    assert owner_outbox.json()["count"] == 1
    item = owner_outbox.json()["items"][0]
    assert item["id"] == handoff_id
    assert item["has_summary"] is False
    assert item["status"] == "pending"
    assert item["recipients"][0]["caregiver_id"] == recipient_id
    assert item["recipients"][0]["name"] == "Second caregiver"

    recipient_outbox = client.get("/api/v1/handoffs/outbox", headers=recipient_headers)
    assert recipient_outbox.status_code == 200, recipient_outbox.text
    assert recipient_outbox.json()["count"] == 0

    # Consent withdrawal must stop recipient access, but not trap the owner
    # without a way to locate and revoke an already-created share.
    revoke_required_consent(owner["person"]["id"], owner["caregiver"]["id"])
    after_consent_revoke = client.get("/api/v1/handoffs/outbox", headers=owner_headers)
    assert after_consent_revoke.status_code == 200, after_consent_revoke.text
    assert after_consent_revoke.json()["count"] == 1

    revoked = client.post(f"/api/v1/handoffs/{handoff_id}/revoke", headers=owner_headers)
    assert revoked.status_code == 200, revoked.text
    refreshed = client.get("/api/v1/handoffs/outbox", headers=owner_headers)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["items"][0]["status"] == "revoked"

    db = TestSessionLocal()
    try:
        revoked_notice = db.query(CareNotification).filter_by(
            person_id=owner["person"]["id"],
            caregiver_id=recipient_id,
            source_event_id=handoff_id,
            title="Care handoff access revoked",
        ).one()
        assert "no longer available" in revoked_notice.body.lower()
    finally:
        db.close()


def test_approved_persisted_draft_is_attached_atomically_by_existing_handoff_create():
    from app.models.care import CareEvent
    from app.models.privacy_delivery import HandoffDraft, HandoffRecord

    client = TestClient(app)
    owner = create_session(client, "Draft sharing owner")
    recipient_id, recipient_token = add_caregiver_session(owner["person"]["id"])
    accept_required_consent(owner["person"]["id"], owner["caregiver"]["id"])
    accept_required_consent(owner["person"]["id"], recipient_id)

    source_id = "persisted-draft-share-event"
    quote = "Caregiver reported that the evening routine was completed."
    db = TestSessionLocal()
    try:
        source_event = CareEvent(
            id=source_id,
            person_id=owner["person"]["id"],
            event_type="observation",
            status="recorded",
            occurred_at=datetime.now(timezone.utc),
            title="Evening routine",
            description=quote,
            created_by_caregiver_id=owner["caregiver"]["id"],
        )
        db.add(source_event)
        db.flush()
        from app.api.handoff_drafts import SOURCES, _fingerprint, _normalize_reflected_fingerprint_row
        source_fields = list(SOURCES["care_events"]["fields"]) + ["evidence_ids", "source_evidence_id"]
        source_row = {name: getattr(source_event, name) for name in dict.fromkeys(source_fields) if hasattr(source_event, name)}
        source_fingerprint = _fingerprint(_normalize_reflected_fingerprint_row(source_row))
        content = {
            "template_sections": [],
            "sections": [],
            "generation": {
                "status": "generated",
                "provider": "ollama",
                "model": "qwen-test-fixture",
                "sections": [{
                    "section": "Recent observations",
                    "source_ref": f"care_events:{source_id}",
                    "text": quote,
                    "epistemic_status": "not_recorded",
                    "record_status": "recorded",
                }],
                "plain_language_summary": {
                    "status": "ready_for_caregiver_review",
                    "overview": "The caregiver reported that the evening routine was completed.",
                    "overview_source_refs": [f"care_events:{source_id}"],
                    "key_points": [{
                        "text": "The caregiver reported that the evening routine was completed.",
                        "source_refs": [f"care_events:{source_id}"],
                    }],
                    "review_required": True,
                },
            },
        }
        content_sha = hashlib.sha256(
            __import__("json").dumps(
                content, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
            ).encode("utf-8")
        ).hexdigest()
        snapshot_at = datetime.now(timezone.utc)
        source_snapshot = {
            "snapshot_id": "draft-share-snapshot-001",
            "snapshot_at": snapshot_at.isoformat(),
            "integrity_version": 2,
            "authority": "living_care_record",
            "person_scope": owner["person"]["id"],
            "caregiver_scope": owner["caregiver"]["id"],
            "source_statuses": {"care_events": {"status": "available", "count": 1}},
            "source_records": [{
                "source_type": "care_event",
                "source_table": "care_events",
                "source_id": source_id,
                "source_fingerprint": source_fingerprint,
                "text": quote,
                "epistemic_status": "not_recorded",
                "record_status": "recorded",
                "evidence_ids": [],
            }],
            "evidence_lineage": {},
            "limitations": [],
            "retrieval_complete": True,
            "partial_sources": [],
            "window": {
                "days": 30,
                "from": (snapshot_at - timedelta(days=30)).isoformat(),
                "to": snapshot_at.isoformat(),
            },
            "appointment_id": None,
            "selected_appointment": None,
        }
        source_snapshot["snapshot_sha256"] = _fingerprint({
            "authority": source_snapshot["authority"],
            "person_scope": source_snapshot["person_scope"],
            "source_statuses": source_snapshot["source_statuses"],
            "source_records": source_snapshot["source_records"],
            "evidence_lineage": source_snapshot["evidence_lineage"],
            "limitations": source_snapshot["limitations"],
            "retrieval_complete": source_snapshot["retrieval_complete"],
            "partial_sources": source_snapshot["partial_sources"],
            "window": source_snapshot["window"],
            "appointment_id": source_snapshot["appointment_id"],
            "selected_appointment": source_snapshot["selected_appointment"],
            "snapshot_id": source_snapshot["snapshot_id"],
            "snapshot_at": source_snapshot["snapshot_at"],
            "caregiver_scope": source_snapshot["caregiver_scope"],
        })
        draft = HandoffDraft(
            id="approved-draft-for-share",
            person_id=owner["person"]["id"],
            caregiver_id=owner["caregiver"]["id"],
            request_id="draft-share-prepare-001",
            request_fingerprint="f" * 64,
            purpose="family_transition",
            audience="family",
            window_days=30,
            structured_content=content,
            source_snapshot=source_snapshot,
            generation_metadata={"provider": "ollama", "model": "qwen-test-fixture"},
            generation_status="generated",
            validation_status="exact_quote_reference_validation_passed",
            review_status="approved_for_sharing",
            revision_number=1,
            approved_at=datetime.now(timezone.utc),
            approved_by_caregiver_id=owner["caregiver"]["id"],
            approval_revision=1,
            approval_content_sha256=content_sha,
            approval_parameters={
                "recipient_caregiver_ids": [recipient_id],
                "scope": ["lcr_summary"],
                "expires_at": None,
                "reviewed_source_refs": [f"care_events:{source_id}"],
                "semantic_review_acknowledged": True,
            },
        )
        db.add(draft)
        db.commit()
    finally:
        db.close()

    created = client.post(
        "/api/v1/handoffs",
        headers={
            "Authorization": f"Bearer {owner['access_token']}",
            "X-Request-ID": "approved-draft-share-request-001",
        },
        json={
            "person_id": owner["person"]["id"],
            "recipient_caregiver_ids": [recipient_id],
            "scope": ["lcr_summary"],
            "draft_id": "approved-draft-for-share",
        },
    )
    assert created.status_code == 201, created.text
    handoff_id = created.json()["id"]
    recipient_summary = client.get(
        f"/api/v1/handoffs/{handoff_id}/summary",
        headers={"Authorization": f"Bearer {recipient_token}"},
    )
    assert recipient_summary.status_code == 200, recipient_summary.text
    assert recipient_summary.json()["summary"]["plain_language_summary"]["overview"] == (
        "The caregiver reported that the evening routine was completed."
    )
    db = TestSessionLocal()
    try:
        handoff = db.query(HandoffRecord).filter_by(id=handoff_id).one()
        draft = db.query(HandoffDraft).filter_by(id="approved-draft-for-share").one()
        assert handoff.summary_snapshot["draft_id"] == draft.id
        assert handoff.summary_snapshot["person_name"] == owner["person"]["name"]
        assert handoff.summary_snapshot["draft_revision"] == 1
        assert handoff.summary_snapshot["review_attestation"] == "server_verified_persisted_draft_approval"
        assert handoff.summary_snapshot["incomplete_sources_acknowledged"] is False
        assert handoff.summary_snapshot["semantic_grounding_status"] == "exact_quote_and_source_reference_verified_not_semantic_entailment"
        assert handoff.summary_snapshot["sections"]["lcr_summary"].find(quote) >= 0
        assert handoff.summary_snapshot["plain_language_summary"]["overview"] == "The caregiver reported that the evening routine was completed."
        assert draft.review_status == "shared"
    finally:
        db.close()

    # Defense in depth: the share endpoint must not trust a manually inserted
    # approved draft when its source snapshot is incomplete and the required
    # caregiver acknowledgement is absent.
    incomplete_snapshot = {**source_snapshot, "retrieval_complete": False}
    incomplete_snapshot["snapshot_sha256"] = _fingerprint({
        "authority": incomplete_snapshot["authority"],
        "person_scope": incomplete_snapshot["person_scope"],
        "source_statuses": incomplete_snapshot["source_statuses"],
        "source_records": incomplete_snapshot["source_records"],
        "evidence_lineage": incomplete_snapshot["evidence_lineage"],
        "limitations": incomplete_snapshot["limitations"],
        "retrieval_complete": incomplete_snapshot["retrieval_complete"],
        "partial_sources": incomplete_snapshot["partial_sources"],
        "window": incomplete_snapshot["window"],
        "appointment_id": incomplete_snapshot["appointment_id"],
        "selected_appointment": incomplete_snapshot["selected_appointment"],
        "snapshot_id": incomplete_snapshot["snapshot_id"],
        "snapshot_at": incomplete_snapshot["snapshot_at"],
        "caregiver_scope": incomplete_snapshot["caregiver_scope"],
    })
    db = TestSessionLocal()
    try:
        db.add(HandoffDraft(
            id="approved-incomplete-draft-without-ack",
            person_id=owner["person"]["id"],
            caregiver_id=owner["caregiver"]["id"],
            request_id="draft-share-prepare-incomplete-001",
            request_fingerprint="e" * 64,
            purpose="family_transition",
            audience="family",
            window_days=30,
            structured_content=content,
            source_snapshot=incomplete_snapshot,
            generation_metadata={"provider": "ollama", "model": "qwen-test-fixture"},
            generation_status="generated",
            validation_status="exact_quote_reference_validation_passed",
            review_status="approved_for_sharing",
            revision_number=1,
            approved_at=datetime.now(timezone.utc),
            approved_by_caregiver_id=owner["caregiver"]["id"],
            approval_revision=1,
            approval_content_sha256=content_sha,
            approval_parameters={
                "recipient_caregiver_ids": [recipient_id],
                "scope": ["lcr_summary"],
                "expires_at": None,
                "reviewed_source_refs": [f"care_events:{source_id}"],
                "semantic_review_acknowledged": True,
            },
        ))
        db.commit()
    finally:
        db.close()
    refused_incomplete_share = client.post(
        "/api/v1/handoffs",
        headers=owner_headers,
        json={
            "person_id": owner["person"]["id"],
            "recipient_caregiver_ids": [recipient_id],
            "scope": ["lcr_summary"],
            "draft_id": "approved-incomplete-draft-without-ack",
        },
    )
    assert refused_incomplete_share.status_code == 409, refused_incomplete_share.text

    # A new request with recipient or scope changes cannot reuse the approval.
    other_recipient_id, _ = add_caregiver_session(owner["person"]["id"])
    accept_required_consent(owner["person"]["id"], other_recipient_id)
    changed = client.post(
        "/api/v1/handoffs",
        headers={"Authorization": f"Bearer {owner['access_token']}"},
        json={
            "person_id": owner["person"]["id"],
            "recipient_caregiver_ids": [other_recipient_id],
            "scope": ["lcr_summary"],
            "draft_id": "approved-draft-for-share",
        },
    )
    assert changed.status_code == 409, changed.text
