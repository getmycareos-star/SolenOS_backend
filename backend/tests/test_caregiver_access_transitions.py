import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
import app.api.caregiver_access as caregiver_access_api
from app.core.database import Base, get_db, SessionLocal as DefaultSessionLocal
from app.main import app
from app.models.caregiver_access import CaregiverAccessGrant, CaregiverInvitation, CaregiverResponsibilityTransfer
from app.models.caregiver_intelligence import CaregiverResponsibility, CaregiverHandoff
from app.models.anonymous_session import AnonymousSession
from app.models.care import Correction
from app.models.open_loop import OpenLoopRecord
from app.models.caregiver_account import CaregiverAccount
from app.services.caregiver_permissions import caregiver_has_permission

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


def create_primary(client):
    response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Margaret", "caregiver_name": "Sarah"},
    )
    assert response.status_code == 201, response.text
    return response.json()


@pytest.mark.parametrize(
    ("snapshot", "current_version", "expected"),
    [
        ({"related_record_version": 1}, 1, False),
        ({"related_record_version": 1}, 2, True),
        ({"related_record_version": "2"}, 2, False),
        ({"related_record_version": "malformed"}, 2, True),
        ({"related_record_version": None}, 2, False),
        ({}, 2, False),
        (None, 2, False),
    ],
)
def test_transfer_acceptance_version_guard_fails_closed(snapshot, current_version, expected):
    assert caregiver_access_api._related_record_version_is_stale(
        snapshot, current_version
    ) is expected


def test_documents_only_grant_cannot_read_lcr_or_conversations():
    from types import SimpleNamespace

    grant = SimpleNamespace(
        status="active",
        revoked_at=None,
        access_scope="documents_only",
        permissions=["view_documents"],
        can_manage_members=False,
    )
    assert caregiver_has_permission(grant, "view_documents") is True
    assert caregiver_has_permission(grant, "view_lcr") is False
    assert caregiver_has_permission(grant, "view_conversations") is False
    assert caregiver_has_permission(grant, "add_evidence") is False


def test_revoked_grant_cannot_authorize_any_operation():
    from types import SimpleNamespace

    grant = SimpleNamespace(
        status="revoked",
        revoked_at=None,
        access_scope="full_record",
        permissions=["view_lcr", "view_documents"],
        can_manage_members=True,
    )
    assert caregiver_has_permission(grant, "view_lcr") is False
    assert caregiver_has_permission(grant, "view_documents") is False


def test_new_anonymous_session_receives_explicit_primary_grant():
    client = TestClient(app)
    session = create_primary(client)
    db = TestSessionLocal()
    try:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=session["person"]["id"],
            caregiver_id=session["caregiver"]["id"],
        ).one()
        assert grant.status == "active"
        assert grant.role == "primary"
        assert grant.can_manage_members is True
    finally:
        db.close()


def test_invitation_is_recipient_bound_and_acceptance_creates_separate_identity():
    client = TestClient(app)
    primary = create_primary(client)
    owner_headers = {"Authorization": f"Bearer {primary['access_token']}"}
    primary_account = client.post(
        "/api/v1/accounts",
        headers=owner_headers,
        json={"email": "sarah@example.com", "password": "another-long-password-456"},
    )
    assert primary_account.status_code == 201, primary_account.text

    created = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=owner_headers,
        json={"email": "james@example.com", "expires_in_days": 7},
    )
    assert created.status_code == 201, created.text
    invite = created.json()
    assert invite["delivery_status"] == "not_sent"
    assert invite["status"] == "pending"

    wrong_recipient = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invite["invitation_token"],
            "email": "attacker@example.com",
            "password": "a-long-test-password-123",
            "name": "Attacker",
        },
    )
    assert wrong_recipient.status_code == 403

    accepted = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invite["invitation_token"],
            "email": "JAMES@example.com",
            "password": "a-long-test-password-123",
            "name": "James",
        },
    )
    assert accepted.status_code == 201, accepted.text
    result = accepted.json()
    assert result["accepted"] is True
    assert result["person_id"] == primary["person"]["id"]
    assert result["caregiver_id"] != primary["caregiver"]["id"]

    # The invitee can access the record only because the primary caregiver
    # explicitly authorised the invitation before acceptance.
    inherited = client.get(
        f"/api/v1/evidence/{primary['person']['id']}",
        headers={"Authorization": f"Bearer {result['access_token']}"},
    )
    assert inherited.status_code == 200, inherited.text
    inherited_projection = client.get(
        "/api/v1/care-continuity/current-care",
        headers={"Authorization": f"Bearer {result['access_token']}"},
    )
    assert inherited_projection.status_code == 200, inherited_projection.text
    assert inherited_projection.json()["person_id"] == primary["person"]["id"]

    replay = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invite["invitation_token"],
            "email": "james@example.com",
            "password": "a-long-test-password-123",
            "name": "James",
        },
    )
    assert replay.status_code == 404

    db = TestSessionLocal()
    try:
        invitation = db.query(CaregiverInvitation).filter_by(id=invite["invitation_id"]).one()
        assert invitation.status == "accepted"
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=primary["person"]["id"],
            caregiver_id=result["caregiver_id"],
        ).one()
        assert grant.status == "active"
        assert grant.can_manage_members is False
        assert db.query(CaregiverAccount).filter_by(person_id=primary["person"]["id"]).count() == 2
    finally:
        db.close()


def test_revoking_member_revokes_existing_sessions_and_blocks_future_requests():
    client = TestClient(app)
    primary = create_primary(client)
    owner_headers = {"Authorization": f"Bearer {primary['access_token']}"}
    uploaded = client.post(
        "/api/v1/upload",
        headers=owner_headers,
        data={
            "person_id": primary["person"]["id"],
            "caregiver_id": primary["caregiver"]["id"],
            "evidence_type": "document",
        },
        files={"file": ("private-care-note.txt", b"Private care document.", "text/plain")},
    )
    assert uploaded.status_code == 201, uploaded.text
    evidence_id = uploaded.json()["evidence_id"]

    invite = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=owner_headers,
        json={"email": "james@example.com"},
    ).json()
    accepted = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invite["invitation_token"],
            "email": "james@example.com",
            "password": "a-long-test-password-123",
            "name": "James",
        },
    ).json()

    revoked = client.delete(
        f"/api/v1/caregiver-access/members/{accepted['caregiver_id']}",
        headers=owner_headers,
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["sessions_revoked"] is True

    denied = client.get(
        f"/api/v1/evidence/{primary['person']['id']}",
        headers={"Authorization": f"Bearer {accepted['access_token']}"},
    )
    assert denied.status_code == 401

    # Revocation must invalidate previously usable resource URLs and Companion
    # access, not merely the generic evidence-list endpoint.
    denied_download = client.get(
        f"/api/v1/upload/{evidence_id}",
        headers={"Authorization": f"Bearer {accepted['access_token']}"},
    )
    assert denied_download.status_code == 401
    denied_companion = client.post(
        "/api/v1/conversation/message",
        headers={"Authorization": f"Bearer {accepted['access_token']}"},
        json={"person_id": primary["person"]["id"], "text": "Summarize this care record."},
    )
    assert denied_companion.status_code == 401

    db = TestSessionLocal()
    try:
        session = db.query(AnonymousSession).filter_by(id=accepted["session_id"]).one()
        assert session.revoked_at is not None
        grant = db.query(CaregiverAccessGrant).filter_by(caregiver_id=accepted["caregiver_id"]).one()
        assert grant.status == "revoked"
        assert grant.revoked_at is not None
    finally:
        db.close()


def test_non_administrator_cannot_invite_or_revoke_members():
    client = TestClient(app)
    primary = create_primary(client)
    owner_headers = {"Authorization": f"Bearer {primary['access_token']}"}
    invite = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=owner_headers,
        json={"email": "james@example.com"},
    ).json()
    accepted = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invite["invitation_token"],
            "email": "james@example.com",
            "password": "a-long-test-password-123",
            "name": "James",
        },
    ).json()
    james_headers = {"Authorization": f"Bearer {accepted['access_token']}"}

    denied_invite = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=james_headers,
        json={"email": "another@example.com"},
    )
    assert denied_invite.status_code == 403

    denied_revoke = client.delete(
        f"/api/v1/caregiver-access/members/{primary['caregiver']['id']}",
        headers=james_headers,
    )
    assert denied_revoke.status_code == 403


