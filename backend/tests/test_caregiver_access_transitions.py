import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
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


def test_documents_only_grant_cannot_read_lcr_or_conversations():
    from types import SimpleNamespace

    grant = SimpleNamespace(
        status="active",
        revoked_at=None,
        access_scope="documents_only",
        permissions=["view_documents"],
        can_manage_
…[1 chars truncated — re-run with head/grep/tail for full output]…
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