def test_responsibility_transfer_waits_for_recipient_acceptance_and_preserves_source():
    client = TestClient(app)
    primary = create_primary(client)
    owner_headers = {"Authorization": f"Bearer {primary['access_token']}"}

    invite = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=owner_headers,
        json={"email": "james@example.com"},
    ).json()
    accepted_invite = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invite["invitation_token"],
            "email": "james@example.com",
            "password": "a-long-test-password-123",
            "name": "James",
        },
    )
    assert accepted_invite.status_code == 201, accepted_invite.text
    james = accepted_invite.json()
    james_headers = {"Authorization": f"Bearer {james['access_token']}"}

    existing_loop = client.post(
        "/api/v1/open-loops",
        headers=owner_headers,
        json={
            "loop_type": "follow_up",
            "title": "Confirm Margaret's clinic appointment",
            "description": "Contact the clinic and obtain independent confirmation.",
        },
    )
    assert existing_loop.status_code == 201, existing_loop.text
    existing_loop_id = existing_loop.json()["id"]

    responsibility = client.post(
        "/api/v1/caregiver-responsibilities",
        headers=owner_headers,
        json={
            "person_id": primary["person"]["id"],
            "caregiver_id": primary["caregiver"]["profile_id"],
            "responsibility_type": "clinic_follow_up",
            "scope": "Confirm the clinic appointment with the practice",
            "effective_start": "2026-11-12T09:00:00+00:00",
            "status": "active",
            "acceptance_status": "explicit",
            "assignment_source": "caregiver_confirmed",
        },
    )
    assert responsibility.status_code == 200, responsibility.text
    source_id = responsibility.json()["id"]

    transfer = client.post(
        "/api/v1/caregiver-access/responsibility-transfers",
        headers=owner_headers,
        json={
            "source_responsibility_id": source_id,
            "to_caregiver_profile_id": james["caregiver_profile_id"],
            "related_record_type": "open_loop",
            "related_record_id": existing_loop_id,
            "reason": "James accepted day-to-day clinic coordination.",
        },
    )
    assert transfer.status_code == 201, transfer.text
    transfer_id = transfer.json()["id"]

    pending_completion = client.post(
        f"/api/v1/caregiver-access/responsibility-transfers/{transfer_id}/complete",
        headers=james_headers,
        json={"completion_evidence": "Tried to complete before accepting."},
    )
    assert pending_completion.status_code == 409

    # The pending transfer is visible to James, but the linked follow-up is
    # not assigned to him until he explicitly accepts the responsibility.
    pending_inbox = client.get("/api/v1/caregiver-access/responsibility-transfers", headers=james_headers)
    assert pending_inbox.status_code == 200, pending_inbox.text
    pending_transfer = next(item for item in pending_inbox.json() if item["id"] == transfer_id)
    assert pending_transfer["status"] == "pending"
    assert pending_transfer["related_record_id"] == existing_loop_id
    inherited_loops = client.get("/api/v1/open-loops", headers=james_headers)
    assert inherited_loops.status_code == 200, inherited_loops.text
    assert not any(item["id"] == existing_loop_id for item in inherited_loops.json()["items"])

    db = TestSessionLocal()
    try:
        original = db.query(CaregiverResponsibility).filter_by(id=source_id).one()
        assert original.status.value == "active"
        assert original.caregiver_id == primary["caregiver"]["profile_id"]
    finally:
        db.close()

    accepted = client.post(
        f"/api/v1/caregiver-access/responsibility-transfers/{transfer_id}/accept",
        headers=james_headers,
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["accepted"] is True
    assert accepted.json()["related_record_id"] == existing_loop_id

    accepted_queue = client.get("/api/v1/open-loops/attention-queue", headers=james_headers)
    assert accepted_queue.status_code == 200, accepted_queue.text
    accepted_queue_item = next(item for item in accepted_queue.json()["items"] if item["source"] == "responsibility_transfer")
    assert accepted_queue_item["id"] == transfer_id
    assert accepted_queue_item["workflow_status"] == "accepted"
    assert accepted_queue_item["can_complete_transfer"] is True

    # A post-acceptance reassignment invalidates the recipient's ability to
    # claim the handover is operationalized; the transfer remains accepted.
    db = TestSessionLocal()
    try:
        linked = db.query(OpenLoopRecord).filter_by(id=existing_loop_id).one()
        linked.assigned_caregiver_id = primary["caregiver"]["id"]
        db.commit()
    finally:
        db.close()
    stale_completion = client.post(
        f"/api/v1/caregiver-access/responsibility-transfers/{transfer_id}/complete",
        headers=james_headers,
        json={"completion_evidence": "The follow-up was reviewed."},
    )
    assert stale_completion.status_code == 409

    db = TestSessionLocal()
    try:
        linked = db.query(OpenLoopRecord).filter_by(id=existing_loop_id).one()
        linked.assigned_caregiver_id = james["caregiver"]["id"]
        db.commit()
    finally:
        db.close()

    # Completion is a separate recipient-authored transition. It records that
    # the receiving caregiver has operationalized the handover, not that the
    # underlying follow-up or care outcome is complete.
    completed = client.post(
        f"/api/v1/caregiver-access/responsibility-transfers/{transfer_id}/complete",
        headers=james_headers,
        json={"completion_evidence": "Reviewed the current clinic follow-up, confirmed the next contact step, and took over coordination."},
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["completed"] is True
    assert completed.json()["status"] == "accepted"
    assert completed.json()["handoff_is_completed"] is True
    assert completed.json()["underlying_care_action_completed"] is False

    completed_queue = client.get("/api/v1/open-loops/attention-queue", headers=james_headers)
    assert completed_queue.status_code == 200, completed_queue.text
    assert not any(item["source"] == "responsibility_transfer" and item["id"] == transfer_id for item in completed_queue.json()["items"])
    duplicate_completion = client.post(
        f"/api/v1/caregiver-access/responsibility-transfers/{transfer_id}/complete",
        headers=james_headers,
        json={"completion_evidence": "Repeated completion attempt."},
    )
    assert duplicate_completion.status_code == 409

    # Acceptance moves the follow-up assignment; the original creator remains
    # recorded separately for provenance.
    inherited_loops = client.get("/api/v1/open-loops", headers=james_headers)
    assert inherited_loops.status_code == 200, inherited_loops.text
    inherited_item = next(item for item in inherited_loops.json()["items"] if item["id"] == existing_loop_id)
    assert inherited_item["assigned_caregiver_id"] == james["caregiver_id"]
    assert inherited_item["caregiver_id"] == primary["caregiver"]["id"]
    assert inherited_item["owner_label"] == "James"
    assert len([item for item in inherited_loops.json()["items"] if item["title"] == "Confirm Margaret's clinic appointment"]) == 1

    db = TestSessionLocal()
    try:
        original = db.query(CaregiverResponsibility).filter_by(id=source_id).one()
        replacement = db.query(CaregiverResponsibility).filter_by(id=accepted.json()["new_responsibility_id"]).one()
        persisted_transfer = db.query(CaregiverResponsibilityTransfer).filter_by(id=transfer_id).one()
        persisted_handoff = db.query(CaregiverHandoff).filter(
            CaregiverHandoff.person_id == primary["person"]["id"],
            CaregiverHandoff.from_caregiver_id == primary["caregiver"]["profile_id"],
            CaregiverHandoff.to_caregiver_id == james["caregiver_profile_id"],
            CaregiverHandoff.provenance == "caregiver_access.responsibility_transfer:" + transfer_id,
        ).one()
        assert persisted_handoff.responsibility_type == "clinic_follow_up"
        assert persisted_handoff.acceptance_status.value == "accepted"
        assert persisted_handoff.is_completed is False
        assert persisted_handoff.acceptance_evidence
        assert original.status.value == "historical"
        assert original.effective_end is not None
        assert replacement.status.value == "active"
        assert replacement.caregiver_id == james["caregiver_profile_id"]
        assert replacement.acceptance_status.value == "explicit"
        assert persisted_transfer.status == "accepted"
        assert persisted_transfer.completed_at is not None
        assert persisted_transfer.completed_by_caregiver_id == james["caregiver"]["id"]
        assert "took over coordination" in persisted_transfer.completion_evidence
        assert persisted_transfer.related_record_id == existing_loop_id
        assert persisted_handoff.is_completed is True
        assert persisted_handoff.completed_at is not None
        assert persisted_handoff.completed_by_caregiver_id == james["caregiver_profile_id"]
        linked_loop = db.query(OpenLoopRecord).filter_by(id=existing_loop_id).one()
        assert linked_loop.status == "open", "handover completion must not close the underlying care follow-up"
        active_followups = [
            item for item in db.query(CaregiverResponsibility).filter_by(
                person_id=primary["person"]["id"],
                responsibility_type="clinic_follow_up",
            ).all()
            if item.status.value == "active"
        ]
        assert len(active_followups) == 1
    finally:
        db.close()


def test_responsibility_transfer_is_marked_stale_when_source_changes_after_proposal():
    client = TestClient(app)
    primary = create_primary(client)
    owner_headers = {"Authorization": f"Bearer {primary['access_token']}"}
    invite = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=owner_headers,
        json={"email": "james@example.com"},
    ).json()
    james = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invite["invitation_token"],
            "email": "james@example.com",
            "password": "a-long-test-password-123",
            "name": "James",
        },
    ).json()
    james_headers = {"Authorization": f"Bearer {james['access_token']}"}
    responsibility = client.post(
        "/api/v1/caregiver-responsibilities",
        headers=owner_headers,
        json={
            "person_id": primary["person"]["id"],
            "caregiver_id": primary["caregiver"]["profile_id"],
            "responsibility_type": "clinic_follow_up",
            "scope": "Confirm the clinic appointment",
            "effective_start": "2026-11-12T09:00:00+00:00",
            "status": "active",
            "acceptance_status": "explicit",
        },
    )
    assert responsibility.status_code == 200, responsibility.text
    transfer = client.post(
        "/api/v1/caregiver-access/responsibility-transfers",
        headers=owner_headers,
        json={
            "source_responsibility_id": responsibility.json()["id"],
            "to_caregiver_profile_id": james["caregiver_profile_id"],
            "reason": "Propose the clinic follow-up transfer.",
        },
    )
    assert transfer.status_code == 201, transfer.text

    db = TestSessionLocal()
    try:
        source = db.query(CaregiverResponsibility).filter_by(id=responsibility.json()["id"]).one()
        source.scope = "Confirm the clinic appointment and obtain the written result."
        db.commit()
    finally:
        db.close()

    accepted = client.post(
        f"/api/v1/caregiver-access/responsibility-transfers/{transfer.json()['id']}/accept",
        headers=james_headers,
    )
    assert accepted.status_code == 409, accepted.text

    db = TestSessionLocal()
    try:
        stored = db.query(CaregiverResponsibilityTransfer).filter_by(id=transfer.json()["id"]).one()
        source = db.query(CaregiverResponsibility).filter_by(id=responsibility.json()["id"]).one()
        assert stored.status == "stale"
        assert stored.stale_at is not None
        assert stored.stale_reason
        assert getattr(source.status, "value", source.status) == "active"
        assert source.caregiver_id == primary["caregiver"]["profile_id"]
        assert db.query(CaregiverResponsibility).filter_by(
            person_id=primary["person"]["id"],
            responsibility_type="clinic_follow_up",
        ).count() == 1
    finally:
        db.close()


def test_responsibility_transfer_decline_records_actor_time_and_reason():
    client = TestClient(app)
    primary = create_primary(client)
    owner_headers = {"Authorization": f"Bearer {primary['access_token']}"}
    invite = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=owner_headers,
        json={"email": "james@example.com"},
    ).json()
    james = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invite["invitation_token"],
            "email": "james@example.com",
            "password": "a-long-test-password-123",
            "name": "James",
        },
    ).json()
    james_headers = {"Authorization": f"Bearer {james['access_token']}"}
    responsibility = client.post(
        "/api/v1/caregiver-responsibilities",
        headers=owner_headers,
        json={
            "person_id": primary["person"]["id"],
            "caregiver_id": primary["caregiver"]["profile_id"],
            "responsibility_type": "paperwork",
            "scope": "Complete the clinic paperwork",
            "effective_start": "2026-11-12T09:00:00+00:00",
            "status": "active",
            "acceptance_status": "explicit",
        },
    )
    assert responsibility.status_code == 200, responsibility.text
    transfer = client.post(
        "/api/v1/caregiver-access/responsibility-transfers",
        headers=owner_headers,
        json={
            "source_responsibility_id": responsibility.json()["id"],
            "to_caregiver_profile_id": james["caregiver_profile_id"],
            "reason": "Please take over the paperwork.",
        },
    )
    assert transfer.status_code == 201, transfer.text

    rejected = client.post(
        f"/api/v1/caregiver-access/responsibility-transfers/{transfer.json()['id']}/reject",
        headers=james_headers,
        json={"reason": "I cannot take this on during the requested period."},
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["rejected"] is True
    assert rejected.json()["rejection_reason"] == "I cannot take this on during the requested period."
    assert rejected.json()["rejected_at"]

    db = TestSessionLocal()
    try:
        stored = db.query(CaregiverResponsibilityTransfer).filter_by(id=transfer.json()["id"]).one()
        source = db.query(CaregiverResponsibility).filter_by(id=responsibility.json()["id"]).one()
        assert stored.status == "rejected"
        assert stored.rejected_by_caregiver_id == james["caregiver_id"]
        assert stored.rejected_at is not None
        assert stored.rejection_reason == rejected.json()["rejection_reason"]
        assert source.status.value == "active"
        assert source.caregiver_id == primary["caregiver"]["profile_id"]
    finally:
        db.close()


def test_responsibility_transfer_cannot_be_accepted_by_wrong_caregiver():
    client = TestClient(app)
    primary = create_primary(client)
    owner_headers = {"Authorization": f"Bearer {primary['access_token']}"}
    invite = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=owner_headers,
        json={"email": "james@example.com"},
    ).json()
    james = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invite["invitation_token"],
            "email": "james@example.com",
            "password": "a-long-test-password-123",
            "name": "James",
        },
    ).json()
    responsibility = client.post(
        "/api/v1/caregiver-responsibilities",
        headers=owner_headers,
        json={
            "person_id": primary["person"]["id"],
            "caregiver_id": primary["caregiver"]["profile_id"],
            "responsibility_type": "paperwork",
            "effective_start": "2026-11-12T09:00:00+00:00",
            "status": "active",
        },
    ).json()
    transfer = client.post(
        "/api/v1/caregiver-access/responsibility-transfers",
        headers=owner_headers,
        json={
            "source_responsibility_id": responsibility["id"],
            "to_caregiver_profile_id": james["caregiver_profile_id"],
        },
    ).json()

    wrong_accept = client.post(
        f"/api/v1/caregiver-access/responsibility-transfers/{transfer['id']}/accept",
        headers=owner_headers,
    )
    assert wrong_accept.status_code == 404


def test_primary_caregiver_authority_moves_only_after_recipient_acceptance():
    client = TestClient(app)
    sarah = create_primary(client)
    sarah_headers = {"Authorization": f"Bearer {sarah['access_token']}"}
    invitation = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=sarah_headers,
        json={"email": "james@example.com"},
    ).json()
    james = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invitation["invitation_token"],
            "email": "james@example.com",
            "password": "a-long-test-password-123",
            "name": "James",
        },
    ).json()
    james_headers = {"Authorization": f"Bearer {james['access_token']}"}

    requested = client.post(
        "/api/v1/caregiver-access/primary-transfers",
        headers=sarah_headers,
        json={"to_caregiver_id": james["caregiver_id"], "reason": "James is taking over day-to-day care."},
    )
    assert requested.status_code == 201, requested.text
    transfer_id = requested.json()["id"]

    # Merely proposing the transition must not remove Sarah's authority.
    still_primary = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=sarah_headers,
        json={"email": "paperwork-helper@example.com"},
    )
    assert still_primary.status_code == 201, still_primary.text

    accepted = client.post(
        f"/api/v1/caregiver-access/primary-transfers/{transfer_id}/accept",
        headers=james_headers,
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["accepted"] is True
    assert accepted.json()["previous_caregiver_access_retained"] is True

    members = client.get("/api/v1/caregiver-access/members", headers=james_headers)
    assert members.status_code == 200, members.text
    by_id = {item["caregiver_id"]: item for item in members.json()}
    assert by_id[james["caregiver_id"]]["role"] == "primary"
    assert by_id[james["caregiver_id"]]["can_manage_members"] is True
    assert by_id[sarah["caregiver"]["id"]]["role"] == "family"
    assert by_id[sarah["caregiver"]["id"]]["can_manage_members"] is False

    sarah_cannot_manage = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=sarah_headers,
        json={"email": "later-helper@example.com"},
    )
    assert sarah_cannot_manage.status_code == 403

    # Sarah's active family access and historical identity are retained.
    sarah_can_still_read = client.get(
        f"/api/v1/evidence/{sarah['person']['id']}",
        headers=sarah_headers,
    )
    assert sarah_can_still_read.status_code == 200


def test_paperwork_only_scope_restricts_existing_sessions_without_erasing_history():
    client = TestClient(app)
    sarah = create_primary(client)
    sarah_headers = {"Authorization": f"Bearer {sarah['access_token']}"}
    invitation = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=sarah_headers,
        json={"email": "james@example.com"},
    ).json()
    james = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invitation["invitation_token"],
            "email": "james@example.com",
            "password": "a-long-test-password-123",
            "name": "James",
        },
    ).json()
    james_headers = {"Authorization": f"Bearer {james['access_token']}"}
    person_id = sarah["person"]["id"]
    original_note = client.post(
        f"/api/v1/evidence?person_id={person_id}",
        headers=sarah_headers,
        json={
            "person_id": person_id,
            "uploaded_by_caregiver_id": sarah["caregiver"]["id"],
            "type": "note",
            "evidence_kind": "caregiver_report",
            "epistemic_status": "unverified",
            "source_text": "Sarah: The appointment letter arrived.",
        },
    )
    assert original_note.status_code in {200, 201}, original_note.text
    original_note_id = original_note.json()["id"]
    primary_transfer = client.post(
        "/api/v1/caregiver-access/primary-transfers",
        headers=sarah_headers,
        json={"to_caregiver_id": james["caregiver_id"]},
    ).json()
    accepted = client.post(
        f"/api/v1/caregiver-access/primary-transfers/{primary_transfer['id']}/accept",
        headers=james_headers,
    )
    assert accepted.status_code == 200, accepted.text

    narrowed = client.patch(
        f"/api/v1/caregiver-access/members/{sarah['caregiver']['id']}/access-scope",
        headers=james_headers,
        json={"access_scope": "documents_only"},
    )
    assert narrowed.status_code == 200, narrowed.text

    # Documents remain available; non-document uploads and downloads do not.
    document_bytes = b"Clinic letter: appointment confirmed."
    uploaded_document = client.post(
        "/api/v1/upload",
        headers=sarah_headers,
        data={"person_id": person_id, "caregiver_id": sarah["caregiver"]["id"], "evidence_type": "document"},
        files={"file": ("clinic-letter.txt", document_bytes, "text/plain")},
    )
    assert uploaded_document.status_code == 201, uploaded_document.text
    document_id = uploaded_document.json()["evidence_id"]
    blocked_upload = client.post(
        "/api/v1/upload",
        headers=sarah_headers,
        data={"person_id": person_id, "caregiver_id": sarah["caregiver"]["id"], "evidence_type": "note"},
        files={"file": ("care-note.txt", b"Care update.", "text/plain")},
    )
    assert blocked_upload.status_code == 403, blocked_upload.text
    visible_evidence = client.get(f"/api/v1/evidence/{person_id}", headers=sarah_headers)
    assert visible_evidence.status_code == 200, visible_evidence.text
    assert {item["id"] for item in visible_evidence.json()} == {document_id}
    assert client.get(f"/api/v1/upload/{original_note_id}", headers=sarah_headers).status_code == 404
    downloaded_document = client.get(f"/api/v1/upload/{document_id}", headers=sarah_headers)
    assert downloaded_document.status_code == 200, downloaded_document.text
    assert downloaded_document.content == document_bytes

    # Existing bearer sessions observe the new scope on the next request.
    care_record_denied = client.get(
        "/api/v1/care-continuity/current-care",
        headers=sarah_headers,
    )
    assert care_record_denied.status_code == 403

    paperwork_allowed = client.get(
        "/api/v1/documents/intelligence",
        headers=sarah_headers,
    )
    assert paperwork_allowed.status_code == 200, paperwork_allowed.text

    # James retains full record access; Sarah's historical identity is not deleted.
    full_access = client.get(
        "/api/v1/care-continuity/current-care",
        headers=james_headers,
    )
    assert full_access.status_code == 200, full_access.text



def test_member_operation_permissions_are_enforced_for_reminders():
    client = TestClient(app)
    primary = create_primary(client)
    owner_headers = {"Authorization": f"Bearer {primary['access_token']}"}
    invite = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=owner_headers,
        json={"email": "limited-caregiver@example.com"},
    ).json()
    accepted = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invite["invitation_token"],
            "email": "limited-caregiver@example.com",
            "password": "a-long-test-password-123",
            "name": "Limited caregiver",
        },
    )
    assert accepted.status_code == 201, accepted.text
    member = accepted.json()
    member_headers = {"Authorization": f"Bearer {member['access_token']}"}

    empty = client.patch(
        f"/api/v1/caregiver-access/members/{member['caregiver_id']}/permissions",
        headers=owner_headers,
        json={"permissions": []},
    )
    assert empty.status_code == 200, empty.text
    denied_empty_read = client.get(
        f"/api/v1/reminders/{primary['person']['id']}",
        headers=member_headers,
    )
    assert denied_empty_read.status_code == 403, denied_empty_read.text

    changed = client.patch(
        f"/api/v1/caregiver-access/members/{member['caregiver_id']}/permissions",
        headers=owner_headers,
        json={"permissions": ["view_lcr"]},
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["permissions"] == ["view_lcr"]

    reminders = client.get(
        f"/api/v1/reminders/{primary['person']['id']}",
        headers=member_headers,
    )
    assert reminders.status_code == 200, reminders.text

    denied = client.post(
        "/api/v1/reminders",
        headers=member_headers,
        json={
            "person_id": primary["person"]["id"],
            "title": "Permission boundary test",
            "due_at": "2026-12-01T09:00:00+00:00",
        },
    )
    assert denied.status_code == 403, denied.text

    restored = client.patch(
        f"/api/v1/caregiver-access/members/{member['caregiver_id']}/permissions",
        headers=owner_headers,
        json={"permissions": ["view_lcr", "manage_reminders", "complete_assigned_reminders"]},
    )
    assert restored.status_code == 200, restored.text
    created = client.post(
        "/api/v1/reminders",
        headers=member_headers,
        json={
            "person_id": primary["person"]["id"],
            "title": "Permission boundary test",
            "due_at": "2026-12-01T09:00:00+00:00",
        },
    )
    assert created.status_code == 201, created.text


def test_member_operation_permissions_gate_open_loop_mutations():
    client = TestClient(app)
    primary = create_primary(client)
    owner_headers = {"Authorization": f"Bearer {primary['access_token']}"}
    invite = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=owner_headers,
        json={"email": "read-only-loops@example.com"},
    ).json()
    accepted = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invite["invitation_token"],
            "email": "read-only-loops@example.com",
            "password": "a-long-test-password-123",
            "name": "Read-only caregiver",
        },
    )
    assert accepted.status_code == 201, accepted.text
    member = accepted.json()
    member_headers = {"Authorization": f"Bearer {member['access_token']}"}

    changed = client.patch(
        f"/api/v1/caregiver-access/members/{member['caregiver_id']}/permissions",
        headers=owner_headers,
        json={"permissions": ["view_lcr"]},
    )
    assert changed.status_code == 200, changed.text

    read = client.get("/api/v1/open-loops", headers=member_headers)
    assert read.status_code == 200, read.text
    denied = client.post(
        "/api/v1/open-loops",
        headers=member_headers,
        json={
            "loop_type": "pending_action",
            "title": "Read-only member cannot create this",
            "description": "This write requires manage_responsibilities.",
            "idempotency_key": "readonly-open-loop-001",
        },
    )
    assert denied.status_code == 403, denied.text


def test_member_permissions_cannot_grant_membership_administration():
    client = TestClient(app)
    primary = create_primary(client)
    owner_headers = {"Authorization": f"Bearer {primary['access_token']}"}
    invite = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=owner_headers,
        json={"email": "limited-admin@example.com"},
    ).json()
    accepted = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invite["invitation_token"],
            "email": "limited-admin@example.com",
            "password": "a-long-test-password-123",
            "name": "Limited admin",
        },
    ).json()
    denied = client.patch(
        f"/api/v1/caregiver-access/members/{accepted['caregiver_id']}/permissions",
        headers=owner_headers,
        json={"permissions": ["view_lcr", "manage_members"]},
    )
    assert denied.status_code == 422, denied.text



def test_invitation_is_invalidated_when_inviting_administrator_loses_authority():
    client = TestClient(app)
    primary = create_primary(client)
    owner_headers = {"Authorization": f"Bearer {primary['access_token']}"}
    created = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=owner_headers,
        json={"email": "pending-invitee@example.com"},
    )
    assert created.status_code == 201, created.text
    invite = created.json()

    db = TestSessionLocal()
    try:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=primary["person"]["id"],
            caregiver_id=primary["caregiver"]["id"],
        ).one()
        grant.can_manage_members = False
        db.commit()
    finally:
        db.close()

    accepted = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invite["invitation_token"],
            "email": "pending-invitee@example.com",
            "password": "a-long-test-password-123",
            "name": "Pending invitee",
        },
    )
    assert accepted.status_code == 410, accepted.text

    db = TestSessionLocal()
    try:
        stored = db.query(CaregiverInvitation).filter_by(id=invite["invitation_id"]).one()
        assert stored.status == "revoked"
        assert stored.revoked_at is not None
    finally:
        db.close()


def test_explicit_empty_member_permissions_deny_operations_without_legacy_fallback():
    client = TestClient(app)
    primary = create_primary(client)
    owner_headers = {"Authorization": f"Bearer {primary['access_token']}"}
    invite = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=owner_headers,
        json={"email": "restricted-caregiver@example.com"},
    )
    assert invite.status_code == 201, invite.text
    accepted = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invite.json()["invitation_token"],
            "email": "restricted-caregiver@example.com",
            "password": "a-long-test-password-123",
            "name": "Restricted caregiver",
        },
    )
    assert accepted.status_code == 201, accepted.text
    member = accepted.json()
    member_headers = {"Authorization": f"Bearer {member['access_token']}"}

    update = client.patch(
        f"/api/v1/caregiver-access/members/{member['caregiver_id']}/permissions",
        headers=owner_headers,
        json={"permissions": []},
    )
    assert update.status_code == 200, update.text
    assert update.json()["permissions"] == []

    members = client.get("/api/v1/caregiver-access/members", headers=owner_headers)
    assert members.status_code == 200, members.text
    restricted = next(row for row in members.json() if row["caregiver_id"] == member["caregiver_id"])
    assert restricted["permissions"] == []

    denied = client.get(
        f"/api/v1/reminders/{primary['person']['id']}",
        headers=member_headers,
    )
    assert denied.status_code == 403, denied.text


def test_handoff_reads_require_explicit_manage_handoffs_permission():
    client = TestClient(app)
    primary = create_primary(client)
    headers = {"Authorization": f"Bearer {primary['access_token']}"}
    db = TestSessionLocal()
    try:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=primary["person"]["id"],
            caregiver_id=primary["caregiver"]["id"],
        ).one()
        grant.can_manage_members = False
        grant.permissions = ["view_lcr", "add_evidence"]
        db.commit()
    finally:
        db.close()

    for path in (
        "/api/v1/handoffs/directory/recipients",
        "/api/v1/handoffs/inbox",
        "/api/v1/handoffs/outbox",
    ):
        response = client.get(path, headers=headers)
        assert response.status_code == 403, (path, response.text)
        assert "manage handoffs" in response.text.lower()



def test_legacy_appointment_reads_and_mutations_enforce_operation_permissions():
    client = TestClient(app)
    primary = create_primary(client)
    headers = {"Authorization": f"Bearer {primary['access_token']}"}
    person_id = primary["person"]["id"]
    caregiver_id = primary["caregiver"]["id"]

    created = client.post(
        "/api/v1/appointments",
        headers=headers,
        json={
            "person_id": person_id,
            "title": "Neurology follow-up",
            "scheduled_at": "2026-12-03T10:00:00+00:00",
            "scheduled_at_timezone": "UTC",
            "created_by_caregiver_id": caregiver_id,
        },
    )
    assert created.status_code == 200, created.text
    appointment_id = created.json()["id"]

    db = TestSessionLocal()
    try:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=person_id,
            caregiver_id=caregiver_id,
        ).one()
        grant.can_manage_members = False
        grant.permissions = ["view_lcr"]
        db.commit()
    finally:
        db.close()

    readable = client.get(f"/api/v1/appointments/{person_id}", headers=headers)
    assert readable.status_code == 200, readable.text
    assert any(item["id"] == appointment_id for item in readable.json())

    denied_create = client.post(
        "/api/v1/appointments",
        headers=headers,
        json={
            "person_id": person_id,
            "title": "Unauthorized appointment",
            "scheduled_at": "2026-12-04T10:00:00+00:00",
            "scheduled_at_timezone": "UTC",
            "created_by_caregiver_id": caregiver_id,
        },
    )
    assert denied_create.status_code == 403, denied_create.text
    assert "correct records" in denied_create.text.lower()

    denied_lifecycle = client.patch(
        f"/api/v1/appointments/{appointment_id}/lifecycle",
        headers=headers,
    )
    assert denied_lifecycle.status_code == 403, denied_lifecycle.text
    assert "correct records" in denied_lifecycle.text.lower()


def test_handoff_acceptance_and_revocation_require_manage_handoffs_permission():
    client = TestClient(app)
    primary = create_primary(client)
    headers = {"Authorization": f"Bearer {primary['access_token']}"}
    db = TestSessionLocal()
    try:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=primary["person"]["id"],
            caregiver_id=primary["caregiver"]["id"],
        ).one()
        grant.can_manage_members = False
        grant.permissions = ["view_lcr", "add_evidence", "share_summaries"]
        db.commit()
    finally:
        db.close()

    denied_revoke = client.post(
        "/api/v1/handoffs/nonexistent-handoff/revoke",
        headers=headers,
    )
    assert denied_revoke.status_code == 403, denied_revoke.text
    assert "manage handoffs" in denied_revoke.text.lower()

    denied_accept = client.post(
        "/api/v1/handoffs/nonexistent-handoff/accept",
        headers=headers,
    )
    assert denied_accept.status_code == 403, denied_accept.text
    assert "manage handoffs" in denied_accept.text.lower()

    denied_legacy_accept = client.post(
        "/api/v1/caregiver-handoffs/nonexistent-handoff/accept",
        headers=headers,
    )
    assert denied_legacy_accept.status_code == 403, denied_legacy_accept.text
    assert "manage handoffs" in denied_legacy_accept.text.lower()



def test_legacy_situation_and_orientation_routes_enforce_operation_permissions():
    client = TestClient(app)
    primary = create_primary(client)
    owner_headers = {"Authorization": f"Bearer {primary['access_token']}"}

    invite = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=owner_headers,
        json={"email": "limited@example.com"},
    )
    assert invite.status_code == 201, invite.text
    accepted = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invite.json()["invitation_token"],
            "email": "limited@example.com",
            "password": "a-long-test-password-123",
            "name": "Limited",
        },
    )
    assert accepted.status_code == 201, accepted.text
    limited = accepted.json()
    limited_headers = {"Authorization": f"Bearer {limited['access_token']}"}

    # Keep full_record scope so middleware admits these URLs. The operation
    # permission layer must still reject a grant that only allows documents.
    db = TestSessionLocal()
    try:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=primary["person"]["id"],
            caregiver_id=limited["caregiver_id"],
        ).one()
        grant.access_scope = "full_record"
        grant.permissions = ["view_documents"]
        db.commit()
    finally:
        db.close()

    denied_situation = client.get("/api/situation", headers=limited_headers)
    assert denied_situation.status_code == 403, denied_situation.text

    denied_orientation = client.post(
        "/api/lcr/orientation",
        headers=limited_headers,
        json={"raw_input": "Help me understand this care record."},
    )
    assert denied_orientation.status_code == 403, denied_orientation.text

    denied_capture = client.post(
        "/api/situation",
        headers=limited_headers,
        json={
            "person_id": primary["person"]["id"],
            "caregiver_id": limited["caregiver_id"],
            "raw_input": "Margaret seemed more confused this morning.",
            "capture_category": "behavior",
        },
    )
    assert denied_capture.status_code == 403, denied_capture.text

    denied_display_name_change = client.patch(
        "/api/situation",
        headers=limited_headers,
        json={
            "person_id": primary["person"]["id"],
            "caregiver_id": limited["caregiver_id"],
            "display_name": "Changed without permission",
        },
    )
    assert denied_display_name_change.status_code == 403, denied_display_name_change.text



def test_documents_only_grant_is_denied_on_every_registered_non_document_v1_operation():
    """Exercise the live middleware boundary against every mounted v1 route.

    This deliberately tests the global documents-only restriction, not merely
    the permission helper. New routes are automatically included so route drift
    cannot silently widen a documents-only caregiver's access.
    """
    import re

    from app.main import PUBLIC_V1_ENDPOINTS

    try:
        from fastapi.routing import iter_route_contexts
        route_contexts = list(iter_route_contexts(app.routes))
    except ImportError:
        route_contexts = list(app.routes)

    client = TestClient(app)
    primary = create_primary(client)
    headers = {"Authorization": f"Bearer {primary['access_token']}"}

    db = TestSessionLocal()
    try:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=primary["person"]["id"],
            caregiver_id=primary["caregiver"]["id"],
        ).one()
        grant.access_scope = "documents_only"
        grant.permissions = ["view_documents"]
        grant.can_manage_members = False
        db.commit()
    finally:
        db.close()

    document_scope_prefixes = (
        "/api/v1/documents",
        "/api/v1/upload",
        "/api/v1/evidence",
        "/api/v1/appointment-workspaces",
        "/api/v1/appointments",
        "/api/v1/privacy/requests",
        "/api/v1/transparency",
        "/api/v1/sessions/refresh",
    )
    reviewer_path = re.compile(
        r"/api/v1/privacy/requests/(?:reviewer/pending|[^/]+/(?:review|fulfil-export|fulfil-correction|fulfil-deletion))"
    )

    operations = set()
    for context in route_contexts:
        route = getattr(context, "route", context)
        path = getattr(context, "path", getattr(route, "path", ""))
        methods = getattr(context, "methods", getattr(route, "methods", None)) or set()
        if not path.startswith("/api/v1/"):
            continue
        for method in methods:
            method = method.upper()
            if method not in {"HEAD", "OPTIONS"}:
                operations.add((path, method))

    expected_denials = []
    for path, method in sorted(operations):
        if (path, method) in PUBLIC_V1_ENDPOINTS:
            continue
        if path == "/api/v1/sessions/anonymous" and method == "POST":
            continue
        if path == "/api/v1/share-intake" and method == "POST":
            continue
        if path == "/api/v1/share-intake" and method == "GET":
            continue
        if path.startswith("/api/v1/share-intake/") and method == "GET":
            continue
        if reviewer_path.fullmatch(path):
            continue
        if path.startswith("/api/v1/community"):
            continue
        if any(path == prefix or path.startswith(prefix + "/") for prefix in document_scope_prefixes):
            continue

        request_path = re.sub(r"\{[^}]+\}", "authz-probe-resource-id", path)
        response = client.request(method, request_path, headers=headers)
        expected_denials.append((method, path, response.status_code))
        assert response.status_code == 403, (
            "A documents-only caregiver reached a non-document API operation: "
            f"{method} {path} returned {response.status_code}, expected 403. "
            f"Response: {response.text[:300]}"
        )

    assert expected_denials, "The route inventory did not exercise any documents-only denial paths."



def test_invited_full_record_caregiver_cannot_correct_records_without_explicit_permission():
    """Prove operation-level permission enforcement at the HTTP boundary."""
    client = TestClient(app)
    primary = create_primary(client)
    owner_headers = {"Authorization": f"Bearer {primary['access_token']}"}
    email = "limited-correction@example.test"
    test_password = "P" * 40

    invite_response = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=owner_headers,
        json={"email": email, "expires_in_days": 7},
    )
    assert invite_response.status_code == 201, invite_response.text
    invitation = invite_response.json()
    accepted = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invitation["invitation_token"],
            "email": email,
            "password": test_password,
            "name": "Limited Caregiver",
        },
    )
    assert accepted.status_code == 201, accepted.text
    invitee = accepted.json()
    invitee_headers = {"Authorization": f"Bearer {invitee['access_token']}"}

    db = TestSessionLocal()
    try:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=primary["person"]["id"],
            caregiver_id=invitee["caregiver_id"],
        ).one()
        assert grant.status == "active"
        assert grant.access_scope == "full_record"
        assert grant.can_manage_members is False
        assert "view_lcr" in grant.permissions
        assert "correct_records" not in grant.permissions
    finally:
        db.close()

    lcr_read = client.get(
        f"/api/v1/evidence/{primary['person']['id']}",
        headers=invitee_headers,
    )
    assert lcr_read.status_code == 200, lcr_read.text

    denied_correction = client.post(
        "/api/v1/corrections",
        headers=invitee_headers,
        json={
            "person_id": primary["person"]["id"],
            "caregiver_id": invitee["caregiver_id"],
            "target_type": "care_event",
            "target_id": "not-an-existing-care-event",
            "original_text": "Original observation",
            "corrected_text": "Corrected observation",
            "reason": "The original report was inaccurate.",
        },
    )
    assert denied_correction.status_code == 403, denied_correction.text



def test_caregiver_session_cannot_cross_person_scope_or_download_foreign_evidence():
    """A valid session is not authority to substitute another care-recipient ID."""
    client = TestClient(app)
    alice = create_primary(client)
    bob = create_primary(client)
    alice_headers = {"Authorization": f"Bearer {alice['access_token']}"}
    bob_headers = {"Authorization": f"Bearer {bob['access_token']}"}

    bob_upload = client.post(
        "/api/v1/upload",
        headers=bob_headers,
        data={
            "person_id": bob["person"]["id"],
            "caregiver_id": bob["caregiver"]["id"],
            "evidence_type": "document",
        },
        files={"file": ("bob-private-note.txt", b"Bob's private care record.", "text/plain")},
    )
    assert bob_upload.status_code == 201, bob_upload.text
    foreign_evidence_id = bob_upload.json()["evidence_id"]

    # A's bearer token cannot use B's person identifier on a person-scoped read.
    foreign_person_read = client.get(
        f"/api/v1/evidence/{bob['person']['id']}",
        headers=alice_headers,
    )
    assert foreign_person_read.status_code == 403, foreign_person_read.text

    # Nor can A bypass the person path by supplying B's child evidence ID.
    foreign_binary_read = client.get(
        f"/api/v1/upload/{foreign_evidence_id}",
        headers=alice_headers,
    )
    assert foreign_binary_read.status_code == 403, foreign_binary_read.text

    # A write body cannot switch the bearer session's care-recipient scope.
    foreign_correction = client.post(
        "/api/v1/corrections",
        headers=alice_headers,
        json={
            "person_id": bob["person"]["id"],
            "caregiver_id": alice["caregiver"]["id"],
            "target_type": "care_event",
            "target_id": "foreign-person-event",
            "original_text": "Original report",
            "corrected_text": "Corrected report",
            "reason": "The original report was inaccurate.",
        },
    )
    assert foreign_correction.status_code == 403, foreign_correction.text
    with TestSessionLocal() as db:
        assert db.query(Correction).filter(
            Correction.person_id == bob["person"]["id"],
        ).count() == 0, "a denied cross-person correction must not leave a partial receipt"

    # The legitimate owner can still retrieve the same document.
    owner_binary_read = client.get(
        f"/api/v1/upload/{foreign_evidence_id}",
        headers=bob_headers,
    )
    assert owner_binary_read.status_code == 200, owner_binary_read.text



def test_full_record_caregiver_without_document_permission_cannot_download_document():
    """Full-record access does not implicitly include document-byte access."""
    client = TestClient(app)
    primary = create_primary(client)
    owner_headers = {"Authorization": f"Bearer {primary['access_token']}"}

    uploaded = client.post(
        "/api/v1/upload",
        headers=owner_headers,
        data={
            "person_id": primary["person"]["id"],
            "caregiver_id": primary["caregiver"]["id"],
            "evidence_type": "document",
        },
        files={"file": ("restricted-note.txt", b"Restricted document bytes.", "text/plain")},
    )
    assert uploaded.status_code == 201, uploaded.text
    evidence_id = uploaded.json()["evidence_id"]

    email = "no-document-access@example.test"
    invitation = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=owner_headers,
        json={"email": email, "expires_in_days": 7},
    )
    assert invitation.status_code == 201, invitation.text
    accepted = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invitation.json()["invitation_token"],
            "email": email,
            "password": "restricted-document-test-password",
            "name": "No Document Access",
        },
    )
    assert accepted.status_code == 201, accepted.text
    member_headers = {"Authorization": f"Bearer {accepted.json()['access_token']}"}

    db = TestSessionLocal()
    try:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=primary["person"]["id"],
            caregiver_id=accepted.json()["caregiver_id"],
        ).one()
        permissions = sorted(set(grant.permissions or []) - {"view_documents"})
    finally:
        db.close()

    changed = client.patch(
        f"/api/v1/caregiver-access/members/{accepted.json()['caregiver_id']}/permissions",
        headers=owner_headers,
        json={"permissions": permissions},
    )
    assert changed.status_code == 200, changed.text

    # The caregiver still has ordinary LCR access but cannot fetch document bytes.
    lcr_read = client.get(
        f"/api/v1/evidence/{primary['person']['id']}",
        headers=member_headers,
    )
    assert lcr_read.status_code == 200, lcr_read.text
    denied_document = client.get(
        f"/api/v1/upload/{evidence_id}",
        headers=member_headers,
    )
    assert denied_document.status_code == 403, denied_document.text

    owner_document = client.get(
        f"/api/v1/upload/{evidence_id}",
        headers=owner_headers,
    )
    assert owner_document.status_code == 200, owner_document.text


def test_member_management_flag_does_not_grant_non_primary_permission_wildcard():
    from types import SimpleNamespace

    non_primary = SimpleNamespace(
        role="family",
        status="active",
        revoked_at=None,
        access_scope="full_record",
        permissions=[],
        can_manage_members=True,
    )
    assert caregiver_has_permission(non_primary, "view_lcr") is False
    assert caregiver_has_permission(non_primary, "correct_records") is False

    primary = SimpleNamespace(
        role="primary",
        status="active",
        revoked_at=None,
        access_scope="full_record",
        permissions=[],
        can_manage_members=True,
    )
    assert caregiver_has_permission(primary, "view_lcr") is True
    assert caregiver_has_permission(primary, "correct_records") is True


def test_non_primary_grant_cannot_manage_members_even_if_admin_flag_is_set():
    client = TestClient(app)
    primary = create_primary(client)
    primary_headers = {"Authorization": f"Bearer {primary['access_token']}"}
    invitation = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=primary_headers,
        json={"email": "legacy-admin-flag@example.test", "expires_in_days": 7},
    )
    assert invitation.status_code == 201, invitation.text
    accepted = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invitation.json()["invitation_token"],
            "email": "legacy-admin-flag@example.test",
            "password": "legacy-admin-flag-test-password",
            "name": "Family caregiver",
        },
    )
    assert accepted.status_code == 201, accepted.text

    db = TestSessionLocal()
    try:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=primary["person"]["id"],
            caregiver_id=accepted.json()["caregiver_id"],
        ).one()
        assert grant.role == "family"
        grant.can_manage_members = True
        db.commit()
    finally:
        db.close()

    member_headers = {"Authorization": f"Bearer {accepted.json()['access_token']}"}
    members = client.get("/api/v1/caregiver-access/members", headers=member_headers)
    assert members.status_code == 403, members.text
    attempted_invitation = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=member_headers,
        json={"email": "unauthorized-third-party@example.test"},
    )
    assert attempted_invitation.status_code == 403, attempted_invitation.text


def test_assigned_caregiver_can_explicitly_reconfirm_legacy_responsibility():
    client = TestClient(app)
    primary = create_primary(client)
    headers = {"Authorization": f"Bearer {primary['access_token']}"}
    created = client.post(
        "/api/v1/caregiver-responsibilities",
        headers=headers,
        json={
            "person_id": primary["person"]["id"],
            "caregiver_id": primary["caregiver"]["profile_id"],
            "responsibility_type": "medication_pickup",
            "scope": "Pick up the monthly prescription",
            "effective_start": "2026-11-12T09:00:00+00:00",
            "status": "active",
            "acceptance_status": "unknown",
            "assignment_source": "legacy_import",
        },
    )
    assert created.status_code == 200, created.text
    responsibility_id = created.json()["id"]

    confirmed = client.post(
        f"/api/v1/caregiver-access/responsibilities/{responsibility_id}/confirm",
        headers=headers,
        json={"confirmation": "I still handle this pickup and understand the responsibility."},
    )
    assert confirmed.status_code == 200, confirmed.text
    body = confirmed.json()
    assert body["confirmed"] is True
    assert body["acceptance_status"] == "explicit"
    assert body["assignment_source"] == "caregiver_reconfirmed"
    assert body["completion_claimed"] is False

    db = TestSessionLocal()
    try:
        persisted = db.query(CaregiverResponsibility).filter_by(id=responsibility_id).one()
        assert persisted.caregiver_id == primary["caregiver"]["profile_id"]
        assert persisted.status.value == "active"
        assert persisted.acceptance_status.value == "explicit"
        assert "I still handle this pickup" in persisted.provenance
    finally:
        db.close()

    replay = client.post(
        f"/api/v1/caregiver-access/responsibilities/{responsibility_id}/confirm",
        headers=headers,
        json={"confirmation": "I still handle this pickup and understand the responsibility."},
    )
    assert replay.status_code == 409
