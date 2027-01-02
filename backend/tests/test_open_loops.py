from datetime import datetime, timedelta, timezone
import hashlib
import secrets

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
import app.api.open_loops as open_loop_api
from app.api.care_continuity import _build_situation_understanding_assessment
from app.core.database import Base, get_db, SessionLocal as DefaultSessionLocal
from app.main import app
from app.models.care import Caregiver, Correction, Evidence, CareEvent
from app.models.anonymous_session import AnonymousSession
from app.models.capture_analysis import CaptureAnalysis
from app.models.ai_output_governance import AIOutputLCRProposal
from app.models.care_continuity import CareDependencyReassessment, CareStateRevision
from app.models.open_loop import OpenLoopRecord
from app.models.action import Action
from app.models.reminder import CareReminder
from app.models.time_location import Appointment
from app.core.caregiver_enums import HandoffAcceptanceStatus
from app.models.appointment_workspace import AppointmentWorkspaceRecord, AppointmentWorkspaceRevision
from app.models.caregiver_access import CaregiverResponsibilityTransfer, CaregiverAccessGrant
from app.models.privacy_delivery import HandoffRecord, HandoffRecipient, HandoffAcknowledgement
from app.models.caregiver_intelligence import CaregiverProfile, CaregiverResponsibility, CaregiverAppointmentCoverageEvent, CaregiverHandoff
from app.models.collaboration import EvidenceUpload
from app.models.open_loop_intelligence import OpenLoopIntelligence, OpenLoopIntelligenceRevision
from app.models.change import Change
from app.core.change_enums import ChangeType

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


def session(client, name):
    response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": name, "caregiver_name": "Caregiver"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    return body, {"Authorization": f"Bearer {body['access_token']}"}


def create_source_evidence(loop, text="Persisted source record for outcome verification"):
    db = TestSessionLocal()
    try:
        evidence = Evidence(
            person_id=loop["person_id"],
            type="documented_record",
            source_text=text,
            uploaded_by_caregiver_id=loop["caregiver_id"],
        )
        db.add(evidence)
        db.commit()
        db.refresh(evidence)
        return evidence.id
    finally:
        db.close()


def create_independent_corroboration(client, headers, source_id, related_id):
    response = client.post(
        f"/api/v1/care-continuity/evidence/{source_id}/relationships",
        headers=headers,
        json={
            "related_evidence_id": related_id,
            "relationship_type": "corroborates",
            "source_independence_status": "independent",
            "scope_type": "evidence_pair",
            "rationale": "Caregiver reviewed provenance and determined these are separately originated sources.",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def create_loop(client, headers, loop_type="unresolved_concern", **overrides):
    payload = {
        "loop_type": loop_type,
        "title": "Follow up on the reported change",
        "description": "Caregiver reported a change; cause remains unknown.",
        "evidence": [{"kind": "caregiver_report", "text": "Caregiver report"}],
        **overrides,
    }
    response = client.post("/api/v1/open-loops", json=payload, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()

def current_loop_version(client, headers, loop_id):
    response = client.get(f"/api/v1/open-loops/{loop_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["loop"]["version"]





@pytest.mark.parametrize(
    ("snapshot", "current_version", "expected"),
    [
        ({"related_record_version": 1}, 1, False),
        ({"related_record_version": 1}, 2, True),
        ({"related_record_version": "2"}, 2, False),
        ({"related_record_version": "not-a-version"}, 2, True),
        ({"related_record_version": None}, 2, False),
        ({}, 2, False),
        (None, 2, False),
    ],
)
def test_responsibility_transfer_related_record_version_validation_fails_closed(
    snapshot, current_version, expected,
):
    assert open_loop_api._related_record_version_is_stale(snapshot, current_version) is expected


def test_open_loop_persists_and_lists_only_within_server_issued_session():
    client = TestClient(app)
    first, first_headers = session(client, "First care recipient")
    second, second_headers = session(client, "Second care recipient")
    created = create_loop(client, first_headers)
    assert created["person_id"] == first["person"]["id"]
    assert created["caregiver_id"] == first["caregiver"]["id"]
    assert created["status"] == "open"

    listed = client.get("/api/v1/open-loops", headers=first_headers)
    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()["items"]] == [created["id"]]

    isolated = client.get("/api/v1/open-loops", headers=second_headers)
    assert isolated.status_code == 200, isolated.text
    assert isolated.json()["items"] == []
    denied = client.get(f"/api/v1/open-loops/{created['id']}", headers=second_headers)
    assert denied.status_code == 404, denied.text



def test_attention_queue_pagination_accepts_offsets_beyond_legacy_ceiling():
    client = TestClient(app)
    _, headers = session(client, "Long attention queue pagination")
    created = create_loop(client, headers, "follow_up", "Persisted responsibility beyond first pages")

    response = client.get(
        "/api/v1/open-loops/attention-queue?limit=30&offset=5001",
        headers=headers,
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["items"] == []
    assert payload["count"] == 1
    assert payload["has_more"] is False
    assert created["id"] != ""


def test_attention_queue_rejects_expired_anonymous_session():
    client = TestClient(app)
    _created, headers = session(client, "Expired attention queue session")
    token = headers["Authorization"].split(" ", 1)[1]
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    db = TestSessionLocal()
    try:
        saved_session = db.query(AnonymousSession).filter(AnonymousSession.token_hash == token_hash).one()
        saved_session.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
    finally:
        db.close()

    response = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert response.status_code == 401, response.text


def test_attention_queue_rejects_revoked_caregiver_view_permission():
    client = TestClient(app)
    created, headers = session(client, "Revoked attention queue caregiver")
    db = TestSessionLocal()
    try:
        grant = db.query(CaregiverAccessGrant).filter(
            CaregiverAccessGrant.person_id == created["person"]["id"],
            CaregiverAccessGrant.caregiver_id == created["caregiver"]["id"],
        ).one()
        grant.status = "revoked"
        grant.revoked_at = datetime.now(timezone.utc)
        db.commit()
    finally:
        db.close()

    response = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert response.status_code == 403, response.text


def test_attention_sort_orders_persisted_overdue_and_due_followups_without_changing_default_history_order():
    client = TestClient(app)
    _, headers = session(client, "Attention queue recipient")
    now = datetime.now(timezone.utc)
    later = create_loop(
        client, headers, "follow_up",
        title="Later follow-up",
        deadline_at=(now + timedelta(days=5)).isoformat(),
        deadline_source="explicit_user",
        deadline_timezone="UTC",
    )
    overdue = create_loop(
        client, headers, "follow_up",
        title="Past-due follow-up",
        deadline_at=(now - timedelta(days=1)).isoformat(),
        deadline_source="explicit_user",
        deadline_timezone="UTC",
    )
    earlier = create_loop(
        client, headers, "follow_up",
        title="Earlier follow-up",
        deadline_at=(now + timedelta(days=1)).isoformat(),
        deadline_source="explicit_user",
        deadline_timezone="UTC",
    )

    attention = client.get(
        "/api/v1/open-loops?status=open&sort=attention&limit=100",
        headers=headers,
    )
    assert attention.status_code == 200, attention.text
    attention_ids = [item["id"] for item in attention.json()["items"]]
    assert attention_ids.index(overdue["id"]) < attention_ids.index(earlier["id"])
    assert attention_ids.index(earlier["id"]) < attention_ids.index(later["id"])

    # The default endpoint remains immutable creation-order history for stable
    # offset pagination; attention sorting is opt-in for the Today queue.
    history = client.get("/api/v1/open-loops?status=open&limit=100", headers=headers)
    assert history.status_code == 200, history.text
    history_ids = [item["id"] for item in history.json()["items"]]
    assert history_ids == [later["id"], overdue["id"], earlier["id"]]


def test_concurrent_create_audit_collision_returns_the_committed_occurrence(monkeypatch):
    client = TestClient(app)
    _, headers = session(client, "Concurrent idempotency recipient")
    payload = {
        "loop_type": "awaiting_response",
        "title": "Confirm the clinic callback",
        "description": "The clinic callback is not yet confirmed.",
        "request_text": "Please confirm the callback time.",
        "recipient_label": "CI-only clinic",
        "evidence": [{"kind": "ci_fixture", "text": "Concurrent create race regression."}],
        "idempotency_key": "concurrent-create-audit-collision",
    }
    original_audit = open_loop_api._audit

    def simulate_winning_request(
        db, loop, event_type, before, evidence=None, key=None,
        actor="session_caregiver", event_context=None,
    ):
        if event_type == "created" and key == payload["idempotency_key"]:
            # Model the interleaving where another request commits the same
            # occurrence after this request's initial lookup but before audit.
            db.rollback()
            db.add(loop)
            db.flush()
            db.add(open_loop_api.OpenLoopOccurrence(
                loop_id=loop.id,
                person_id=loop.person_id,
                caregiver_id=loop.caregiver_id,
                source_type=loop.source_type,
                source_id=loop.source_id,
                source_fingerprint=loop.source_fingerprint,
                evidence=loop.evidence or [],
                idempotency_key=key,
            ))
            db.add(open_loop_api.OpenLoopEvent(
                loop_id=loop.id,
                person_id=loop.person_id,
                caregiver_id=loop.caregiver_id,
                event_type="created",
                before_state=None,
                after_state={
                    **open_loop_api._snapshot(loop),
                    **({"event_context": event_context} if event_context else {}),
                },
                evidence=evidence or [],
                idempotency_key=key,
                actor=actor,
            ))
            db.commit()
            raise HTTPException(
                status_code=409,
                detail="Idempotency key has already been used for this care record",
            )
        return original_audit(
            db, loop, event_type, before, evidence, key, actor,
            event_context=event_context,
        )

    monkeypatch.setattr(open_loop_api, "_audit", simulate_winning_request)
    response = client.post("/api/v1/open-loops", headers=headers, json=payload)
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["recurrence_detected"] is True
    assert created["id"]
    listed = client.get("/api/v1/open-loops", headers=headers)
    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()["items"]] == [created["id"]]


def test_deadline_requires_timezone_and_source():
    client = TestClient(app)
    _, headers = session(client, "Care recipient")
    no_timezone = create_payload = {
        "loop_type": "follow_up",
        "title": "Follow up",
        "description": "A recorded follow-up",
        "deadline_at": "2026-11-01T09:00:00",
        "deadline_source": "explicit_user",
    }
    response = client.post("/api/v1/open-loops", json=no_timezone, headers=headers)
    assert response.status_code == 422, response.text

    no_source = {
        "loop_type": "follow_up",
        "title": "Follow up",
        "description": "A recorded follow-up",
        "deadline_at": "2026-11-01T09:00:00Z",
    }
    response = client.post("/api/v1/open-loops", json=no_source, headers=headers)
    assert response.status_code == 422, response.text


def test_action_loop_cannot_close_until_outcome_is_verified():
    client = TestClient(app)
    _, headers = session(client, "Care recipient")
    loop = create_loop(client, headers, "pending_action")
    closure = client.post(
        f"/api/v1/open-loops/{loop['id']}/close",
        headers=headers,
        json={"expected_version": current_loop_version(client, headers, loop["id"]), "text": "Action was marked complete", "evidence": [{"kind": "action_note"}]},
    )
    assert closure.status_code == 409, closure.text

    reported = client.post(
        f"/api/v1/open-loops/{loop['id']}/outcomes",
        headers=headers,
        json={"text": "Caregiver reports intended outcome", "evidence": [{"kind": "caregiver_report"}]},
    )
    assert reported.status_code == 200, reported.text
    assert reported.json()["outcome_status"] == "outcome_reported"

    ungrounded = client.post(
        f"/api/v1/open-loops/{loop['id']}/verify-outcome",
        headers=headers,
        json={
            "text": "Outcome checked against the stated verification rule",
            "evidence": [{"kind": "supporting_record", "reference": "recorded-by-caregiver"}],
            "verification_rule": "The recorded intended outcome is corroborated by the linked source record.",
        },
    )
    assert ungrounded.status_code == 422, ungrounded.text

    _, other_headers = session(client, "Different care recipient")
    other_loop = create_loop(client, other_headers, "pending_action")
    other_source_id = create_source_evidence(other_loop, "Evidence from another care record")
    cross_person = client.post(
        f"/api/v1/open-loops/{loop['id']}/verify-outcome",
        headers=headers,
        json={
            "text": "Attempt to verify using another person's source",
            "evidence": [{"evidence_id": other_source_id, "kind": "supporting_record"}],
            "verification_rule": "The outcome must be supported by this care record.",
        },
    )
    assert cross_person.status_code == 404, cross_person.text

    source_id = create_source_evidence(loop, "Persisted first source for outcome corroboration")
    second_source_id = create_source_evidence(loop, "Persisted second source with separately reviewed provenance")
    attested = client.post(
        f"/api/v1/open-loops/{loop['id']}/verify-outcome",
        headers=headers,
        json={
            "text": "Caregiver reviewed one linked source",
            "evidence": [{"evidence_id": source_id, "kind": "supporting_record"}],
            "verification_rule": "The intended outcome must be supported by independent source records.",
        },
    )
    assert attested.status_code == 200, attested.text
    assert attested.json()["outcome_status"] == "outcome_reported"
    attestation = attested.json()["outcome_evidence"][-1]
    assert attestation["verification_basis"] == "caregiver_attestation_with_persisted_source_link"
    assert attestation["semantic_grounding_status"] == "not_automatically_verified"

    premature_close = client.post(
        f"/api/v1/open-loops/{loop['id']}/close",
        headers=headers,
        json={"expected_version": current_loop_version(client, headers, loop["id"]), "text": "Closure reviewed", "evidence": [{"kind": "closure_review"}]},
    )
    assert premature_close.status_code == 409, premature_close.text

    no_relationship = client.post(
        f"/api/v1/open-loops/{loop['id']}/corroborate-outcome",
        headers=headers,
        json={
            "text": "Attempt corroboration without a lineage assessment",
            "evidence": [{"evidence_id": source_id}, {"evidence_id": second_source_id}],
        },
    )
    assert no_relationship.status_code == 409, no_relationship.text

    relationship = create_independent_corroboration(client, headers, source_id, second_source_id)
    corroborated = client.post(
        f"/api/v1/open-loops/{loop['id']}/corroborate-outcome",
        headers=headers,
        json={
            "text": "Caregiver reviewed the two separately originated source records",
            "evidence": [{"evidence_id": source_id}, {"evidence_id": second_source_id}],
        },
    )
    assert corroborated.status_code == 200, corroborated.text
    assert corroborated.json()["outcome_status"] == "outcome_verified"
    assessment = corroborated.json()["outcome_evidence"][-1]
    assert assessment["source_relationship_id"] == relationship["id"]
    assert assessment["semantic_grounding_status"] == "not_automatically_verified"
    assert "does not automatically establish" in assessment["interpretation_limit"]

    closure = client.post(
        f"/api/v1/open-loops/{loop['id']}/close",
        headers=headers,
        json={"expected_version": current_loop_version(client, headers, loop["id"]), "text": "Closure reviewed", "evidence": [{"kind": "closure_review"}]},
    )
    assert closure.status_code == 200, closure.text
    assert closure.json()["verification"] == "verified"
    assert closure.json()["loop"]["status"] == "closed"
    db = TestSessionLocal()
    try:
        plan = db.query(OpenLoopIntelligence).filter_by(loop_id=loop["id"]).one()
        assert plan.expectations[0]["id"] == "caregiver-follow-through"
        assert plan.expectations[0]["status"] == "satisfied"
        assert set(plan.expectations[0]["evidence_ids"]) == {source_id, second_source_id}
        assert "system_default" not in plan.expectations[0]
        revisions = db.query(OpenLoopIntelligenceRevision).filter_by(
            loop_id=loop["id"]
        ).order_by(OpenLoopIntelligenceRevision.revision.asc()).all()
        assert [item.revision for item in revisions] == [1, 2]
    finally:
        db.close()


def test_open_loop_create_and_update_reject_cross_person_source_ids():
    client = TestClient(app)
    _, headers_a = session(client, "Evidence scope A")
    _, headers_b = session(client, "Evidence scope B")
    other_loop = create_loop(client, headers_b, "pending_action")
    foreign_source_id = create_source_evidence(other_loop, "Source belongs to another care record")

    created = client.post(
        "/api/v1/open-loops",
        headers=headers_a,
        json={
            "loop_type": "pending_decision",
            "title": "Decision with a foreign source",
            "description": "The source must belong to this care record.",
            "evidence": [{"evidence_id": foreign_source_id, "kind": "source_record"}],
        },
    )
    assert created.status_code == 404, created.text

    own_loop = create_loop(client, headers_a, "pending_decision")
    updated = client.patch(
        f"/api/v1/open-loops/{own_loop['id']}",
        headers=headers_a,
        json={"evidence": [{"evidence_id": foreign_source_id, "kind": "source_record"}]},
    )
    assert updated.status_code == 404, updated.text

    closed = client.post(
        f"/api/v1/open-loops/{own_loop['id']}/close",
        headers=headers_a,
        json={"expected_version": current_loop_version(client, headers_a, own_loop["id"]), "text": "Attempt closure with a foreign source", "evidence": [{"evidence_id": foreign_source_id}]},
    )
    assert closed.status_code == 404, closed.text


def test_professional_input_requires_source_evidence():
    client = TestClient(app)
    _, headers = session(client, "Care recipient")
    loop = create_loop(client, headers, "professional_input")
    response = client.post(
        f"/api/v1/open-loops/{loop['id']}/responses",
        headers=headers,
        json={"text": "A professional responded", "evidence": []},
    )
    assert response.status_code == 422, response.text


def test_professional_input_requires_existing_person_scoped_source_evidence():
    client = TestClient(app)
    person_a, headers_a = session(client, "Care recipient A")
    person_b, headers_b = session(client, "Care recipient B")
    loop_a = create_loop(client, headers_a, "professional_input", title="Confirm source-backed professional input")
    db = TestSessionLocal()
    try:
        db.add(Evidence(
            id="professional-source-evidence-a",
            person_id=person_a["person"]["id"],
            type="document",
            source_text="Synthetic CI document source; not real care information.",
            uploaded_by_caregiver_id=person_a["caregiver"]["id"],
        ))
        db.commit()
    finally:
        db.close()

    caregiver_note_only = client.post(
        f"/api/v1/open-loops/{loop_a['id']}/responses",
        headers=headers_a,
        json={"text": "Caregiver says a professional replied",
              "evidence": [{"kind": "caregiver_recorded", "text": "A professional called"}]},
    )
    assert caregiver_note_only.status_code == 422, caregiver_note_only.text

    foreign_source = client.post(
        f"/api/v1/open-loops/{loop_a['id']}/responses",
        headers=headers_a,
        json={"text": "A professional replied",
              "evidence": [{"kind": "care_record_source", "evidence_id": "evidence-from-another-person"}]},
    )
    assert foreign_source.status_code == 404, foreign_source.text

    accepted = client.post(
        f"/api/v1/open-loops/{loop_a['id']}/responses",
        headers=headers_a,
        json={"text": "The professional response is linked to an existing record",
              "evidence": [{"kind": "care_record_source", "evidence_id": "professional-source-evidence-a"}]},
    )
    assert accepted.status_code == 200, accepted.text
    closed = client.post(
        f"/api/v1/open-loops/{loop_a['id']}/close",
        headers=headers_a,
        json={"expected_version": current_loop_version(client, headers_a, loop_a["id"]), "text": "Source-backed response reviewed",
              "evidence": [{"kind": "closure_review", "text": "Reviewed against source record"}]},
    )
    assert closed.status_code == 200, closed.text

    loop_b = create_loop(client, headers_b, "professional_input", title="Foreign source must not be visible")
    denied = client.post(
        f"/api/v1/open-loops/{loop_b['id']}/responses",
        headers=headers_b,
        json={"text": "Attempt to reference another care record",
              "evidence": [{"kind": "care_record_source", "evidence_id": "professional-source-evidence-a"}]},
    )
    assert denied.status_code == 404, denied.text


def test_dependency_cycle_is_rejected_and_prerequisite_blocks_dependent():
    client = TestClient(app)
    _, headers = session(client, "Care recipient")
    prerequisite = create_loop(client, headers, "pending_action", title="Prerequisite")
    dependent = create_loop(client, headers, "pending_decision", title="Dependent")

    edge = client.post(
        f"/api/v1/open-loops/{dependent['id']}/dependencies",
        headers=headers,
        json={"prerequisite_id": prerequisite["id"], "mandatory": True},
    )
    assert edge.status_code == 200, edge.text
    assert edge.json()["blocked"] is True

    cycle = client.post(
        f"/api/v1/open-loops/{prerequisite['id']}/dependencies",
        headers=headers,
        json={"prerequisite_id": dependent["id"], "mandatory": True},
    )
    assert cycle.status_code == 409, cycle.text


def test_invalid_loop_type_is_rejected():
    client = TestClient(app)
    _, headers = session(client, "Care recipient")
    response = client.post(
        "/api/v1/open-loops",
        headers=headers,
        json={"loop_type": "invented", "title": "No", "description": "Invalid type"},
    )
    assert response.status_code == 422, response.text


def test_recurring_identical_issue_preserves_separate_occurrences():
    client = TestClient(app)
    _, headers = session(client, "Care recipient")
    first = create_loop(client, headers, "unresolved_concern")
    second = client.post(
        "/api/v1/open-loops",
        headers=headers,
        json={
            "loop_type": "unresolved_concern",
            "title": "Follow up on the reported change",
            "description": "Caregiver reported a change; cause remains unknown.",
            "evidence": [{"kind": "caregiver_report", "text": "Second report"}],
        },
    )
    assert second.status_code == 201, second.text
    body = second.json()
    assert body["id"] == first["id"]
    assert body["recurrence_detected"] is True
    occurrences = client.get(
        f"/api/v1/open-loops/{first['id']}/occurrences", headers=headers
    )
    assert occurrences.status_code == 200, occurrences.text
    assert len(occurrences.json()) == 2



def test_repeated_source_link_preserves_new_evidence_without_duplicate_responsibility():
    client = TestClient(app)
    _, headers = session(client, "Source evidence update recipient")
    payload = {
        "loop_type": "follow_up",
        "title": "Check the care update with the provider",
        "description": "The provider response still needs to be recorded.",
        "source_type": "daily_care_event",
        "source_id": "daily-event-source-001",
        "evidence": [{"kind": "caregiver_report", "text": "First saved report."}],
    }
    first = client.post("/api/v1/open-loops", headers=headers, json=payload)
    assert first.status_code == 201, first.text

    updated = client.post(
        "/api/v1/open-loops",
        headers=headers,
        json={
            **payload,
            "evidence": [
                {"kind": "caregiver_report", "text": "First saved report."},
                {"kind": "caregiver_report", "text": "Additional source detail."},
            ],
        },
    )
    assert updated.status_code == 201, updated.text
    assert updated.json()["id"] == first.json()["id"]
    assert updated.json()["evidence_updated"] is True
    assert updated.json()["version"] > first.json()["version"]

    occurrences = client.get(
        f"/api/v1/open-loops/{first.json()['id']}/occurrences",
        headers=headers,
    )
    assert occurrences.status_code == 200, occurrences.text
    assert len(occurrences.json()) == 1
    assert len(occurrences.json()[0]["evidence"]) == 2

    detail = client.get(f"/api/v1/open-loops/{first.json()['id']}", headers=headers)
    assert detail.status_code == 200, detail.text
    assert any(
        item.get("text") == "Additional source detail."
        for item in detail.json()["loop"]["evidence"]
    )


def test_similar_followups_with_different_explicit_deadlines_remain_distinct():
    client = TestClient(app)
    _, headers = session(client, "Distinct responsibility recipient")
    now = datetime.now(timezone.utc)
    first_due = (now + timedelta(days=1)).isoformat()
    second_due = (now + timedelta(days=7)).isoformat()

    no_deadline = create_loop(client, headers, "follow_up")
    first_deadline = create_loop(
        client, headers, "follow_up",
        deadline_at=first_due,
        deadline_source="explicit_user",
        deadline_timezone="UTC",
    )
    second_deadline = create_loop(
        client, headers, "follow_up",
        deadline_at=second_due,
        deadline_source="explicit_user",
        deadline_timezone="UTC",
    )

    assert len({no_deadline["id"], first_deadline["id"], second_deadline["id"]}) == 3
    assert first_deadline["deadline_at"] != second_deadline["deadline_at"]

    repeated_first_deadline = create_loop(
        client, headers, "follow_up",
        deadline_at=first_due,
        deadline_source="explicit_user",
        deadline_timezone="UTC",
    )
    assert repeated_first_deadline["id"] == first_deadline["id"]
    assert repeated_first_deadline["recurrence_detected"] is True


def test_reused_idempotency_key_cannot_commit_a_second_mutation():
    client = TestClient(app)
    _, headers = session(client, "Idempotency recipient")
    payload = {
        "loop_type": "pending_decision",
        "title": "Confirm the appointment plan",
        "description": "The appointment plan still needs confirmation.",
        "idempotency_key": "same-request-key",
    }
    first = client.post("/api/v1/open-loops", headers=headers, json=payload)
    assert first.status_code == 201, first.text

    retry = client.post("/api/v1/open-loops", headers=headers, json=payload)
    assert retry.status_code == 201, retry.text
    assert retry.json()["id"] == first.json()["id"]

    listed = client.get("/api/v1/open-loops", headers=headers)
    assert listed.status_code == 200, listed.text
    assert len(listed.json()["items"]) == 1

def test_overdue_filter_is_applied_before_pagination_and_reports_total():
    client = TestClient(app)
    _, headers = session(client, "Deadline recipient")
    now = datetime.now(timezone.utc)
    create_loop(
        client, headers, "follow_up", title="Future follow-up",
        deadline_at=(now + timedelta(days=2)).isoformat(),
        deadline_source="explicit_user",
    )
    overdue_loop = create_loop(
        client, headers, "follow_up", title="Past follow-up",
        deadline_at=(now - timedelta(days=2)).isoformat(),
        deadline_source="explicit_user",
    )

    response = client.get(
        "/api/v1/open-loops?overdue=true&limit=1", headers=headers
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["count"] == 1
    assert [item["id"] for item in body["items"]] == [overdue_loop["id"]]
    assert body["items"][0]["overdue"] is True

def test_system_reassessment_audits_deadlines_without_infering_completion():
    client = TestClient(app)
    _, headers = session(client, "System follow-up recipient")
    now = datetime.now(timezone.utc)
    overdue = create_loop(
        client, headers, "follow_up", title="Check the outstanding clinic result",
        deadline_at=(now - timedelta(days=1)).isoformat(),
        deadline_source="explicit_user",
    )
    due_soon = create_loop(
        client, headers, "follow_up", title="Prepare the upcoming appointment handoff",
        deadline_at=(now + timedelta(hours=12)).isoformat(),
        deadline_source="explicit_user",
    )

    reassessed = client.post("/api/v1/open-loops/reassess", headers=headers)
    assert reassessed.status_code == 200, reassessed.text
    assert reassessed.json()["audited_count"] >= 2

    due_soon_current = client.get(f"/api/v1/open-loops/{due_soon['id']}", headers=headers)
    assert due_soon_current.status_code == 200, due_soon_current.text
    assert due_soon_current.json()["loop"]["priority"] == "high"
    assert "within 24 hours" in " ".join(due_soon_current.json()["loop"]["priority_reasons"])
    due_soon_history = client.get(
        f"/api/v1/open-loops/{due_soon['id']}/history", headers=headers
    )
    assert due_soon_history.status_code == 200, due_soon_history.text
    assert any(
        item.get("deadline_within_24_hours") is True
        and item.get("completion_inferred") is False
        for event in due_soon_history.json()
        if event["event_type"] == "reassessed"
        for item in (event.get("evidence") or [])
    )

    current = client.get(f"/api/v1/open-loops/{overdue['id']}", headers=headers)
    assert current.status_code == 200, current.text
    assert current.json()["loop"]["status"] == "open"
    assert current.json()["loop"]["priority"] == "high"
    assert current.json()["loop"]["closure_result"] is None

    history = client.get(f"/api/v1/open-loops/{overdue['id']}/history", headers=headers)
    assert history.status_code == 200, history.text
    reassessment_events = [
        event for event in history.json()
        if event["event_type"] == "reassessed"
    ]
    assert reassessment_events
    assert any(
        item.get("deadline_passed") is True
        and item.get("completion_inferred") is False
        for event in reassessment_events
        for item in (event.get("evidence") or [])
    )


def test_dependent_unblocks_only_after_verified_prerequisite_closure():
    client = TestClient(app)
    _, headers = session(client, "Dependency recipient")
    prerequisite = create_loop(client, headers, "pending_action", title="Complete prerequisite")
    source_id = create_source_evidence(prerequisite, "First persisted source for prerequisite outcome")
    second_source_id = create_source_evidence(prerequisite, "Second separately originated source for prerequisite outcome")
    dependent = create_loop(client, headers, "pending_decision", title="Continue dependent work")

    edge = client.post(
        f"/api/v1/open-loops/{dependent['id']}/dependencies",
        headers=headers,
        json={"prerequisite_id": prerequisite["id"], "mandatory": True},
    )
    assert edge.status_code == 200, edge.text
    assert edge.json()["blocked"] is True

    reported = client.post(
        f"/api/v1/open-loops/{prerequisite['id']}/outcomes",
        headers=headers,
        json={"text": "The prerequisite outcome was reported", "evidence": [{"kind": "caregiver_report"}]},
    )
    assert reported.status_code == 200, reported.text
    attested = client.post(
        f"/api/v1/open-loops/{prerequisite['id']}/verify-outcome",
        headers=headers,
        json={
            "text": "The prerequisite outcome was reviewed by the caregiver",
            "evidence": [{"evidence_id": source_id, "kind": "supporting_record"}],
            "verification_rule": "The recorded outcome is supported by independent source records.",
        },
    )
    assert attested.status_code == 200, attested.text
    assert attested.json()["outcome_status"] == "outcome_reported"
    create_independent_corroboration(client, headers, source_id, second_source_id)
    verified = client.post(
        f"/api/v1/open-loops/{prerequisite['id']}/corroborate-outcome",
        headers=headers,
        json={
            "text": "Two separately originated source records were reviewed",
            "evidence": [{"evidence_id": source_id}, {"evidence_id": second_source_id}],
        },
    )
    assert verified.status_code == 200, verified.text
    closed = client.post(
        f"/api/v1/open-loops/{prerequisite['id']}/close",
        headers=headers,
        json={"expected_version": current_loop_version(client, headers, prerequisite["id"]), "text": "Prerequisite closure reviewed", "evidence": [{"kind": "closure_review"}]},
    )
    assert closed.status_code == 200, closed.text

    refreshed = client.get(f"/api/v1/open-loops/{dependent['id']}", headers=headers)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["loop"]["status"] == "open"
    history = refreshed.json()["history"]
    assert any(item["event_type"] == "dependency_unblocked" for item in history)

def test_contradiction_closure_uses_persisted_reconciliation_not_magic_words():
    client = TestClient(app)
    _, headers = session(client, "Contradiction recipient")
    loop = create_loop(client, headers, "contradiction", title="Two conflicting reports")
    source_id = create_source_evidence(loop, "Persisted source comparison for contradiction")

    premature = client.post(
        f"/api/v1/open-loops/{loop['id']}/close",
        headers=headers,
        json={"expected_version": current_loop_version(client, headers, loop["id"]), "text": "Reviewed", "evidence": [{"kind": "closure_review"}]},
    )
    assert premature.status_code == 409, premature.text

    ungrounded_reconciliation = client.post(
        f"/api/v1/open-loops/{loop['id']}/reconcile",
        headers=headers,
        json={
            "text": "The two reports refer to different dates; neither is discarded.",
            "evidence": [{"kind": "source_comparison"}],
        },
    )
    assert ungrounded_reconciliation.status_code == 422, ungrounded_reconciliation.text

    reconciled = client.post(
        f"/api/v1/open-loops/{loop['id']}/reconcile",
        headers=headers,
        json={
            "text": "The two reports refer to different dates; neither is discarded.",
            "evidence": [{"evidence_id": source_id, "kind": "source_comparison"}],
        },
    )
    assert reconciled.status_code == 200, reconciled.text
    reconciliation_record = reconciled.json()["outcome_evidence"][-1]
    assert reconciliation_record["semantic_grounding_status"] == "not_automatically_verified"
    assert "do not automatically establish semantic entailment" in reconciliation_record["interpretation_limit"]

    assert reconciled.json()["outcome_status"] == "outcome_reported"
    second_source_id = create_source_evidence(loop, "Independent second source for contradiction review")
    blocked_close = client.post(
        f"/api/v1/open-loops/{loop['id']}/close",
        headers=headers,
        json={"expected_version": current_loop_version(client, headers, loop["id"]), "text": "Reconciliation alone is not corroboration", "evidence": [{"kind": "closure_review"}]},
    )
    assert blocked_close.status_code == 409, blocked_close.text
    create_independent_corroboration(client, headers, source_id, second_source_id)
    corroborated = client.post(
        f"/api/v1/open-loops/{loop['id']}/corroborate-outcome",
        headers=headers,
        json={
            "text": "Independent source lineage reviewed for the reconciled claim",
            "evidence": [{"evidence_id": source_id}, {"evidence_id": second_source_id}],
            "verification_rule": "The reconciled outcome must be supported by independently originated records.",
        },
    )
    assert corroborated.status_code == 200, corroborated.text
    closed = client.post(
        f"/api/v1/open-loops/{loop['id']}/close",
        headers=headers,
        json={"expected_version": current_loop_version(client, headers, loop["id"]), "text": "The record was reviewed against the corroborated reconciliation.", "evidence": [{"kind": "closure_review"}]},
    )
    assert closed.status_code == 200, closed.text
    assert closed.json()["loop"]["status"] == "closed"



def test_situation_assessment_preserves_saved_deferral_and_review_context_per_person():
    client = TestClient(app)
    first, first_headers = session(client, "Deferred assessment recipient")
    second, second_headers = session(client, "Separate assessment recipient")
    review_at = "2026-11-05T10:00:00+00:00"
    deferred = create_loop(
        client,
        first_headers,
        "follow_up",
        title="Wait for the recorded appointment",
        deferred_reason="The family recorded that this follow-up is deferred until the appointment.",
        review_at=review_at,
        request_text="Ask the clinic to confirm the appointment time.",
        verification_rule="The appointment time is confirmed in a saved clinic message.",
    )

    with TestSessionLocal() as db:
        first_assessment = _build_situation_understanding_assessment(db, first["person"]["id"])
        second_assessment = _build_situation_understanding_assessment(db, second["person"]["id"])

    saved = next(
        item for item in first_assessment["open_loops"]["items"]
        if item["id"] == deferred["id"] and item["source"] == "open_loop_records"
    )
    assert saved["deferred_reason"] == "The family recorded that this follow-up is deferred until the appointment."
    assert saved["review_at"].startswith("2026-11-05T10:00:00")
    assert saved["request_text"] == "Ask the clinic to confirm the appointment time."
    assert saved["verification_rule"] == "The appointment time is confirmed in a saved clinic message."
    assert saved["priority"] == deferred["priority"]
    assert saved["priority_reasons"] == deferred["priority_reasons"]
    assert all(item["id"] != deferred["id"] for item in second_assessment["open_loops"]["items"])


def test_deferred_follow_up_reopens_from_persisted_review_time_after_restart():
    client = TestClient(app)
    _, headers = session(client, "Deferred recovery recipient")
    loop = create_loop(
        client,
        headers,
        loop_type="follow_up",
        deadline_at=(datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
        deadline_source="explicit_user",
    )
    review_at = datetime.now(timezone.utc) + timedelta(days=4)
    deferred = client.patch(
        f"/api/v1/open-loops/{loop['id']}",
        headers=headers,
        json={
            "status": "deferred",
            "expected_version": loop["version"],
            "deferred_reason": "Waiting for the clinic to return the call.",
            "review_at": review_at.isoformat(),
        },
    )
    assert deferred.status_code == 200, deferred.text
    assert deferred.json()["status"] == "deferred"

    db = TestSessionLocal()
    try:
        # Simulate a process being down until after the persisted deadline.
        recovered = open_loop_api._reopen_due_deferred_loops(
            db, datetime.now(timezone.utc) + timedelta(days=3)
        )
        db.commit()
        row = db.query(open_loop_api.OpenLoopRecord).filter_by(id=loop["id"]).one()
        assert recovered == 1
        assert row.status == "open"
        assert row.review_at is None
        assert row.deferred_reason == "Waiting for the clinic to return the call."
        assert row.priority == "high"
        assert "Persisted deadline has passed" in row.priority_reasons
        event = db.query(open_loop_api.OpenLoopEvent).filter_by(
            loop_id=loop["id"], event_type="deferred_review_due"
        ).one()
        assert event.actor == "solenos_reconciliation"
        assert event.before_state["status"] == "deferred"
        assert event.after_state["status"] == "open"
        assert event.evidence[0]["completion_inferred"] is False
        assert event.evidence[0]["deadline_due"] is True
    finally:
        db.close()


def test_follow_up_callback_promise_remains_waiting_and_unverified():
    client = TestClient(app)
    _, headers = session(client, "Callback follow-up recipient")
    loop = create_loop(client, headers, "follow_up", title="Arrange specialist appointment")

    payload = {
        "text": "Sarah reports the clinic said someone would call her back. No callback has yet been reported.",
        "response_outcome": "callback_promised",
        "evidence": [{"kind": "caregiver_recorded", "text": "Sarah's report; not independent clinic evidence."}],
        "idempotency_key": "clinic-callback-promised-once",
    }
    response = client.post(
        f"/api/v1/open-loops/{loop['id']}/responses",
        headers=headers,
        json=payload,
    )
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved["id"] == loop["id"]
    assert saved["status"] == "waiting"
    assert saved["outcome_status"] == "outcome_unknown"
    assert len(saved["response_evidence"]) == 1
    event = saved["response_evidence"][0]
    assert event["response_outcome"] == "callback_promised"
    assert event["reported_by"] == "session_caregiver"
    assert event["independently_verified"] is False

    replay = client.post(
        f"/api/v1/open-loops/{loop['id']}/responses",
        headers=headers,
        json=payload,
    )
    assert replay.status_code == 200, replay.text
    assert len(replay.json()["response_evidence"]) == 1


def test_open_filter_includes_waiting_callback_promises_as_unresolved():
    client = TestClient(app)
    _, headers = session(client, "Open unresolved follow-up filter recipient")
    ordinary = create_loop(
        client, headers, "follow_up",
        title="Confirm specialist appointment",
    )
    waiting = create_loop(
        client, headers, "follow_up",
        title="Wait for clinic callback",
    )
    callback = client.post(
        f"/api/v1/open-loops/{waiting['id']}/responses",
        headers=headers,
        json={
            "text": "Caregiver reports that the clinic promised a callback; no appointment is confirmed.",
            "response_outcome": "callback_promised",
            "idempotency_key": "open-filter-callback-promise",
        },
    )
    assert callback.status_code == 200, callback.text
    assert callback.json()["status"] == "waiting"

    unresolved = client.get("/api/v1/open-loops?status=open&limit=100", headers=headers)
    assert unresolved.status_code == 200, unresolved.text
    unresolved_ids = {item["id"] for item in unresolved.json()["items"]}
    assert ordinary["id"] in unresolved_ids
    assert waiting["id"] in unresolved_ids, "a promised callback remains an unresolved commitment"

    waiting_only = client.get("/api/v1/open-loops?status=waiting&limit=100", headers=headers)
    assert waiting_only.status_code == 200, waiting_only.text
    assert {item["id"] for item in waiting_only.json()["items"]} == {waiting["id"]}


def test_follow_up_rejects_unknown_response_outcome():
    client = TestClient(app)
    _, headers = session(client, "Invalid callback outcome recipient")
    loop = create_loop(client, headers, "follow_up")
    response = client.post(
        f"/api/v1/open-loops/{loop['id']}/responses",
        headers=headers,
        json={"text": "A clinic response was reported.", "response_outcome": "appointment_booked"},
    )
    assert response.status_code == 422, response.text

def test_open_loop_offset_pagination_returns_stable_complete_pages():
    client = TestClient(app)
    _, headers = session(client, "Paginated follow-up recipient")
    created = [
        create_loop(
            client,
            headers,
            loop_type="follow_up",
            title=f"Follow-up page {index}",
            description=f"Persisted follow-up record {index}",
        )
        for index in range(3)
    ]

    first = client.get("/api/v1/open-loops?limit=2&offset=0", headers=headers)
    # A mutable deadline/status/update timestamp must not move an existing
    # row across the page boundary while the caregiver loads the next page.
    changed_between_pages = client.patch(
        f"/api/v1/open-loops/{created[0]['id']}",
        headers=headers,
        json={
            "description": "Edited while the next page is loading",
            "idempotency_key": "pagination-update-between-pages",
        },
    )
    assert changed_between_pages.status_code == 200, changed_between_pages.text
    second = client.get("/api/v1/open-loops?limit=2&offset=2", headers=headers)
    repeated_first = client.get("/api/v1/open-loops?limit=2&offset=0", headers=headers)

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert repeated_first.status_code == 200, repeated_first.text
    first_body = first.json()
    second_body = second.json()
    assert first_body["count"] == 3
    assert second_body["count"] == 3
    assert len(first_body["items"]) == 2
    assert len(second_body["items"]) == 1
    first_ids = [item["id"] for item in first_body["items"]]
    second_ids = [item["id"] for item in second_body["items"]]
    assert first_ids == [item["id"] for item in repeated_first.json()["items"]]
    assert len(set(first_ids + second_ids)) == 3
    assert set(first_ids + second_ids) == {item["id"] for item in created}

def test_open_loop_event_and_occurrence_history_support_offset_pagination():
    client = TestClient(app)
    _, headers = session(client, "Paginated follow-up history recipient")
    loop = create_loop(client, headers, loop_type="follow_up")

    for index in range(2):
        updated = client.patch(
            f"/api/v1/open-loops/{loop['id']}",
            headers=headers,
            json={
                "description": f"Updated follow-up history entry {index}",
                "idempotency_key": f"history-page-update-{index}",
            },
        )
        assert updated.status_code == 200, updated.text

    db = TestSessionLocal()
    try:
        for index in range(3):
            db.add(open_loop_api.OpenLoopOccurrence(
                loop_id=loop["id"],
                person_id=loop["person_id"],
                caregiver_id=loop["caregiver_id"],
                source_type="daily_care_entry",
                source_id=f"history-page-source-{index}",
                source_fingerprint=f"{index + 1:064x}",
                evidence=[],
                idempotency_key=f"history-page-occurrence-{index}",
                occurred_at=datetime(2026, 11, 20, 10 + index, tzinfo=timezone.utc),
            ))
        db.commit()
    finally:
        db.close()

    history_first = client.get(
        f"/api/v1/open-loops/{loop['id']}/history?limit=2&offset=0",
        headers=headers,
    )
    history_second = client.get(
        f"/api/v1/open-loops/{loop['id']}/history?limit=2&offset=2",
        headers=headers,
    )
    occurrence_first = client.get(
        f"/api/v1/open-loops/{loop['id']}/occurrences?limit=2&offset=0",
        headers=headers,
    )
    occurrence_second = client.get(
        f"/api/v1/open-loops/{loop['id']}/occurrences?limit=2&offset=2",
        headers=headers,
    )

    for response in (history_first, history_second, occurrence_first, occurrence_second):
        assert response.status_code == 200, response.text
    history_ids = [row["id"] for row in history_first.json() + history_second.json()]
    occurrence_ids = [row["id"] for row in occurrence_first.json() + occurrence_second.json()]
    assert len(history_ids) == 3
    assert len(set(history_ids)) == 3
    assert len(occurrence_ids) == 4
    assert len(set(occurrence_ids)) == 4



def test_persisted_change_can_be_linked_to_person_scoped_follow_up():
    client = TestClient(app)
    first, first_headers = session(client, "Change follow-up recipient")
    second, second_headers = session(client, "Unrelated care recipient")
    db = TestSessionLocal()
    try:
        change = Change(
            person_id=first["person"]["id"],
            subject_type="sleep",
            subject_id=first["person"]["id"],
            change_type=ChangeType.EMERGENCE,
            evidence_ids=[],
            explanation="Persisted change source for follow-up isolation.",
            attention_candidate=True,
            follow_up_candidate=True,
        )
        db.add(change)
        db.commit()
        db.refresh(change)
        change_id = change.id
    finally:
        db.close()

    created = client.post(
        "/api/v1/open-loops",
        headers=first_headers,
        json={
            "loop_type": "follow_up",
            "title": "Review the saved change",
            "description": "A persisted change needs a caregiver follow-up.",
            "source_type": "persisted_change",
            "source_id": change_id,
            "evidence": [],
            "uncertainty": "unknown",
            "idempotency_key": "persisted-change-follow-up",
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["source_type"] == "persisted_change"
    assert body["source_id"] == change_id

    missing_source = client.post(
        "/api/v1/open-loops",
        headers=first_headers,
        json={
            "loop_type": "follow_up",
            "title": "Missing persisted source",
            "description": "A persisted change follow-up must identify its source.",
            "source_type": "persisted_change",
            "evidence": [],
            "uncertainty": "unknown",
        },
    )
    assert missing_source.status_code == 422, missing_source.text

    foreign_link = client.post(
        "/api/v1/open-loops",
        headers=second_headers,
        json={
            "loop_type": "follow_up",
            "title": "Try to link another person's change",
            "description": "This must not cross care-record boundaries.",
            "source_type": "persisted_change",
            "source_id": change_id,
            "evidence": [],
            "uncertainty": "unknown",
        },
    )
    assert foreign_link.status_code == 404, foreign_link.text

    listed = client.get("/api/v1/open-loops?limit=100", headers=first_headers)
    assert listed.status_code == 200, listed.text
    linked = next(item for item in listed.json()["items"] if item["id"] == body["id"])
    assert linked["source_type"] == "persisted_change"
    assert linked["source_id"] == change_id

    with TestSessionLocal() as db:
        persisted_change = db.query(Change).filter(Change.id == change_id).one()
        persisted_change.is_active = False
        db.commit()
    inactive_link = client.post(
        "/api/v1/open-loops",
        headers=first_headers,
        json={
            "loop_type": "follow_up",
            "title": "Link an inactive change",
            "description": "Inactive change references must not create new follow-ups.",
            "source_type": "persisted_change",
            "source_id": change_id,
            "evidence": [],
            "uncertainty": "unknown",
            "idempotency_key": "inactive-persisted-change-follow-up",
        },
    )
    assert inactive_link.status_code == 404, inactive_link.text

    isolated = client.get("/api/v1/open-loops?limit=100", headers=second_headers)
    assert isolated.status_code == 200, isolated.text
    assert isolated.json()["items"] == []


def test_action_idempotency_key_rejects_changed_payload_and_replays_identical_payload():
    client = TestClient(app)
    _, headers = session(client, "Care recipient")
    loop = create_loop(client, headers, "pending_action")
    key = "action-key-payload-integrity"
    first_payload = {
        "text": "Caregiver recorded a completed call",
        "evidence": [{"kind": "caregiver_report", "text": "Call completed"}],
        "idempotency_key": key,
    }
    first = client.post(f"/api/v1/open-loops/{loop['id']}/actions", headers=headers, json=first_payload)
    retry = client.post(f"/api/v1/open-loops/{loop['id']}/actions", headers=headers, json=first_payload)
    assert first.status_code == 200, first.text
    assert retry.status_code == 200, retry.text
    assert len(retry.json()["action_evidence"]) == 1

    changed_payload = {
        "text": "Different action must not be accepted as a retry",
        "evidence": [{"kind": "caregiver_report", "text": "Different action"}],
        "idempotency_key": key,
    }
    conflict = client.post(f"/api/v1/open-loops/{loop['id']}/actions", headers=headers, json=changed_payload)
    assert conflict.status_code == 409, conflict.text
    current = client.get(f"/api/v1/open-loops/{loop['id']}", headers=headers)
    assert current.status_code == 200, current.text
    actions = current.json()["loop"]["action_evidence"]
    assert len(actions) == 1
    assert actions[0]["text"] == first_payload["text"]



def test_response_outcome_and_update_retries_reject_changed_payloads():
    client = TestClient(app)
    _, headers = session(client, "Care recipient")

    response_loop = create_loop(client, headers, "awaiting_response")
    response_key = "response-key-payload-integrity"
    response_payload = {
        "text": "The clinic confirmed the callback time.",
        "evidence": [{"kind": "caregiver_report", "text": "Clinic called back."}],
        "idempotency_key": response_key,
    }
    first_response = client.post(
        f"/api/v1/open-loops/{response_loop['id']}/responses",
        headers=headers,
        json=response_payload,
    )
    same_response = client.post(
        f"/api/v1/open-loops/{response_loop['id']}/responses",
        headers=headers,
        json=response_payload,
    )
    changed_response = client.post(
        f"/api/v1/open-loops/{response_loop['id']}/responses",
        headers=headers,
        json={**response_payload, "text": "A different callback was reported."},
    )
    assert first_response.status_code == 200, first_response.text
    assert same_response.status_code == 200, same_response.text
    assert len(same_response.json()["response_evidence"]) == 1
    assert changed_response.status_code == 409, changed_response.text

    outcome_loop = create_loop(client, headers, "pending_action")
    outcome_key = "outcome-key-payload-integrity"
    outcome_payload = {
        "text": "Caregiver reported the action was completed.",
        "evidence": [{"kind": "caregiver_report", "text": "The visit took place."}],
        "idempotency_key": outcome_key,
    }
    first_outcome = client.post(
        f"/api/v1/open-loops/{outcome_loop['id']}/outcomes",
        headers=headers,
        json=outcome_payload,
    )
    same_outcome = client.post(
        f"/api/v1/open-loops/{outcome_loop['id']}/outcomes",
        headers=headers,
        json=outcome_payload,
    )
    changed_outcome = client.post(
        f"/api/v1/open-loops/{outcome_loop['id']}/outcomes",
        headers=headers,
        json={**outcome_payload, "evidence": [{"kind": "caregiver_report", "text": "A different event."}]},
    )
    assert first_outcome.status_code == 200, first_outcome.text
    assert same_outcome.status_code == 200, same_outcome.text
    assert len(same_outcome.json()["outcome_evidence"]) == 1
    assert changed_outcome.status_code == 409, changed_outcome.text

    update_loop_record = create_loop(client, headers, "pending_action")
    update_key = "update-key-payload-integrity"
    first_update = client.patch(
        f"/api/v1/open-loops/{update_loop_record['id']}",
        headers=headers,
        json={"title": "Updated title", "idempotency_key": update_key},
    )
    same_update = client.patch(
        f"/api/v1/open-loops/{update_loop_record['id']}",
        headers=headers,
        json={"title": "Updated title", "idempotency_key": update_key},
    )
    changed_update = client.patch(
        f"/api/v1/open-loops/{update_loop_record['id']}",
        headers=headers,
        json={"title": "A different title", "idempotency_key": update_key},
    )
    assert first_update.status_code == 200, first_update.text
    assert same_update.status_code == 200, same_update.text
    assert changed_update.status_code == 409, changed_update.text



def test_cancellation_of_correction_invalidated_responsibility_clears_review_and_keeps_dependents_blocked():
    client = TestClient(app)
    session_body, headers = session(client, "Correction-invalidated cancellation")
    prerequisite = create_loop(client, headers, "follow_up")
    dependent = create_loop(client, headers, "follow_up")
    linked = client.post(
        f"/api/v1/open-loops/{dependent['id']}/dependencies",
        headers=headers,
        json={"prerequisite_id": prerequisite["id"], "mandatory": True},
    )
    assert linked.status_code == 200, linked.text
    assert linked.json()["blocked"] is True

    db = TestSessionLocal()
    try:
        correction = Correction(
            id="correction-cancel-invalidated-loop",
            person_id=session_body["person"]["id"],
            target_type="care_event",
            target_id="event-cancel-invalidated-loop",
            original_text="Original source",
            corrected_text="Corrected source",
            reason="Caregiver correction",
            caregiver_id=session_body["caregiver"]["id"],
            processing_status="completed",
            processing_attempts=1,
        )
        loop = db.query(OpenLoopRecord).filter_by(id=prerequisite["id"]).one()
        loop.dependency_review_required = True
        db.add(correction)
        db.flush()
        db.add_all([
            CareStateRevision(
                person_id=session_body["person"]["id"],
                target_type="care_events",
                target_id="event-cancel-invalidated-loop",
                revision_number=1,
                change_kind="created",
            ),
            CareStateRevision(
                person_id=session_body["person"]["id"],
                target_type="care_events",
                target_id="event-cancel-invalidated-loop",
                revision_number=2,
                change_kind="corrected",
            ),
        ])
        db.add(CareDependencyReassessment(
            id="reassessment-cancel-invalidated-loop",
            person_id=session_body["person"]["id"],
            correction_id=correction.id,
            changed_record_type="care_event",
            changed_record_id="event-cancel-invalidated-loop",
            dependent_type="open_loop_record",
            dependent_id=prerequisite["id"],
            consumer_kind="open_loop",
            dependency_path=[
                {"record_type": "care_event", "record_id": "event-cancel-invalidated-loop"},
                {"record_type": "open_loop_record", "record_id": prerequisite["id"]},
            ],
            prerequisite_revision_vector=[{
                "record_type": "care_event",
                "record_id": "event-cancel-invalidated-loop",
                "revision_table": "care_events",
                "revision_number": 1,
                "revision_status": "known",
            }],
            outcome_status="review_required",
            reason_code="prerequisite_corrected",
        ))
        db.commit()
    finally:
        db.close()

    cancelled = client.post(
        f"/api/v1/open-loops/{prerequisite['id']}/cancel",
        headers=headers,
        json={
            "text": "The corrected care information confirms this follow-up is no longer needed.",
            "evidence": [],
            "expected_version": current_loop_version(client, headers, prerequisite["id"]),
        },
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["loop"]["status"] == "cancelled"
    assert cancelled.json()["loop"]["dependency_review_required"] is False
    reopened = client.post(
        f"/api/v1/open-loops/{prerequisite['id']}/reopen",
        headers=headers,
        json={
            "text": "Try the same responsibility again.",
            "evidence": [],
            "expected_version": current_loop_version(client, headers, prerequisite["id"]),
        },
    )
    assert reopened.status_code == 409, reopened.text
    assert "Create a new responsibility" in reopened.json()["detail"]

    db = TestSessionLocal()
    try:
        review = db.query(CareDependencyReassessment).filter_by(
            person_id=session_body["person"]["id"],
            dependent_type="open_loop_record",
            dependent_id=prerequisite["id"],
            outcome_status="reviewed_rejected",
        ).one()
        cancel_event = db.query(open_loop_api.OpenLoopEvent).filter_by(
            loop_id=prerequisite["id"],
            event_type="cancelled",
        ).one()
        assert cancel_event.after_state["event_context"]["dependency_review_cleared"] is True
        assert review.supersedes_id == "reassessment-cancel-invalidated-loop"
        assert review.prerequisite_revision_vector[0]["revision_number"] == 2
        remaining_dependent = db.query(OpenLoopRecord).filter_by(id=dependent["id"]).one()
        assert remaining_dependent.status == "blocked"
        assert remaining_dependent.dependency_blocked is True
    finally:
        db.close()

    open_items = client.get("/api/v1/open-loops", headers=headers, params={"status": "open"})
    assert open_items.status_code == 200, open_items.text
    assert prerequisite["id"] not in {item["id"] for item in open_items.json()["items"]}


def test_closure_retry_rejects_changed_closure_note():
    client = TestClient(app)
    _, headers = session(client, "Care recipient")
    loop = create_loop(client, headers, "awaiting_response")

    response = client.post(
        f"/api/v1/open-loops/{loop['id']}/responses",
        headers=headers,
        json={
            "text": "The clinic returned the call.",
            "evidence": [{"kind": "caregiver_report", "text": "The clinic returned the call."}],
        },
    )
    assert response.status_code == 200, response.text

    close_payload = {
        "text": "Caregiver confirmed the follow-up was completed.",
        "evidence": [{"kind": "caregiver_report", "text": "The follow-up was completed."}],
        "idempotency_key": "closure-note-payload-integrity",
    }
    first = client.post(
        f"/api/v1/open-loops/{loop['id']}/close",
        headers=headers,
        json={**close_payload, "expected_version": current_loop_version(client, headers, loop["id"])},
    )
    retry = client.post(
        f"/api/v1/open-loops/{loop['id']}/close",
        headers=headers,
        json={**close_payload, "expected_version": current_loop_version(client, headers, loop["id"])},
    )
    changed = client.post(
        f"/api/v1/open-loops/{loop['id']}/close",
        headers=headers,
        json={"expected_version": current_loop_version(client, headers, loop["id"]), **close_payload, "text": "A different closure note."},
    )

    assert first.status_code == 200, first.text
    assert first.json()["accepted"] is True
    assert retry.status_code == 200, retry.text
    assert retry.json()["accepted"] is True
    assert changed.status_code == 409, changed.text


def test_all_remaining_open_loop_retries_reject_changed_mutation_payloads():
    client = TestClient(app)
    _, headers = session(client, "Remaining retry recipient")

    cancelled_loop = create_loop(client, headers, "follow_up")
    cancel_payload = {
        "text": "The family chose not to continue this follow-up.",
        "evidence": [],
        "idempotency_key": "cancel-payload-integrity",
    }
    first_cancel = client.post(
        f"/api/v1/open-loops/{cancelled_loop['id']}/cancel",
        headers=headers,
        json={**cancel_payload, "expected_version": current_loop_version(client, headers, cancelled_loop["id"])},
    )
    same_cancel = client.post(
        f"/api/v1/open-loops/{cancelled_loop['id']}/cancel",
        headers=headers,
        json={**cancel_payload, "expected_version": current_loop_version(client, headers, cancelled_loop["id"])},
    )
    changed_cancel = client.post(
        f"/api/v1/open-loops/{cancelled_loop['id']}/cancel",
        headers=headers,
        json={"expected_version": current_loop_version(client, headers, cancelled_loop["id"]), **cancel_payload, "text": "A different cancellation reason."},
    )
    assert first_cancel.status_code == 200, first_cancel.text
    assert same_cancel.status_code == 200, same_cancel.text
    assert changed_cancel.status_code == 409, changed_cancel.text

    reopen_payload = {
        "text": "The family wants to reopen this follow-up.",
        "evidence": [],
        "idempotency_key": "reopen-payload-integrity",
    }
    first_reopen = client.post(
        f"/api/v1/open-loops/{cancelled_loop['id']}/reopen",
        headers=headers,
        json={**reopen_payload, "expected_version": current_loop_version(client, headers, cancelled_loop["id"])},
    )
    same_reopen = client.post(
        f"/api/v1/open-loops/{cancelled_loop['id']}/reopen",
        headers=headers,
        json={**reopen_payload, "expected_version": current_loop_version(client, headers, cancelled_loop["id"])},
    )
    changed_reopen = client.post(
        f"/api/v1/open-loops/{cancelled_loop['id']}/reopen",
        headers=headers,
        json={"expected_version": current_loop_version(client, headers, cancelled_loop["id"]), **reopen_payload, "text": "A different reason for reopening."},
    )
    assert first_reopen.status_code == 200, first_reopen.text
    assert same_reopen.status_code == 200, same_reopen.text
    assert changed_reopen.status_code == 409, changed_reopen.text

    contradiction = create_loop(client, headers, "contradiction")
    contradiction_source = create_source_evidence(contradiction)
    reconciliation_payload = {
        "text": "The reports describe different dates; neither account is discarded.",
        "evidence": [{"evidence_id": contradiction_source, "kind": "source_comparison"}],
        "idempotency_key": "reconciliation-payload-integrity",
    }
    first_reconciliation = client.post(
        f"/api/v1/open-loops/{contradiction['id']}/reconcile",
        headers=headers,
        json=reconciliation_payload,
    )
    same_reconciliation = client.post(
        f"/api/v1/open-loops/{contradiction['id']}/reconcile",
        headers=headers,
        json=reconciliation_payload,
    )
    changed_reconciliation = client.post(
        f"/api/v1/open-loops/{contradiction['id']}/reconcile",
        headers=headers,
        json={**reconciliation_payload, "text": "The reports describe the same date."},
    )
    assert first_reconciliation.status_code == 200, first_reconciliation.text
    assert same_reconciliation.status_code == 200, same_reconciliation.text
    assert changed_reconciliation.status_code == 409, changed_reconciliation.text

    verified_loop = create_loop(client, headers, "pending_action")
    verification_source = create_source_evidence(verified_loop)
    verification_payload = {
        "text": "The saved clinic note supports the reported outcome.",
        "evidence": [{"evidence_id": verification_source}],
        "verification_rule": "The outcome must match the saved clinic note.",
        "idempotency_key": "verification-payload-integrity",
    }
    first_verification = client.post(
        f"/api/v1/open-loops/{verified_loop['id']}/verify-outcome",
        headers=headers,
        json=verification_payload,
    )
    same_verification = client.post(
        f"/api/v1/open-loops/{verified_loop['id']}/verify-outcome",
        headers=headers,
        json=verification_payload,
    )
    changed_verification = client.post(
        f"/api/v1/open-loops/{verified_loop['id']}/verify-outcome",
        headers=headers,
        json={**verification_payload, "text": "A different outcome was verified."},
    )
    assert first_verification.status_code == 200, first_verification.text
    assert same_verification.status_code == 200, same_verification.text
    assert changed_verification.status_code == 409, changed_verification.text

    corroborated_loop = create_loop(client, headers, "pending_action")
    first_source = create_source_evidence(corroborated_loop, "First independent corroboration source.")
    second_source = create_source_evidence(corroborated_loop, "Second independent corroboration source.")
    create_independent_corroboration(client, headers, first_source, second_source)
    corroboration_payload = {
        "text": "Two separately originated records were reviewed.",
        "evidence": [{"evidence_id": first_source}, {"evidence_id": second_source}],
        "verification_rule": "The outcome must be supported by independent records.",
        "idempotency_key": "corroboration-payload-integrity",
    }
    first_corroboration = client.post(
        f"/api/v1/open-loops/{corroborated_loop['id']}/corroborate-outcome",
        headers=headers,
        json=corroboration_payload,
    )
    same_corroboration = client.post(
        f"/api/v1/open-loops/{corroborated_loop['id']}/corroborate-outcome",
        headers=headers,
        json=corroboration_payload,
    )
    changed_corroboration = client.post(
        f"/api/v1/open-loops/{corroborated_loop['id']}/corroborate-outcome",
        headers=headers,
        json={**corroboration_payload, "text": "A different corroboration statement."},
    )
    assert first_corroboration.status_code == 200, first_corroboration.text
    assert same_corroboration.status_code == 200, same_corroboration.text
    assert changed_corroboration.status_code == 409, changed_corroboration.text



def test_outcome_verification_retry_rejects_changed_ignored_rule():
    client = TestClient(app)
    _, headers = session(client, "Verification rule recipient")
    original_rule = "The recorded outcome must match the saved clinic letter."
    loop = create_loop(
        client, headers, "pending_action",
        verification_rule=original_rule,
    )
    source_id = create_source_evidence(loop, "Saved clinic letter supporting the outcome.")
    payload = {
        "text": "The outcome matches the saved clinic letter.",
        "evidence": [{"evidence_id": source_id}],
        "idempotency_key": "verification-rule-payload-integrity",
    }

    first = client.post(
        f"/api/v1/open-loops/{loop['id']}/verify-outcome",
        headers=headers, json=payload,
    )
    identical = client.post(
        f"/api/v1/open-loops/{loop['id']}/verify-outcome",
        headers=headers, json=payload,
    )
    changed_ignored_rule = client.post(
        f"/api/v1/open-loops/{loop['id']}/verify-outcome",
        headers=headers,
        json={**payload, "verification_rule": "A different verification rule."},
    )

    assert first.status_code == 200, first.text
    assert identical.status_code == 200, identical.text
    assert changed_ignored_rule.status_code == 409, changed_ignored_rule.text

    corroborated = create_loop(
        client, headers, "pending_action",
        verification_rule=original_rule,
    )
    first_source = create_source_evidence(corroborated, "First independent clinic record.")
    second_source = create_source_evidence(corroborated, "Second independent clinic record.")
    create_independent_corroboration(client, headers, first_source, second_source)
    corroboration_payload = {
        "text": "Two separately originated clinic records support the reported outcome.",
        "evidence": [
            {"evidence_id": first_source},
            {"evidence_id": second_source},
        ],
        "idempotency_key": "corroboration-rule-payload-integrity",
    }
    first_corroboration = client.post(
        f"/api/v1/open-loops/{corroborated['id']}/corroborate-outcome",
        headers=headers, json=corroboration_payload,
    )
    identical_corroboration = client.post(
        f"/api/v1/open-loops/{corroborated['id']}/corroborate-outcome",
        headers=headers, json=corroboration_payload,
    )
    changed_corroboration_rule = client.post(
        f"/api/v1/open-loops/{corroborated['id']}/corroborate-outcome",
        headers=headers,
        json={**corroboration_payload, "verification_rule": "A different corroboration rule."},
    )
    assert first_corroboration.status_code == 200, first_corroboration.text
    assert identical_corroboration.status_code == 200, identical_corroboration.text
    assert changed_corroboration_rule.status_code == 409, changed_corroboration_rule.text


def test_create_idempotency_rejects_changed_deadline_and_evidence():
    client = TestClient(app)
    _, headers = session(client, "Create payload recipient")
    key = "create-full-payload-integrity"
    first_payload = {
        "loop_type": "follow_up",
        "title": "Confirm the clinic appointment",
        "description": "The appointment date still needs confirmation.",
        "evidence": [{"kind": "caregiver_report", "text": "Clinic asked us to call back."}],
        "deadline_at": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
        "deadline_source": "explicit_user",
        "deadline_timezone": "Africa/Lagos",
        "request_text": "Please confirm the date with the clinic.",
        "verification_rule": "The clinic must confirm the date.",
        "idempotency_key": key,
    }

    first = client.post("/api/v1/open-loops", headers=headers, json=first_payload)
    identical = client.post("/api/v1/open-loops", headers=headers, json=first_payload)
    changed_deadline = client.post(
        "/api/v1/open-loops",
        headers=headers,
        json={**first_payload, "deadline_at": (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()},
    )
    changed_evidence = client.post(
        "/api/v1/open-loops",
        headers=headers,
        json={**first_payload, "evidence": [{"kind": "caregiver_report", "text": "A different source report."}]},
    )

    assert first.status_code == 201, first.text
    assert identical.status_code == 201, identical.text
    assert identical.json()["id"] == first.json()["id"]
    assert changed_deadline.status_code == 409, changed_deadline.text
    assert changed_evidence.status_code == 409, changed_evidence.text

    listed = client.get("/api/v1/open-loops", headers=headers)
    assert listed.status_code == 200, listed.text
    assert len(listed.json()["items"]) == 1


def test_lifecycle_decisions_reject_missing_and_stale_versions():
    client = TestClient(app)
    _, headers = session(client, "Stale lifecycle recipient")

    closable = create_loop(client, headers, "follow_up")
    missing_version = client.post(
        f"/api/v1/open-loops/{closable['id']}/close",
        headers=headers,
        json={"text": "Attempt closure without the displayed version.", "evidence": [{"kind": "closure_review"}]},
    )
    assert missing_version.status_code == 409, missing_version.text

    stale_version = closable["version"]
    edited = client.patch(
        f"/api/v1/open-loops/{closable['id']}",
        headers=headers,
        json={"title": "Updated follow-up title"},
    )
    assert edited.status_code == 200, edited.text
    stale_metadata_update = client.patch(
        f"/api/v1/open-loops/{closable['id']}",
        headers=headers,
        json={"title": "Overwrite from the stale screen", "expected_version": stale_version},
    )
    assert stale_metadata_update.status_code == 409, stale_metadata_update.text
    missing_status_version = client.patch(
        f"/api/v1/open-loops/{closable['id']}",
        headers=headers,
        json={"status": "deferred", "review_at": "2026-12-01T09:00:00+00:00", "deferred_reason": "Waiting for the scheduled review."},
    )
    assert missing_status_version.status_code == 409, missing_status_version.text
    stale_status_version = client.patch(
        f"/api/v1/open-loops/{closable['id']}",
        headers=headers,
        json={"status": "deferred", "review_at": "2026-12-01T09:00:00+00:00", "deferred_reason": "Waiting for the scheduled review.", "expected_version": stale_version},
    )
    assert stale_status_version.status_code == 409, stale_status_version.text
    stale_close = client.post(
        f"/api/v1/open-loops/{closable['id']}/close",
        headers=headers,
        json={
            "expected_version": stale_version,
            "text": "Attempt closure against the earlier version.",
            "evidence": [{"kind": "closure_review"}],
        },
    )
    assert stale_close.status_code == 409, stale_close.text

    cancellable = create_loop(client, headers, "follow_up")
    stale_cancel_version = cancellable["version"]
    edited_cancel = client.patch(
        f"/api/v1/open-loops/{cancellable['id']}",
        headers=headers,
        json={"title": "Updated before cancellation"},
    )
    assert edited_cancel.status_code == 200, edited_cancel.text
    stale_cancel = client.post(
        f"/api/v1/open-loops/{cancellable['id']}/cancel",
        headers=headers,
        json={
            "expected_version": stale_cancel_version,
            "text": "Attempt cancellation against the earlier version.",
        },
    )
    assert stale_cancel.status_code == 409, stale_cancel.text

    current_cancel_version = current_loop_version(client, headers, cancellable["id"])
    cancelled = client.post(
        f"/api/v1/open-loops/{cancellable['id']}/cancel",
        headers=headers,
        json={"expected_version": current_cancel_version, "text": "Cancel after reviewing the current follow-up."},
    )
    assert cancelled.status_code == 200, cancelled.text
    stale_reopen = client.post(
        f"/api/v1/open-loops/{cancellable['id']}/reopen",
        headers=headers,
        json={"expected_version": current_cancel_version, "text": "Attempt reopening with the pre-cancellation version."},
    )
    assert stale_reopen.status_code == 409, stale_reopen.text
    current_reopen_version = cancelled.json()["loop"]["version"]
    reopened = client.post(
        f"/api/v1/open-loops/{cancellable['id']}/reopen",
        headers=headers,
        json={"expected_version": current_reopen_version, "text": "Reopen after reviewing the cancelled follow-up."},
    )
    assert reopened.status_code == 200, reopened.text


def test_stale_versions_are_rejected_for_response_action_and_outcome_updates():
    client = TestClient(app)
    _, headers = session(client, "Stale caregiver action recipient")

    for loop_type, endpoint in (
        ("awaiting_response", "responses"),
        ("follow_up", "outcomes"),
        ("unresolved_concern", "actions"),
    ):
        loop = create_loop(client, headers, loop_type)
        stale_version = loop["version"]
        changed = client.patch(
            f"/api/v1/open-loops/{loop['id']}",
            headers=headers,
            json={"title": "Updated after the caregiver viewed it"},
        )
        assert changed.status_code == 200, changed.text
        response = client.post(
            f"/api/v1/open-loops/{loop['id']}/{endpoint}",
            headers=headers,
            json={
                "text": "Attempt to act on the version shown before the update.",
                "evidence": [],
                "expected_version": stale_version,
                "idempotency_key": f"stale-action-{endpoint}-{loop['id']}",
            },
        )
        assert response.status_code == 409, response.text


def test_system_reassessment_covers_open_loops_created_by_other_caregivers_on_same_person():
    client = TestClient(app)
    person, headers = session(client, "Shared coordination recipient")
    own_loop = create_loop(
        client, headers, "follow_up", title="First caregiver follow-up",
        deadline_at=(datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
        deadline_source="explicit_user",
    )

    db = TestSessionLocal()
    try:
        other_caregiver = Caregiver(
            name="Second caregiver",
            relationship="family",
            person_id=person["person"]["id"],
        )
        db.add(other_caregiver)
        db.flush()
        shared_loop = open_loop_api.OpenLoopRecord(
            person_id=person["person"]["id"],
            caregiver_id=other_caregiver.id,
            assigned_caregiver_id=other_caregiver.id,
            loop_type="follow_up",
            title="Second caregiver follow-up",
            description="A separately recorded commitment in the same care record.",
            status="open",
            outcome_status="outcome_unknown",
            source_fingerprint="b" * 64,
            evidence=[],
            missing_information=[],
            options=[],
            priority="normal",
            priority_reasons=[],
            deadline_at=datetime.now(timezone.utc) - timedelta(hours=3),
            deadline_source="explicit_user",
        )
        db.add(shared_loop)
        db.commit()
        shared_loop_id = shared_loop.id
    finally:
        db.close()

    response = client.post("/api/v1/open-loops/reassess", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["scope"] == "all_nonterminal_open_loops_for_person"
    assert body["has_more"] is False
    assert body["audited_count"] >= 2

    db = TestSessionLocal()
    try:
        event = db.query(open_loop_api.OpenLoopEvent).filter(
            open_loop_api.OpenLoopEvent.loop_id == shared_loop_id,
            open_loop_api.OpenLoopEvent.event_type == "reassessed",
        ).one()
        refreshed = db.query(open_loop_api.OpenLoopRecord).filter_by(id=shared_loop_id).one()
        assert refreshed.priority == "high"
        assert event.after_state["person_id"] == person["person"]["id"]
    finally:
        db.close()

    own_history = client.get(
        f"/api/v1/open-loops/{own_loop['id']}/history", headers=headers
    )
    assert own_history.status_code == 200, own_history.text
    assert any(item["event_type"] == "reassessed" for item in own_history.json())


def test_open_loop_outcome_corroboration_rejects_conflicting_source_reviews():
    client = TestClient(app)
    session_data, headers = session(client, "Conflicting source review recipient")
    loop = create_loop(client, headers, "pending_action")
    first_source_id = create_source_evidence(loop, "First source for conflict review")
    second_source_id = create_source_evidence(loop, "Second source for conflict review")
    create_independent_corroboration(client, headers, first_source_id, second_source_id)

    from app.models.care_continuity import EvidenceSourceRelationship
    db = TestSessionLocal()
    try:
        db.add(EvidenceSourceRelationship(
            person_id=session_data["person"]["id"],
            source_evidence_id=second_source_id,
            related_evidence_id=first_source_id,
            relationship_type="forwarded_from",
            scope_type="evidence_pair",
            scope_id="",
            source_independence_status="shared_origin",
            origin_group_key="same-forwarded-message",
            rationale="A later review identifies a shared original source.",
            reviewed_by_caregiver_id=session_data["caregiver"]["id"],
        ))
        db.commit()
    finally:
        db.close()

    response = client.post(
        f"/api/v1/open-loops/{loop['id']}/corroborate-outcome",
        headers=headers,
        json={
            "text": "Attempt to verify using disputed source independence",
            "evidence": [
                {"evidence_id": first_source_id},
                {"evidence_id": second_source_id},
            ],
            "verification_rule": "Two independent source records are required.",
        },
    )
    assert response.status_code == 409, response.text
    assert "reviews disagree" in response.text.lower()


def test_open_loop_outcome_corroboration_rejects_parent_linked_sources():
    client = TestClient(app)
    _, headers = session(client, "Parent-linked source recipient")
    loop = create_loop(client, headers, "pending_action")
    parent_source_id = create_source_evidence(loop, "Original caregiver source")
    derived_source_id = create_source_evidence(loop, "Derived copy of original caregiver source")

    db = TestSessionLocal()
    try:
        derived = db.query(Evidence).filter(Evidence.id == derived_source_id).one()
        derived.parent_evidence_id = parent_source_id
        db.commit()
    finally:
        db.close()

    create_independent_corroboration(client, headers, parent_source_id, derived_source_id)
    response = client.post(
        f"/api/v1/open-loops/{loop['id']}/corroborate-outcome",
        headers=headers,
        json={
            "text": "Attempt to count a derived copy as independent evidence",
            "evidence": [
                {"evidence_id": parent_source_id},
                {"evidence_id": derived_source_id},
            ],
            "verification_rule": "Two independent source records are required.",
        },
    )
    assert response.status_code == 409, response.text
    assert "reviews disagree" in response.text.lower()


def test_unified_attention_queue_merges_persisted_open_loops_and_reminders_with_explicit_ownership():
    client = TestClient(app)
    created_session, headers = session(client, "Unified attention queue recipient")
    now = datetime.now(timezone.utc)
    loop = create_loop(
        client, headers, "follow_up",
        title="Check the follow-up result",
        description="The outcome has not yet been recorded.",
        deadline_at=(now + timedelta(days=5)).isoformat(),
        deadline_source="explicit_user",
    )

    db = TestSessionLocal()
    try:
        reminder = CareReminder(
            person_id=created_session["person"]["id"],
            created_by_caregiver_id=created_session["caregiver"]["id"],
            title="Bring the care folder",
            note="Take the current care folder to the appointment.",
            due_at=now + timedelta(days=2),
            status="open",
        )
        db.add(reminder)
        source_evidence = Evidence(
            person_id=created_session["person"]["id"],
            type="caregiver_report",
            source_text="Caregiver approved the action to check the follow-up result.",
            uploaded_by_caregiver_id=created_session["caregiver"]["id"],
        )
        db.add(source_evidence)
        db.flush()
        action = Action(
            person_id=created_session["person"]["id"],
            source_evidence_id=source_evidence.id,
            source_passage="Check the follow-up result.",
            source_authority="caregiver",
            actor_type="caregiver",
            actor_id=created_session["caregiver"]["id"],
            actor_label="Caregiver",
            subject_type="patient",
            action_type="call",
            normalized_action="Check the follow-up result",
            original_text="Check the follow-up result",
            modality="recommended",
            status="approved",
            suggestion_id="open_loop_records:" + loop["id"],
            approved_at=now,
            created_by_caregiver_id=created_session["caregiver"]["id"],
            responsible_caregiver_id=created_session["caregiver"]["id"],
        )
        db.add(action)
        db.flush()
        linked_reminder = CareReminder(
            person_id=created_session["person"]["id"],
            action_id=action.id,
            created_by_caregiver_id=created_session["caregiver"]["id"],
            assigned_to_caregiver_id=created_session["caregiver"]["id"],
            title="Check the follow-up result",
            due_at=now + timedelta(days=1),
            status="open",
        )
        db.add(linked_reminder)
        db.commit()
        db.refresh(reminder)
        db.refresh(linked_reminder)
        reminder_id = reminder.id
        linked_reminder_id = linked_reminder.id
    finally:
        db.close()

    response = client.get("/api/v1/open-loops/attention-queue?limit=10", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["count"] == 2
    assert body["has_more"] is False
    assert [item["source"] for item in body["items"]] == ["care_reminder", "open_loop"]
    reminder_item = body["items"][0]
    assert reminder_item["id"] == reminder_id
    assert reminder_item["attention_state"] == "due_soon"
    assert reminder_item["ownership_status"] == "unassigned"
    assert reminder_item["assigned_caregiver_id"] is None
    loop_item = body["items"][1]
    assert loop_item["id"] == loop["id"]
    assert loop_item["attention_state"] == "due_soon"
    assert loop_item["ownership_status"] == "unassigned"
    assert loop_item["related_reminders"][0]["id"] == linked_reminder_id
    assert body["sources"]["care_reminders"]["count"] == 2
    assert body["sources"]["care_reminders"]["represented_via_open_loops"] == 1
    assert body["sources"]["appointments"]["status"] == "available"
    assert body["sources"]["appointments"]["count"] == 0
    assert body["clinical_urgency_assessed"] is False




def test_attention_queue_keeps_reported_but_unverified_outcome_open():
    client = TestClient(app)
    _, headers = session(client, "Reported outcome queue")
    loop = create_loop(client, headers, "follow_up")
    reported = client.post(
        f"/api/v1/open-loops/{loop['id']}/outcomes",
        headers=headers,
        json={
            "text": "The clinic called back and said the result is not ready yet.",
            "expected_version": loop["version"],
            "idempotency_key": "queue-reported-outcome-001",
        },
    )
    assert reported.status_code == 200, reported.text
    assert reported.json()["outcome_status"] == "outcome_reported"

    queue = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert queue.status_code == 200, queue.text
    item = next(row for row in queue.json()["items"] if row["source"] == "open_loop" and row["id"] == loop["id"])
    assert item["attention_state"] == "awaiting_review"
    assert item["outcome_status"] == "outcome_reported"
    assert item["can_close"] is False
    assert "supporting evidence still needs review" in item["why"]


def test_unassigned_open_loop_can_be_assigned_only_with_current_version():
    client = TestClient(app)
    created_session, headers = session(client, "Assignment queue recipient")
    loop = create_loop(client, headers, "follow_up")

    queue = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert queue.status_code == 200, queue.text
    item = next(row for row in queue.json()["items"] if row["source"] == "open_loop" and row["id"] == loop["id"])
    assert item["ownership_status"] == "unassigned"
    assert item["can_assign"] is True
    assert item["can_delegate"] is False

    missing_version = client.patch(
        f"/api/v1/open-loops/{loop['id']}",
        headers=headers,
        json={
            "assigned_caregiver_id": created_session["caregiver"]["id"],
            "reason": "Explicitly assigning an unowned responsibility.",
        },
    )
    assert missing_version.status_code == 409, missing_version.text

    assigned = client.patch(
        f"/api/v1/open-loops/{loop['id']}",
        headers=headers,
        json={
            "assigned_caregiver_id": created_session["caregiver"]["id"],
            "expected_version": loop["version"],
            "idempotency_key": "assign-unowned-loop-001",
            "reason": "Explicitly assigning an unowned responsibility.",
        },
    )
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["assigned_caregiver_id"] == created_session["caregiver"]["id"]

    members = client.get("/api/v1/caregiver-access/assignable-members", headers=headers)
    assert members.status_code == 200, members.text
    assert any(member["caregiver_id"] == created_session["caregiver"]["id"] and member["is_current"] is True for member in members.json())



def test_unassigned_open_loop_assignment_requires_recipient_acceptance():
    client = TestClient(app)
    primary, primary_headers = session(client, "Unassigned open-loop proposer")
    invitation = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=primary_headers,
        json={"email": "unassigned-open-loop-recipient@example.test"},
    )
    assert invitation.status_code == 201, invitation.text
    accepted = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invitation.json()["invitation_token"],
            "email": "unassigned-open-loop-recipient@example.test",
            "password": "unassigned-open-loop-recipient-password",
            "name": "Open-loop recipient",
        },
    )
    assert accepted.status_code == 201, accepted.text
    recipient_headers = {"Authorization": f"Bearer {accepted.json()['access_token']}"}
    loop = create_loop(client, primary_headers, "follow_up")
    assert loop["assigned_caregiver_id"] is None

    requested = client.post(
        f"/api/v1/open-loops/{loop['id']}/delegate",
        headers=primary_headers,
        json={
            "to_caregiver_id": accepted.json()["caregiver_id"],
            "reason": "The receiving caregiver agreed to review this follow-up.",
            "expected_version": loop["version"],
            "idempotency_key": "unassigned-open-loop-assignment-acceptance-001",
        },
    )
    assert requested.status_code == 201, requested.text
    transfer_id = requested.json()["id"]
    before_acceptance = client.get(
        f"/api/v1/open-loops/{loop['id']}",
        headers=primary_headers,
    )
    assert before_acceptance.status_code == 200, before_acceptance.text
    assert before_acceptance.json()["loop"]["assigned_caregiver_id"] is None

    accepted_transfer = client.post(
        f"/api/v1/caregiver-access/responsibility-transfers/{transfer_id}/accept",
        headers=recipient_headers,
        json={},
    )
    assert accepted_transfer.status_code == 200, accepted_transfer.text
    after_acceptance = client.get(
        f"/api/v1/open-loops/{loop['id']}",
        headers=primary_headers,
    )
    assert after_acceptance.status_code == 200, after_acceptance.text
    assert after_acceptance.json()["loop"]["assigned_caregiver_id"] == accepted.json()["caregiver_id"]

    db = TestSessionLocal()
    try:
        context = db.query(OpenLoopIntelligence).filter_by(
            person_id=primary["person"]["id"],
            loop_id=loop["id"],
        ).one()
        assert context.owner_caregiver_id == accepted.json()["caregiver_id"]
    finally:
        db.close()


def test_attention_queue_flags_revoked_open_loop_assignee_and_allows_reassignment():
    client = TestClient(app)
    created_session, headers = session(client, "Revoked assignee queue")
    loop = create_loop(client, headers, "follow_up")
    revoked_id = "revoked-open-loop-assignee"
    db = TestSessionLocal()
    try:
        db.add(Caregiver(
            id=revoked_id,
            person_id=created_session["person"]["id"],
            name="Former caregiver",
            relationship="family",
        ))
        db.flush()
        profile = CaregiverProfile(
            person_id=created_session["person"]["id"],
            session_caregiver_id=revoked_id,
            name="Former caregiver",
            relationship="family",
        )
        db.add(profile)
        db.flush()
        db.add(CaregiverAccessGrant(
            person_id=created_session["person"]["id"],
            caregiver_id=revoked_id,
            caregiver_profile_id=profile.id,
            role="family",
            access_scope="full_record",
            status="revoked",
            revoked_at=datetime.now(timezone.utc) - timedelta(minutes=1),
            permissions=["view_lcr", "manage_responsibilities"],
            granted_by_caregiver_id=created_session["caregiver"]["id"],
        ))
        stored = db.query(OpenLoopRecord).filter(OpenLoopRecord.id == loop["id"]).one()
        stored.assigned_caregiver_id = revoked_id
        db.commit()
    finally:
        db.close()

    limited_id = "active-caregiver-without-management"
    limited_loop = create_loop(client, headers, "follow_up", title="Responsibility assigned to limited-access member")
    db = TestSessionLocal()
    try:
        db.add(Caregiver(
            id=limited_id,
            person_id=created_session["person"]["id"],
            name="Limited-access caregiver",
            relationship="family",
        ))
        db.flush()
        limited_profile = CaregiverProfile(
            person_id=created_session["person"]["id"],
            session_caregiver_id=limited_id,
            name="Limited-access caregiver",
            relationship="family",
        )
        db.add(limited_profile)
        db.flush()
        db.add(CaregiverAccessGrant(
            person_id=created_session["person"]["id"],
            caregiver_id=limited_id,
            caregiver_profile_id=limited_profile.id,
            role="family",
            access_scope="full_record",
            status="active",
            permissions=["view_lcr"],
            granted_by_caregiver_id=created_session["caregiver"]["id"],
        ))
        limited_record = db.query(OpenLoopRecord).filter(OpenLoopRecord.id == limited_loop["id"]).one()
        limited_record.assigned_caregiver_id = limited_id
        db.commit()
    finally:
        db.close()

    response = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert response.status_code == 200, response.text
    item = next(row for row in response.json()["items"] if row["source"] == "open_loop" and row["id"] == loop["id"])
    limited_item = next(row for row in response.json()["items"] if row["source"] == "open_loop" and row["id"] == limited_loop["id"])
    assert limited_item["assignment_blocked"] is True
    assert limited_item["attention_state"] == "blocked_by_missing_information"
    assert limited_item["can_assign"] is False
    assert item["ownership_status"] == "assigned"
    assert item["assigned_caregiver_id"] == revoked_id
    assert item["assigned_caregiver_name"] is None
    assert item["assigned_caregiver_access_active"] is False
    assert item["assignment_blocked"] is True
    assert item["attention_state"] == "blocked_by_missing_information"
    assert item["can_assign"] is True

    revoked_target = client.patch(
        f"/api/v1/open-loops/{loop['id']}",
        headers=headers,
        json={
            "assigned_caregiver_id": revoked_id,
            "expected_version": item["version"],
            "idempotency_key": "reject-revoked-open-loop-assignment",
            "reason": "This target no longer has active care-record access.",
        },
    )
    assert revoked_target.status_code == 404, revoked_target.text

    # Recovery delegation must not clear the stale assignment first. The
    # existing owner remains recorded until the replacement explicitly accepts.
    replacement_id = "replacement-after-revoked-assignee"
    replacement_token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    db = TestSessionLocal()
    try:
        replacement = Caregiver(
            id=replacement_id,
            person_id=created_session["person"]["id"],
            name="Replacement caregiver",
            relationship="family",
        )
        db.add(replacement)
        db.flush()
        replacement_profile = CaregiverProfile(
            person_id=created_session["person"]["id"],
            session_caregiver_id=replacement_id,
            name="Replacement caregiver",
            relationship="family",
        )
        db.add(replacement_profile)
        db.flush()
        db.add(CaregiverAccessGrant(
            person_id=created_session["person"]["id"],
            caregiver_id=replacement_id,
            caregiver_profile_id=replacement_profile.id,
            role="family",
            access_scope="full_record",
            status="active",
            permissions=["view_lcr", "manage_responsibilities"],
            granted_by_caregiver_id=created_session["caregiver"]["id"],
        ))
        db.add(AnonymousSession(
            person_id=created_session["person"]["id"],
            caregiver_id=replacement_id,
            token_hash=hashlib.sha256(replacement_token.encode("utf-8")).hexdigest(),
            expires_at=now + timedelta(days=7),
        ))
        db.commit()
    finally:
        db.close()

    delegated = client.post(
        f"/api/v1/open-loops/{loop['id']}/delegate",
        headers=headers,
        json={
            "to_caregiver_id": replacement_id,
            "reason": "The previous assignee no longer has active access; request an explicit replacement owner.",
            "expected_version": item["version"],
            "idempotency_key": "recover-revoked-open-loop-assignment-001",
        },
    )
    assert delegated.status_code == 201, delegated.text
    assert delegated.json()["status"] == "pending"
    sender_queue = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert sender_queue.status_code == 200, sender_queue.text
    outgoing_request = next(
        row for row in sender_queue.json()["items"]
        if row["source"] == "responsibility_transfer" and row["id"] == delegated.json()["id"]
    )
    assert outgoing_request["transfer_direction"] == "outgoing"
    assert outgoing_request["attention_state"] == "waiting_for_another_person"
    db = TestSessionLocal()
    try:
        unchanged = db.query(OpenLoopRecord).filter(OpenLoopRecord.id == loop["id"]).one()
        assert unchanged.assigned_caregiver_id == revoked_id
    finally:
        db.close()

    accepted = client.post(
        f"/api/v1/caregiver-access/responsibility-transfers/{delegated.json()['id']}/accept",
        headers={"Authorization": f"Bearer {replacement_token}"},
        json={},
    )
    assert accepted.status_code == 200, accepted.text
    db = TestSessionLocal()
    try:
        reassigned = db.query(OpenLoopRecord).filter(OpenLoopRecord.id == loop["id"]).one()
        assert reassigned.assigned_caregiver_id == replacement_id
    finally:
        db.close()


def test_unified_attention_queue_uses_merged_pagination_and_care_record_scope():
    client = TestClient(app)
    first, first_headers = session(client, "Queue pagination first recipient")
    _, second_headers = session(client, "Queue pagination second recipient")
    now = datetime.now(timezone.utc)
    create_loop(
        client, first_headers, "follow_up",
        title="First persisted follow-up",
        deadline_at=(now + timedelta(days=3)).isoformat(),
        deadline_source="explicit_user",
    )
    create_loop(
        client, first_headers, "follow_up",
        title="Second persisted follow-up",
        deadline_at=(now + timedelta(days=4)).isoformat(),
        deadline_source="explicit_user",
    )

    first_page = client.get(
        "/api/v1/open-loops/attention-queue?limit=1&offset=0",
        headers=first_headers,
    )
    second_page = client.get(
        "/api/v1/open-loops/attention-queue?limit=1&offset=1",
        headers=first_headers,
    )
    isolated = client.get("/api/v1/open-loops/attention-queue", headers=second_headers)
    assert first_page.status_code == 200, first_page.text
    assert second_page.status_code == 200, second_page.text
    assert isolated.status_code == 200, isolated.text
    assert first_page.json()["count"] == 2
    assert first_page.json()["has_more"] is True
    assert second_page.json()["has_more"] is False
    assert first_page.json()["items"][0]["id"] != second_page.json()["items"][0]["id"]
    assert isolated.json()["items"] == []


def test_unified_attention_queue_includes_incoming_responsibility_transfer_without_claiming_acceptance():
    client = TestClient(app)
    created_session, headers = session(client, "Incoming transfer queue recipient")
    now = datetime.now(timezone.utc)

    db = TestSessionLocal()
    try:
        sender = CaregiverProfile(
            person_id=created_session["person"]["id"],
            name="Sending caregiver",
            relationship="Family member",
        )
        recipient = db.query(CaregiverProfile).filter(
            CaregiverProfile.person_id == created_session["person"]["id"],
            CaregiverProfile.session_caregiver_id == created_session["caregiver"]["id"],
        ).one()
        db.add(sender)
        db.flush()
        responsibility = CaregiverResponsibility(
            person_id=created_session["person"]["id"],
            caregiver_id=sender.id,
            responsibility_type="Appointment coordination",
            effective_start=now,
        )
        db.add(responsibility)
        db.flush()
        transfer = CaregiverResponsibilityTransfer(
            person_id=created_session["person"]["id"],
            source_responsibility_id=responsibility.id,
            from_caregiver_profile_id=sender.id,
            to_caregiver_profile_id=recipient.id,
            created_by_caregiver_id=created_session["caregiver"]["id"],
            status="pending",
            source_snapshot={"responsibility_type": "Appointment coordination"},
            source_fingerprint="a" * 64,
        )
        db.add(transfer)
        db.commit()
        transfer_id = transfer.id
    finally:
        db.close()

    response = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    item = next(row for row in body["items"] if row["source"] == "responsibility_transfer")
    assert item["id"] == transfer_id
    assert item["attention_state"] == "awaiting_acceptance"
    assert item["ownership_status"] == "pending_acceptance"
    assert item["assigned_caregiver_name"] == "Receiving caregiver"
    assert item["transfer_direction"] == "incoming"
    assert item["review_path"] == "/workspace/settings"
    assert item["can_accept"] is True
    assert item["can_decline"] is True
    assert item["can_complete_transfer"] is False
    assert body["sources"]["responsibility_transfers"]["count"] == 1

    # Acceptance is not the end of the handover lifecycle. It must remain
    # visible to the receiving caregiver until the separate completion step.
    db = TestSessionLocal()
    try:
        accepted = db.query(CaregiverResponsibilityTransfer).filter(
            CaregiverResponsibilityTransfer.id == transfer_id,
        ).one()
        accepted.status = "accepted"
        accepted.accepted_at = datetime.now(timezone.utc)
        accepted.accepted_by_caregiver_id = created_session["caregiver"]["id"]
        db.commit()
    finally:
        db.close()

    accepted_response = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert accepted_response.status_code == 200, accepted_response.text
    accepted_body = accepted_response.json()
    accepted_item = next(row for row in accepted_body["items"] if row["source"] == "responsibility_transfer")
    assert accepted_item["id"] == transfer_id
    assert accepted_item["workflow_status"] == "accepted"
    assert accepted_item["attention_state"] == "in_progress"
    assert accepted_item["ownership_status"] == "assigned"
    assert accepted_item["can_accept"] is False
    assert accepted_item["can_decline"] is False
    assert accepted_item["can_complete_transfer"] is True
    assert accepted_body["sources"]["responsibility_transfers"]["count"] == 1

    db = TestSessionLocal()
    try:
        completed = db.query(CaregiverResponsibilityTransfer).filter(
            CaregiverResponsibilityTransfer.id == transfer_id,
        ).one()
        completed.completed_at = datetime.now(timezone.utc)
        completed.completed_by_caregiver_id = created_session["caregiver"]["id"]
        completed.completion_evidence = "Handover reviewed and current owner briefed."
        db.commit()
    finally:
        db.close()

    completed_response = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert completed_response.status_code == 200, completed_response.text
    completed_body = completed_response.json()
    assert not any(row["source"] == "responsibility_transfer" and row["id"] == transfer_id for row in completed_body["items"])
    assert completed_body["sources"]["responsibility_transfers"]["count"] == 0


def test_unified_attention_queue_includes_only_current_caregivers_pending_incoming_handoffs():
    client = TestClient(app)
    created_session, headers = session(client, "Incoming handoff queue recipient")
    person_id = created_session["person"]["id"]
    caregiver_id = created_session["caregiver"]["id"]
    now = datetime.now(timezone.utc)

    db = TestSessionLocal()
    try:
        pending = HandoffRecord(
            person_id=person_id,
            caregiver_id=caregiver_id,
            created_by=caregiver_id,
            handoff_status="pending",
            scope_snapshot=["lcr_summary"],
            created_at=now - timedelta(minutes=5),
            expires_at=now + timedelta(days=3),
        )
        expired = HandoffRecord(
            person_id=person_id,
            caregiver_id=caregiver_id,
            created_by=caregiver_id,
            handoff_status="pending",
            scope_snapshot=["open_loops"],
            created_at=now - timedelta(days=10),
            expires_at=now - timedelta(days=1),
        )
        revoked = HandoffRecord(
            person_id=person_id,
            caregiver_id=caregiver_id,
            created_by=caregiver_id,
            handoff_status="revoked",
            scope_snapshot=["documents"],
            created_at=now - timedelta(minutes=3),
            expires_at=now + timedelta(days=3),
        )
        db.add_all([pending, expired, revoked])
        db.flush()
        db.add_all([
            HandoffRecipient(
                person_id=person_id,
                caregiver_id=caregiver_id,
                handoff_id=pending.id,
                recipient_id=caregiver_id,
                access_status="pending",
            ),
            HandoffRecipient(
                person_id=person_id,
                caregiver_id=caregiver_id,
                handoff_id=expired.id,
                recipient_id=caregiver_id,
                access_status="pending",
            ),
            HandoffRecipient(
                person_id=person_id,
                caregiver_id=caregiver_id,
                handoff_id=revoked.id,
                recipient_id=caregiver_id,
                access_status="pending",
            ),
        ])
        db.commit()
        pending_id = pending.id
    finally:
        db.close()

    response = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    handoff_items = [item for item in body["items"] if item["source"] == "care_handoff"]
    assert len(handoff_items) == 1
    item = handoff_items[0]
    assert item["source_id"] == pending_id
    assert item["attention_state"] == "awaiting_acceptance"
    assert item["ownership_status"] == "pending_acceptance"
    assert item["review_path"] == "/workspace/handoffs"
    assert item["handoff_freshness_check"] == "performed_when_opened_and_before_acceptance"
    assert body["sources"]["handoffs"] == {"status": "available", "count": 1}


def test_unified_attention_queue_includes_scheduled_canonical_appointments_without_claiming_completion():
    client = TestClient(app)
    created_session, headers = session(client, "Appointment queue recipient")
    now = datetime.now(timezone.utc)
    db = TestSessionLocal()
    try:
        appointment = Appointment(
            person_id=created_session["person"]["id"],
            title="Neurology follow-up",
            booking_status="confirmed",
            scheduled_at=now + timedelta(days=2),
            status="scheduled",
            created_by_caregiver_id=created_session["caregiver"]["id"],
            preparation_notes="Bring the current medication list.",
        )
        completed = Appointment(
            person_id=created_session["person"]["id"],
            title="Previously completed visit",
            scheduled_at=now - timedelta(days=2),
            status="completed",
            created_by_caregiver_id=created_session["caregiver"]["id"],
        )
        past_unresolved = Appointment(
            person_id=created_session["person"]["id"],
            title="Past visit still marked scheduled",
            booking_status="confirmed",
            scheduled_at=now - timedelta(hours=2),
            status="scheduled",
            created_by_caregiver_id=created_session["caregiver"]["id"],
        )
        explicitly_overdue = Appointment(
            person_id=created_session["person"]["id"],
            title="Appointment marked overdue",
            booking_status="confirmed",
            scheduled_at=now - timedelta(days=1),
            status="overdue",
            created_by_caregiver_id=created_session["caregiver"]["id"],
        )
        date_only = Appointment(
            person_id=created_session["person"]["id"],
            title="Date-only appointment",
            booking_status="confirmed",
            scheduled_at=None,
            scheduled_date=(now + timedelta(days=4)).date(),
            status="scheduled",
            time_precision="date_only",
            created_by_caregiver_id=created_session["caregiver"]["id"],
        )
        date_unknown = Appointment(
            person_id=created_session["person"]["id"],
            title="Appointment awaiting confirmation",
            scheduled_at=None,
            scheduled_date=None,
            status="date_unknown",
            time_precision="unknown",
            created_by_caregiver_id=created_session["caregiver"]["id"],
        )
        db.add_all([appointment, completed, past_unresolved, explicitly_overdue, date_only, date_unknown])
        db.commit()
        appointment_id = appointment.id
    finally:
        db.close()

    response = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    appointment_items = [item for item in body["items"] if item["source"] == "appointment"]
    assert len(appointment_items) == 5
    item = next(row for row in appointment_items if row["id"] == appointment_id)
    assert item["id"] == appointment_id
    assert item["attention_state"] == "due_soon"
    assert item["booking_status"] == "confirmed"
    assert item["review_path"] == "/workspace/appointments"
    assert "does not mark attendance or completion" in item["completion_rule"]
    past_item = next(item for item in appointment_items if item["title"] == "Past visit still marked scheduled")
    assert past_item["attention_state"] == "awaiting_review"
    overdue_item = next(item for item in appointment_items if item["title"] == "Appointment marked overdue")
    assert overdue_item["attention_state"] == "overdue"
    date_only_item = next(item for item in appointment_items if item["title"] == "Date-only appointment")
    assert date_only_item["attention_state"] == "due_soon"
    assert date_only_item["due_at"] is None
    assert date_only_item["scheduled_date"] == (now + timedelta(days=4)).date().isoformat()
    assert body["sources"]["appointments"]["status"] == "available"
    unknown_item = next(item for item in appointment_items if item["title"] == "Appointment awaiting confirmation")
    assert unknown_item["attention_state"] == "blocked_by_missing_information"
    assert unknown_item["missing_information"] == ["Appointment date or time has not been confirmed."]
    assert body["sources"]["appointments"]["count"] == 5
    first_page = client.get("/api/v1/open-loops/attention-queue?limit=1", headers=headers)
    assert first_page.status_code == 200, first_page.text
    assert first_page.json()["items"][0]["id"] == overdue_item["id"]
    assert first_page.json()["has_more"] is True



def test_appointment_booking_lifecycle_changes_daily_attention_state():
    client = TestClient(app)
    created_session, headers = session(client, "Appointment booking lifecycle")
    now = datetime.now(timezone.utc)
    db = TestSessionLocal()
    try:
        statuses = [
            ("Provider has booking request", "booking_requested"),
            ("Needs caregiver booking", "not_booked"),
            ("Booking was cancelled", "cancelled"),
            ("Appointment was rescheduled", "rescheduled"),
            ("Legacy booking status", "unverified_legacy"),
        ]
        records = []
        for title, booking_status in statuses:
            record = Appointment(
                person_id=created_session["person"]["id"],
                title=title,
                scheduled_at=now + timedelta(days=3),
                status="scheduled",
                booking_status=booking_status,
                booking_status_reason="Provider or caregiver supplied booking status.",
                created_by_caregiver_id=created_session["caregiver"]["id"],
            )
            db.add(record)
            records.append(record)
        db.commit()
    finally:
        db.close()

    response = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert response.status_code == 200, response.text
    items = {item["title"]: item for item in response.json()["items"] if item["source"] == "appointment"}
    assert items["Provider has booking request"]["attention_state"] == "waiting_for_another_person"
    assert items["Provider has booking request"]["ownership_status"] == "named_owner"
    assert items["Provider has booking request"]["owner_role"] == "external_provider"
    assert items["Provider has booking request"]["owner_label"] == "Provider (name not recorded)"
    assert items["Provider has booking request"]["can_update_booking"] is True
    assert "provider response is still outstanding" in items["Provider has booking request"]["why"]
    for title in ["Needs caregiver booking", "Booking was cancelled", "Appointment was rescheduled", "Legacy booking status"]:
        assert items[title]["attention_state"] == "awaiting_review"
        assert items[title]["booking_status_reason"] == "Provider or caregiver supplied booking status."
    assert items["Booking was cancelled"]["booking_status"] == "cancelled"
    assert items["Legacy booking status"]["booking_status"] == "unverified_legacy"


def test_unified_attention_queue_includes_respite_request_and_completion_lifecycle():
    client = TestClient(app)
    created_session, headers = session(client, "Respite queue")
    person_id = created_session["person"]["id"]
    caregiver_id = created_session["caregiver"]["id"]
    db = TestSessionLocal()
    try:
        current_profile_id = db.query(CaregiverProfile).filter(
            CaregiverProfile.person_id == person_id,
            CaregiverProfile.session_caregiver_id == caregiver_id,
        ).one().id
    finally:
        db.close()
    now = datetime.now(timezone.utc)
    sender_id = "respite-request-sender"
    sender_profile_id = "respite-request-sender-profile"
    incoming_id = "respite-incoming-request"
    outgoing_id = "respite-outgoing-request"
    db = TestSessionLocal()
    try:
        sender = Caregiver(
            id=sender_id,
            person_id=person_id,
            name="Respite requesting caregiver",
            relationship="family",
        )
        db.add(sender)
        db.flush()
        sender_profile = CaregiverProfile(
            id=sender_profile_id,
            person_id=person_id,
            session_caregiver_id=sender_id,
            name="Respite requesting caregiver",
            relationship="family",
        )
        db.add(sender_profile)
        db.flush()
        db.add(CaregiverAccessGrant(
            person_id=person_id,
            caregiver_id=sender_id,
            caregiver_profile_id=sender_profile_id,
            role="family",
            access_scope="full_record",
            status="active",
            permissions=["view_lcr", "manage_handoffs"],
            granted_by_caregiver_id=caregiver_id,
        ))
        db.add_all([
            CaregiverHandoff(
                id=incoming_id,
                person_id=person_id,
                from_caregiver_id=sender_profile_id,
                to_caregiver_id=current_profile_id,
                responsibility_type="respite_support",
                handoff_kind="respite",
                support_scope="daily_care",
                planned_duration_hours=4,
                scope="Help with daily care while the primary caregiver rests.",
                effective_time=now + timedelta(hours=1),
                context="Explicit temporary respite request.",
                timestamp=now,
                acceptance_status=HandoffAcceptanceStatus.UNCONFIRMED,
                is_completed=False,
                provenance="test_respite_queue",
            ),
            CaregiverHandoff(
                id=outgoing_id,
                person_id=person_id,
                from_caregiver_id=current_profile_id,
                to_caregiver_id=sender_profile_id,
                responsibility_type="respite_support",
                handoff_kind="respite",
                support_scope="transport",
                planned_duration_hours=2,
                scope="Provide transport support.",
                effective_time=now + timedelta(hours=2),
                context="Outgoing respite request.",
                timestamp=now,
                acceptance_status=HandoffAcceptanceStatus.UNCONFIRMED,
                is_completed=False,
                provenance="test_respite_queue",
            ),
        ])
        db.commit()
    finally:
        db.close()

    response = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    respite = [item for item in body["items"] if item["source"] == "respite_handoff"]
    assert len(respite) == 2
    incoming = next(item for item in respite if item["id"] == incoming_id)
    assert incoming["attention_state"] == "awaiting_acceptance"
    assert incoming["can_accept"] is True
    assert incoming["can_decline"] is True
    outgoing = next(item for item in respite if item["id"] == outgoing_id)
    assert outgoing["attention_state"] == "waiting_for_another_person"
    assert outgoing["ownership_status"] == "waiting_for_acceptance"
    assert body["sources"]["respite_handoffs"]["count"] == 2

    accepted = client.post(
        f"/api/v1/caregiver-handoffs/{incoming_id}/accept",
        headers=headers,
        json={},
    )
    assert accepted.status_code == 200, accepted.text
    db = TestSessionLocal()
    try:
        handoff = db.query(CaregiverHandoff).filter(CaregiverHandoff.id == incoming_id).one()
        handoff.effective_time = now - timedelta(hours=5)
        db.commit()
    finally:
        db.close()
    after_start = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert after_start.status_code == 200, after_start.text
    accepted_item = next(
        item for item in after_start.json()["items"]
        if item["source"] == "respite_handoff" and item["id"] == incoming_id
    )
    assert accepted_item["attention_state"] == "awaiting_review"
    assert accepted_item["can_complete_respite"] is True
    assert accepted_item["can_report_respite_not_delivered"] is True
    completed = client.post(
        f"/api/v1/caregiver-handoffs/{incoming_id}/complete",
        headers=headers,
        json={"completion_evidence": "Caregiver reports the planned daily-care respite support was delivered."},
    )
    assert completed.status_code == 200, completed.text
    after_completion = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert after_completion.status_code == 200, after_completion.text
    assert not any(
        item["source"] == "respite_handoff" and item["id"] == incoming_id
        for item in after_completion.json()["items"]
    )


def test_unified_attention_queue_includes_family_appointment_coverage_lifecycles():
    client = TestClient(app)
    created_session, headers = session(client, "Appointment coverage queue")
    person_id = created_session["person"]["id"]
    caregiver_id = created_session["caregiver"]["id"]
    now = datetime.now(timezone.utc)
    db = TestSessionLocal()
    try:
        sender_id = "coverage-proposal-sender"
        target_id = "coverage-proposal-target"
        for caregiver_id_value, name in (
            (sender_id, "Sending caregiver"),
            (target_id, "Receiving caregiver"),
        ):
            db.add(Caregiver(
                id=caregiver_id_value,
                person_id=person_id,
                name=name,
                relationship="family",
            ))
            db.flush()
            profile = CaregiverProfile(
                person_id=person_id,
                session_caregiver_id=caregiver_id_value,
                name=name,
                relationship="family",
            )
            db.add(profile)
            db.flush()
            db.add(CaregiverAccessGrant(
                person_id=person_id,
                caregiver_id=caregiver_id_value,
                caregiver_profile_id=profile.id,
                role="family",
                access_scope="full_record",
                status="active",
                permissions=["view_lcr", "manage_responsibilities"],
                granted_by_caregiver_id=caregiver_id,
            ))
        appointments = {}
        for title in ("Coverage attendance", "Coverage transport", "Coverage follow-up", "Coverage preparation", "Coverage completed"):
            appointment = Appointment(
                person_id=person_id,
                title=title,
                scheduled_at=now + timedelta(days=2),
                status="scheduled",
                created_by_caregiver_id=caregiver_id,
            )
            db.add(appointment)
            db.flush()
            appointments[title] = appointment.id
        effective = now - timedelta(minutes=1)
        events = [
            CaregiverAppointmentCoverageEvent(
                id="coverage-incoming-proposed",
                person_id=person_id,
                appointment_id=appointments["Coverage attendance"],
                assigned_caregiver_id=caregiver_id,
                actor_caregiver_id=sender_id,
                event_action="proposed",
                coverage_role="attend",
                effective_from=effective,
                recorded_at=now - timedelta(seconds=30),
                timezone="UTC",
                provenance="test_family_coverage_proposal",
            ),
            CaregiverAppointmentCoverageEvent(
                id="coverage-accepted-proposal",
                person_id=person_id,
                appointment_id=appointments["Coverage transport"],
                assigned_caregiver_id=caregiver_id,
                actor_caregiver_id=sender_id,
                event_action="proposed",
                coverage_role="transport",
                effective_from=effective,
                recorded_at=now - timedelta(seconds=40),
                timezone="UTC",
                provenance="test_family_coverage_proposal",
            ),
            CaregiverAppointmentCoverageEvent(
                id="coverage-incoming-accepted",
                person_id=person_id,
                appointment_id=appointments["Coverage transport"],
                assigned_caregiver_id=caregiver_id,
                actor_caregiver_id=caregiver_id,
                event_action="accepted",
                coverage_role="transport",
                effective_from=effective,
                recorded_at=now - timedelta(seconds=10),
                timezone="UTC",
                provenance="test_family_coverage_response",
            ),
            CaregiverAppointmentCoverageEvent(
                id="coverage-outgoing-proposed",
                person_id=person_id,
                appointment_id=appointments["Coverage follow-up"],
                assigned_caregiver_id=target_id,
                actor_caregiver_id=caregiver_id,
                event_action="proposed",
                coverage_role="follow_up",
                effective_from=effective,
                timezone="UTC",
                provenance="test_family_coverage_proposal",
            ),
            CaregiverAppointmentCoverageEvent(
                id="coverage-declined",
                person_id=person_id,
                appointment_id=appointments["Coverage preparation"],
                assigned_caregiver_id=target_id,
                actor_caregiver_id=target_id,
                event_action="declined",
                coverage_role="preparation",
                effective_from=effective,
                timezone="UTC",
                provenance="test_family_coverage_response",
            ),
            CaregiverAppointmentCoverageEvent(
                id="coverage-completed",
                person_id=person_id,
                appointment_id=appointments["Coverage completed"],
                assigned_caregiver_id=caregiver_id,
                actor_caregiver_id=caregiver_id,
                event_action="completed",
                coverage_role="supervision",
                effective_from=effective,
                timezone="UTC",
                provenance="test_family_coverage_completion",
            ),
        ]
        db.add_all(events)
        db.commit()
    finally:
        db.close()

    response = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    coverage = [item for item in body["items"] if item["source"] == "appointment_coverage"]
    assert len(coverage) == 4
    incoming = next(item for item in coverage if item["id"] == "coverage-incoming-proposed")
    assert incoming["attention_state"] == "awaiting_acceptance"
    assert incoming["can_accept"] is True
    assert incoming["can_decline"] is True
    accepted = next(item for item in coverage if item["id"] == "coverage-incoming-accepted")
    assert accepted["attention_state"] == "due_soon"
    assert accepted["can_complete_coverage"] is False
    assert accepted["can_withdraw_coverage"] is True
    outgoing = next(item for item in coverage if item["id"] == "coverage-outgoing-proposed")
    assert outgoing["attention_state"] == "waiting_for_another_person"
    assert outgoing["ownership_status"] == "waiting_for_acceptance"
    declined = next(item for item in coverage if item["id"] == "coverage-declined")
    assert declined["attention_state"] == "awaiting_review"
    assert declined["owner_label"] == "Coverage needs reassignment"
    assert not any(item["id"] == "coverage-completed" for item in coverage)
    assert body["sources"]["appointment_coverage"]["count"] == 4

    accepted_response = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{appointments['Coverage attendance']}/coverage/coverage-incoming-proposed/respond",
        headers=headers,
        json={"decision": "accepted", "timezone": "UTC"},
    )
    assert accepted_response.status_code == 201, accepted_response.text
    after_acceptance = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert after_acceptance.status_code == 200, after_acceptance.text
    accepted_item = next(
        item for item in after_acceptance.json()["items"]
        if item["source"] == "appointment_coverage" and item["appointment_id"] == appointments["Coverage attendance"] and item["coverage_role"] == "attend"
    )
    assert accepted_item["workflow_status"] == "accepted"
    assert accepted_item["attention_state"] == "due_soon"
    assert accepted_item["can_complete_coverage"] is False
    early_completion = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{appointments['Coverage attendance']}/coverage/{accepted_item['id']}/complete",
        headers=headers,
        json={},
    )
    assert early_completion.status_code == 409, early_completion.text

    db = TestSessionLocal()
    try:
        saved_appointment = db.query(Appointment).filter(
            Appointment.id == appointments["Coverage attendance"],
            Appointment.person_id == person_id,
        ).one()
        saved_appointment.scheduled_at = now - timedelta(hours=1)
        db.commit()
    finally:
        db.close()
    after_appointment_time = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert after_appointment_time.status_code == 200, after_appointment_time.text
    ready_item = next(
        item for item in after_appointment_time.json()["items"]
        if item["source"] == "appointment_coverage" and item["appointment_id"] == appointments["Coverage attendance"] and item["coverage_role"] == "attend"
    )
    assert ready_item["attention_state"] == "awaiting_review"
    assert ready_item["can_complete_coverage"] is True
    completed_response = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{appointments['Coverage attendance']}/coverage/{ready_item['id']}/complete",
        headers=headers,
        json={},
    )
    assert completed_response.status_code == 201, completed_response.text
    after_completion = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert after_completion.status_code == 200, after_completion.text
    assert not any(
        item["source"] == "appointment_coverage"
        and item["appointment_id"] == appointments["Coverage attendance"]
        and item["coverage_role"] == "attend"
        for item in after_completion.json()["items"]
    )


def test_unified_attention_queue_includes_current_and_stale_appointment_outcome_reviews():
    client = TestClient(app)
    created_session, headers = session(client, "Appointment outcome queue")
    person_id = created_session["person"]["id"]
    caregiver_id = created_session["caregiver"]["id"]
    db = TestSessionLocal()
    try:
        workspace = AppointmentWorkspaceRecord(
            person_id=person_id,
            created_by_caregiver_id=caregiver_id,
            status="after",
            version_number=4,
            payload={"caregiverReport": "The provider discussed the latest follow-up plan."},
        )
        db.add(workspace)
        db.flush()
        db.add(AppointmentWorkspaceRevision(
            record_id=workspace.id,
            person_id=person_id,
            revision_number=4,
            payload={"caregiverReport": "The provider discussed the latest follow-up plan."},
            change_reason="Persist current appointment outcome source revision",
            changed_by_caregiver_id=caregiver_id,
        ))
        current = AIOutputLCRProposal(
            id="appointment-outcome-current-proposal",
            person_id=person_id,
            caregiver_id=caregiver_id,
            proposal_type="appointment_workspace_outcome",
            proposed_change_json={
                "source_record_id": workspace.id,
                "source_record_version": 3,
                "candidate_index": 0,
                "label": "Caregiver report",
                "source_quote": "The provider discussed the follow-up plan.",
            },
            candidate_index=0,
            proposal_version=1,
            status="pending_authorization",
        )
        current_v2 = AIOutputLCRProposal(
            id="appointment-outcome-current-proposal-v2",
            person_id=person_id,
            caregiver_id=caregiver_id,
            proposal_type="appointment_workspace_outcome",
            proposed_change_json={
                "source_record_id": workspace.id,
                "source_record_version": 3,
                "candidate_index": 0,
                "label": "Caregiver report",
                "source_quote": "The provider discussed the updated follow-up plan.",
            },
            candidate_index=0,
            proposal_version=2,
            status="pending_authorization",
        )
        current_v3 = AIOutputLCRProposal(
            id="appointment-outcome-current-proposal-v3",
            person_id=person_id,
            caregiver_id=caregiver_id,
            proposal_type="appointment_workspace_outcome",
            proposed_change_json={
                "source_record_id": workspace.id,
                "source_record_version": 4,
                "candidate_index": 0,
                "label": "Caregiver report",
                "source_pointer": {"field_name": "caregiverReport"},
                "source_quote": "The provider discussed the latest follow-up plan.",
            },
            candidate_index=0,
            proposal_version=1,
            status="pending_authorization",
        )
        stale = AIOutputLCRProposal(
            id="appointment-outcome-stale-proposal",
            person_id=person_id,
            caregiver_id=caregiver_id,
            proposal_type="appointment_workspace_outcome",
            proposed_change_json={
                "source_record_id": workspace.id,
                "source_record_version": 2,
                "candidate_index": 1,
                "label": "Pending result",
                "source_quote": "A result is still pending.",
            },
            candidate_index=1,
            proposal_version=1,
            status="pending_authorization",
        )
        db.add_all([current, current_v2, current_v3, stale])
        db.commit()
        workspace_id = workspace.id
    finally:
        db.close()

    response = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    outcome_items = [item for item in body["items"] if item["source"] == "appointment_outcome_review"]
    assert len(outcome_items) == 2
    current_item = next(item for item in outcome_items if item["id"] == "appointment-outcome-current-proposal-v3")
    stale_item = next(item for item in outcome_items if item["id"] == "appointment-outcome-stale-proposal")
    assert current_item["attention_state"] == "awaiting_review"
    assert current_item["source_is_current"] is True
    assert current_item["source_text_matches"] is True
    assert current_item["can_review"] is True
    assert current_item["source_id"] == workspace_id
    assert current_item["source_quote"] == "The provider discussed the latest follow-up plan."
    assert stale_item["attention_state"] == "blocked_by_dependency"
    assert stale_item["source_is_current"] is False
    assert stale_item["can_review"] is False
    assert "changed after this proposal was generated" in stale_item["why"]
    assert body["sources"]["appointment_outcome_reviews"]["status"] == "available"
    assert body["sources"]["appointment_outcome_reviews"]["count"] == 2

    # A later person-scoped care-state revision invalidates the workspace
    # freshness watermark even when the workspace revision itself is unchanged.
    db = TestSessionLocal()
    try:
        saved_workspace = db.query(AppointmentWorkspaceRecord).filter(
            AppointmentWorkspaceRecord.id == workspace_id,
            AppointmentWorkspaceRecord.person_id == person_id,
        ).one()
        changed_at = saved_workspace.updated_at + timedelta(seconds=5)
        db.add(CareStateRevision(
            person_id=person_id,
            target_type="care_event",
            target_id="later-care-state-change",
            revision_number=1,
            change_kind="updated",
            changed_at=changed_at,
        ))
        db.commit()
    finally:
        db.close()
    stale_after_care_change = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert stale_after_care_change.status_code == 200, stale_after_care_change.text
    invalidated_item = next(
        item for item in stale_after_care_change.json()["items"]
        if item["source"] == "appointment_outcome_review"
        and item["id"] == "appointment-outcome-current-proposal-v3"
    )
    assert invalidated_item["attention_state"] == "blocked_by_dependency"
    assert invalidated_item["source_is_current"] is False
    assert "care record changed after it was saved" in invalidated_item["why"]


def test_unified_attention_queue_includes_only_latest_pending_daily_care_review():
    client = TestClient(app)
    created_session, headers = session(client, "Daily care review queue")
    person_id = created_session["person"]["id"]
    caregiver_id = created_session["caregiver"]["id"]
    now = datetime.now(timezone.utc)
    db = TestSessionLocal()
    try:
        event = CareEvent(
            person_id=person_id,
            event_type="quick_daily_checkin",
            status="recorded",
            title="Daily care update",
            description="Caregiver recorded a change.",
            created_by_caregiver_id=caregiver_id,
        )
        db.add(event)
        db.flush()
        pending = CaptureAnalysis(
            person_id=person_id,
            caregiver_id=caregiver_id,
            source_event_id=event.id,
            source_text="Care update text",
            extraction_status="available",
            candidates={"observations":[
                {"subject":"sleep","observation":"Woke frequently","review_status":"pending_review"},
                {"subject":"appetite","observation":"Ate breakfast","review_status":"accepted_by_caregiver"},
            ]},
            created_at=now - timedelta(minutes=2),
        )
        reviewed = CaptureAnalysis(
            person_id=person_id,
            caregiver_id=caregiver_id,
            source_event_id=event.id,
            source_text="Later analysis",
            extraction_status="available",
            candidates={"observations":[
                {"subject":"sleep","observation":"Woke frequently","review_status":"accepted_by_caregiver"},
            ]},
            created_at=now - timedelta(minutes=1),
        )
        active_event = CareEvent(
            person_id=person_id,
            event_type="daily_care_entry",
            status="recorded",
            title="Unreviewed daily care update",
            description="A second saved care update.",
            created_by_caregiver_id=caregiver_id,
        )
        db.add(active_event)
        db.flush()
        active_pending = CaptureAnalysis(
            person_id=person_id,
            caregiver_id=caregiver_id,
            source_event_id=active_event.id,
            source_text="New pending daily care text",
            extraction_status="available",
            candidates={"observations":[
                {"subject":"mobility","observation":"Needed assistance","review_status":"pending_review"},
            ]},
            created_at=now,
        )
        db.add_all([pending, reviewed, active_pending])
        db.commit()
    finally:
        db.close()

    response = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    daily_items = [item for item in body["items"] if item["source"] == "daily_care_review"]
    assert len(daily_items) == 1
    assert daily_items[0]["title"] == "Review a saved care update"
    assert daily_items[0]["pending_candidate_count"] == 1
    assert body["sources"]["daily_care"]["count"] == 1


def test_unified_attention_queue_includes_pending_document_extraction_review():
    client = TestClient(app)
    created_session, headers = session(client, "Document review queue")
    person_id = created_session["person"]["id"]
    caregiver_id = created_session["caregiver"]["id"]
    db = TestSessionLocal()
    try:
        evidence = Evidence(
            person_id=person_id,
            type="document",
            source_text="Original uploaded discharge summary",
            uploaded_by_caregiver_id=caregiver_id,
        )
        unprocessed_evidence = Evidence(
            person_id=person_id,
            type="document",
            source_text="Original uploaded imaging report",
            uploaded_by_caregiver_id=caregiver_id,
        )
        db.add_all([evidence, unprocessed_evidence])
        db.flush()
        db.add(EvidenceUpload(
            evidence_id=unprocessed_evidence.id,
            filename="imaging-report.pdf",
            mime_type="application/pdf",
            size_bytes=128,
            sha256="a" * 64,
            content=b"%PDF-1.4",
        ))
        analysis = CaptureAnalysis(
            person_id=person_id,
            caregiver_id=caregiver_id,
            source_evidence_id=evidence.id,
            source_text="Extracted discharge summary",
            extraction_status="available",
            candidates={
                "kind": "document_extraction_v1",
                "document_intelligence": {
                    "observations": [
                        {"subject":"follow-up","observation":"Review with clinician","review_status":"pending_review","source_quote":"Review with clinician."},
                    ],
                    "visible_candidate_indexes": [0],
                    "candidate_overflow": False,
                    "unprocessed_page_numbers": [],
                    "unreadable_page_numbers": [],
                },
            },
        )
        db.add(analysis)
        db.commit()
        analysis_id = analysis.id
        unprocessed_evidence_id = unprocessed_evidence.id
    finally:
        db.close()

    response = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    item = next(row for row in body["items"] if row["source"] == "document_review")
    assert item["id"] == analysis_id
    assert item["attention_state"] == "awaiting_review"
    assert item["pending_candidate_count"] == 1
    assert item["review_path"] == "/workspace/documents"
    unprocessed_item = next(row for row in body["items"] if row["source"] == "document_review" and row["source_record_id"] == unprocessed_evidence_id)
    assert unprocessed_item["id"] == "unprocessed-document:" + unprocessed_evidence_id
    assert unprocessed_item["workflow_status"] == "not_started"
    assert unprocessed_item["attention_state"] == "awaiting_review"
    assert unprocessed_item["review_path"] == "/workspace/documents"
    assert body["sources"]["documents"]["status"] == "available"
    assert body["sources"]["documents"]["count"] == 2


def test_unified_attention_queue_includes_pending_companion_proposals_as_review_not_accepted_facts():
    client = TestClient(app)
    created_session, headers = session(client, "Companion proposal queue")
    person_id = created_session["person"]["id"]
    caregiver_id = created_session["caregiver"]["id"]
    db = TestSessionLocal()
    try:
        proposal = AIOutputLCRProposal(
            person_id=person_id,
            caregiver_id=caregiver_id,
            proposal_type="companion_care_observation",
            proposed_change_json={
                "asserted_value": "The caregiver reported reduced appetite yesterday.",
                "source_quote": "She ate less yesterday.",
            },
            source_event_ids_json=[],
            source_evidence_ids_json=[],
            status="pending_authorization",
        )
        db.add(proposal)
        db.commit()
        proposal_id = proposal.id
    finally:
        db.close()

    response = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    item = next(row for row in body["items"] if row["source"] == "companion_proposal_review")
    assert item["id"] == proposal_id
    assert item["attention_state"] == "awaiting_review"
    assert item["ownership_status"] == "assigned"
    assert item["description"] == "The caregiver reported reduced appetite yesterday."
    assert item["source_quote"] == "She ate less yesterday."
    assert item["can_accept"] is True
    assert item["can_correct"] is True
    assert item["can_reject"] is True
    assert item["can_withdraw"] is True
    assert item["review_path"] == "/workspace/companion"
    assert body["sources"]["companion_proposal_reviews"]["status"] == "available"
    assert body["sources"]["companion_proposal_reviews"]["count"] == 1
    assert body["sources"]["accepted_companion_proposals"]["count"] == 0


def test_open_loop_delegation_is_explicit_idempotent_and_accepted_by_recipient():
    client = TestClient(app)
    actor_session, actor_headers = session(client, "Delegating caregiver")
    person_id = actor_session["person"]["id"]
    actor_id = actor_session["caregiver"]["id"]
    loop = create_loop(
        client,
        actor_headers,
        assigned_caregiver_id=actor_id,
        verification_rule="Record the clinic response in the care record.",
    )
    now = datetime.now(timezone.utc)
    target_id = "delegation-recipient-caregiver"
    raw_token = secrets.token_urlsafe(32)

    db = TestSessionLocal()
    try:
        target_caregiver = Caregiver(
            id=target_id,
            person_id=person_id,
            name="Receiving caregiver",
            relationship="family",
        )
        db.add(target_caregiver)
        db.flush()
        target_profile = CaregiverProfile(
            person_id=person_id,
            session_caregiver_id=target_id,
            name="Receiving caregiver",
            relationship="family",
        )
        db.add(target_profile)
        db.flush()
        db.add(CaregiverAccessGrant(
            person_id=person_id,
            caregiver_id=target_id,
            caregiver_profile_id=target_profile.id,
            role="family",
            access_scope="full_record",
            status="active",
            permissions=["view_lcr", "manage_responsibilities"],
            granted_by_caregiver_id=actor_id,
        ))
        db.add(AnonymousSession(
            person_id=person_id,
            caregiver_id=target_id,
            token_hash=hashlib.sha256(raw_token.encode("utf-8")).hexdigest(),
            expires_at=now + timedelta(days=7),
        ))
        db.commit()
    finally:
        db.close()

    payload = {
        "to_caregiver_id": target_id,
        "reason": "Please take over the clinic follow-up and record the response.",
        "expected_version": loop["version"],
        "idempotency_key": "delegate-open-loop-request-001",
    }
    created = client.post(
        f"/api/v1/open-loops/{loop['id']}/delegate",
        headers=actor_headers,
        json=payload,
    )
    assert created.status_code == 201, created.text
    transfer_id = created.json()["id"]
    assert created.json()["status"] == "pending"
    replay = client.post(
        f"/api/v1/open-loops/{loop['id']}/delegate",
        headers=actor_headers,
        json=payload,
    )
    assert replay.status_code == 201, replay.text
    assert replay.json()["id"] == transfer_id
    assert replay.json()["idempotent_replay"] is True

    target_headers = {"Authorization": f"Bearer {raw_token}"}
    accepted = client.post(
        f"/api/v1/caregiver-access/responsibility-transfers/{transfer_id}/accept",
        headers=target_headers,
        json={},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["accepted"] is True
    assert accepted.json()["related_record_type"] == "open_loop"
    assert accepted.json()["related_record_id"] == loop["id"]
    accepted_action_replay = client.post(
        f"/api/v1/caregiver-access/responsibility-transfers/{transfer_id}/accept",
        headers=target_headers,
        json={},
    )
    assert accepted_action_replay.status_code == 200, accepted_action_replay.text
    assert accepted_action_replay.json()["accepted"] is True
    assert accepted_action_replay.json()["idempotent_replay"] is True
    accepted_replay = client.post(
        f"/api/v1/open-loops/{loop['id']}/delegate",
        headers=actor_headers,
        json=payload,
    )
    assert accepted_replay.status_code == 201, accepted_replay.text
    assert accepted_replay.json()["id"] == transfer_id
    assert accepted_replay.json()["status"] == "accepted"
    assert accepted_replay.json()["idempotent_replay"] is True

    db = TestSessionLocal()
    try:
        saved_loop = db.query(OpenLoopRecord).filter(
            OpenLoopRecord.id == loop["id"],
            OpenLoopRecord.person_id == person_id,
        ).one()
        assert saved_loop.assigned_caregiver_id == target_id
        saved_transfer = db.query(CaregiverResponsibilityTransfer).filter(
            CaregiverResponsibilityTransfer.id == transfer_id,
        ).one()
        assert saved_transfer.status == "accepted"
    finally:
        db.close()



def test_declining_delegated_responsibility_is_idempotent():
    client = TestClient(app)
    primary, primary_headers = session(client, "Primary receiving caregiver")
    person_id = primary["person"]["id"]
    primary_id = primary["caregiver"]["id"]
    target_id = "declining-transfer-sender"
    raw_token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)

    db = TestSessionLocal()
    try:
        db.add(Caregiver(
            id=target_id,
            person_id=person_id,
            name="Delegating caregiver",
            relationship="family",
        ))
        db.flush()
        profile = CaregiverProfile(
            person_id=person_id,
            session_caregiver_id=target_id,
            name="Delegating caregiver",
            relationship="family",
        )
        db.add(profile)
        db.flush()
        db.add(CaregiverAccessGrant(
            person_id=person_id,
            caregiver_id=target_id,
            caregiver_profile_id=profile.id,
            role="family",
            access_scope="full_record",
            status="active",
            permissions=["view_lcr", "manage_responsibilities"],
            granted_by_caregiver_id=primary_id,
        ))
        db.add(AnonymousSession(
            person_id=person_id,
            caregiver_id=target_id,
            token_hash=hashlib.sha256(raw_token.encode("utf-8")).hexdigest(),
            expires_at=now + timedelta(days=7),
        ))
        db.commit()
    finally:
        db.close()

    target_headers = {"Authorization": f"Bearer {raw_token}"}
    loop = create_loop(
        client,
        target_headers,
        "follow_up",
        assigned_caregiver_id=target_id,
    )
    delegated = client.post(
        f"/api/v1/open-loops/{loop['id']}/delegate",
        headers=target_headers,
        json={
            "to_caregiver_id": primary_id,
            "reason": "Please take this follow-up.",
            "expected_version": loop["version"],
            "idempotency_key": "decline-transfer-create-001",
        },
    )
    assert delegated.status_code == 201, delegated.text
    transfer_id = delegated.json()["id"]

    reject_payload = {"reason": "I cannot take responsibility for this follow-up."}
    rejected = client.post(
        f"/api/v1/caregiver-access/responsibility-transfers/{transfer_id}/reject",
        headers=primary_headers,
        json=reject_payload,
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["rejected"] is True
    replay = client.post(
        f"/api/v1/caregiver-access/responsibility-transfers/{transfer_id}/reject",
        headers=primary_headers,
        json=reject_payload,
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["idempotent_replay"] is True


def test_unified_attention_queue_tracks_outgoing_handoff_until_recipient_acknowledges():
    client = TestClient(app)
    created_session, headers = session(client, "Handoff sender queue")
    person_id = created_session["person"]["id"]
    sender_id = created_session["caregiver"]["id"]
    recipient_id = "handoff-queue-recipient"
    now = datetime.now(timezone.utc)
    db = TestSessionLocal()
    try:
        recipient_caregiver = Caregiver(
            id=recipient_id,
            person_id=person_id,
            name="Recipient caregiver",
            relationship="family",
        )
        db.add(recipient_caregiver)
        db.flush()
        recipient_profile = CaregiverProfile(
            person_id=person_id,
            session_caregiver_id=recipient_id,
            name="Recipient caregiver",
            relationship="family",
        )
        db.add(recipient_profile)
        db.flush()
        db.add(CaregiverAccessGrant(
            person_id=person_id,
            caregiver_id=recipient_id,
            caregiver_profile_id=recipient_profile.id,
            role="family",
            access_scope="full_record",
            status="active",
            permissions=["view_lcr", "manage_handoffs"],
            granted_by_caregiver_id=sender_id,
        ))
        revoked_recipient_id = "revoked-handoff-recipient"
        revoked_caregiver = Caregiver(
            id=revoked_recipient_id,
            person_id=person_id,
            name="Former recipient",
            relationship="family",
        )
        db.add(revoked_caregiver)
        db.flush()
        revoked_profile = CaregiverProfile(
            person_id=person_id,
            session_caregiver_id=revoked_recipient_id,
            name="Former recipient",
            relationship="family",
        )
        db.add(revoked_profile)
        db.flush()
        db.add(CaregiverAccessGrant(
            person_id=person_id,
            caregiver_id=revoked_recipient_id,
            caregiver_profile_id=revoked_profile.id,
            role="family",
            access_scope="full_record",
            status="revoked",
            revoked_at=now - timedelta(minutes=2),
            permissions=["view_lcr", "manage_handoffs"],
            granted_by_caregiver_id=sender_id,
        ))
        pending_handoff = HandoffRecord(
            person_id=person_id,
            caregiver_id=sender_id,
            created_by=sender_id,
            handoff_status="pending",
            scope_snapshot=["lcr_summary"],
            created_at=now - timedelta(minutes=5),
            expires_at=now + timedelta(days=3),
        )
        acknowledged_handoff = HandoffRecord(
            person_id=person_id,
            caregiver_id=sender_id,
            created_by=sender_id,
            handoff_status="accepted",
            scope_snapshot=["open_loops"],
            created_at=now - timedelta(minutes=10),
            expires_at=now + timedelta(days=3),
        )
        revoked_handoff = HandoffRecord(
            person_id=person_id,
            caregiver_id=sender_id,
            created_by=sender_id,
            handoff_status="pending",
            scope_snapshot=["documents"],
            created_at=now - timedelta(minutes=2),
            expires_at=now + timedelta(days=3),
        )
        db.add_all([pending_handoff, acknowledged_handoff, revoked_handoff])
        db.flush()
        pending_recipient = HandoffRecipient(
            person_id=person_id,
            caregiver_id=sender_id,
            handoff_id=pending_handoff.id,
            recipient_id=recipient_id,
            access_status="pending",
        )
        acknowledged_recipient = HandoffRecipient(
            person_id=person_id,
            caregiver_id=sender_id,
            handoff_id=acknowledged_handoff.id,
            recipient_id=recipient_id,
            access_status="accepted",
        )
        revoked_recipient = HandoffRecipient(
            person_id=person_id,
            caregiver_id=sender_id,
            handoff_id=revoked_handoff.id,
            recipient_id=revoked_recipient_id,
            access_status="pending",
        )
        db.add_all([pending_recipient, acknowledged_recipient, revoked_recipient])
        db.flush()
        db.add(HandoffAcknowledgement(
            person_id=person_id,
            caregiver_id=recipient_id,
            handoff_id=acknowledged_handoff.id,
            recipient_id=recipient_id,
            acknowledged_at=now,
            acknowledgement="received",
        ))
        db.commit()
        pending_recipient_id = pending_recipient.id
    finally:
        db.close()

    response = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    outgoing = [
        item for item in body["items"]
        if item["source"] == "care_handoff" and item.get("transfer_direction") == "outgoing"
    ]
    assert len(outgoing) == 2
    active_waiting = next(item for item in outgoing if item["id"] == pending_recipient_id)
    assert active_waiting["attention_state"] == "waiting_for_another_person"
    assert active_waiting["workflow_status"] == "pending"
    assert active_waiting["assigned_caregiver_name"] == "Recipient caregiver"
    blocked = next(item for item in outgoing if item["assigned_caregiver_name"] == "Former recipient")
    assert blocked["attention_state"] == "blocked_by_dependency"
    assert blocked["recipient_access_active"] is False
    assert body["sources"]["handoffs"]["outgoing_count"] == 2


def test_accepted_incoming_handoff_stays_visible_until_receipt_acknowledgement():
    client = TestClient(app)
    created_session, headers = session(client, "Handoff recipient acknowledgement queue")
    person_id = created_session["person"]["id"]
    recipient_id = created_session["caregiver"]["id"]
    sender_id = "handoff-ack-sender"
    now = datetime.now(timezone.utc)
    db = TestSessionLocal()
    try:
        db.add(Caregiver(
            id=sender_id,
            person_id=person_id,
            name="Sending caregiver",
            relationship="family",
        ))
        db.flush()
        handoff = HandoffRecord(
            person_id=person_id,
            caregiver_id=sender_id,
            created_by=sender_id,
            handoff_status="accepted",
            scope_snapshot=["lcr_summary"],
            created_at=now - timedelta(minutes=5),
            expires_at=now + timedelta(days=3),
        )
        db.add(handoff)
        db.flush()
        recipient = HandoffRecipient(
            person_id=person_id,
            caregiver_id=sender_id,
            handoff_id=handoff.id,
            recipient_id=recipient_id,
            access_status="accepted",
            accepted_at=now - timedelta(minutes=1),
        )
        db.add(recipient)
        db.commit()
        handoff_id = handoff.id
        recipient_row_id = recipient.id
    finally:
        db.close()

    pending_ack = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert pending_ack.status_code == 200, pending_ack.text
    item = next(row for row in pending_ack.json()["items"] if row["source"] == "care_handoff")
    assert item["id"] == recipient_row_id
    assert item["workflow_status"] == "accepted"
    assert item["attention_state"] == "awaiting_review"
    assert item["ownership_status"] == "unassigned"
    assert "no care responsibility is transferred" in item["owner_label"]

    db = TestSessionLocal()
    try:
        db.add(HandoffAcknowledgement(
            person_id=person_id,
            caregiver_id=recipient_id,
            handoff_id=handoff_id,
            recipient_id=recipient_id,
            acknowledged_at=datetime.now(timezone.utc),
            acknowledgement="received",
        ))
        db.commit()
    finally:
        db.close()

    after_ack = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert after_ack.status_code == 200, after_ack.text
    assert not any(item["source"] == "care_handoff" for item in after_ack.json()["items"])


def test_attention_queue_marks_other_caregiver_owned_work_as_waiting_not_overdue():
    client = TestClient(app)
    created_session, headers = session(client, "Assigned caregiver attention state")
    now = datetime.now(timezone.utc)
    due_at = now - timedelta(hours=2)
    loop = create_loop(
        client,
        headers,
        "follow_up",
        title="Follow-up assigned to another caregiver",
        deadline_at=due_at.isoformat(),
        deadline_source="explicit_user",
    )
    other_caregiver_id = "active-assigned-caregiver"
    db = TestSessionLocal()
    try:
        db.add(Caregiver(
            id=other_caregiver_id,
            person_id=created_session["person"]["id"],
            name="Assigned caregiver",
            relationship="family",
        ))
        db.flush()
        profile = CaregiverProfile(
            person_id=created_session["person"]["id"],
            session_caregiver_id=other_caregiver_id,
            name="Assigned caregiver",
            relationship="family",
        )
        db.add(profile)
        db.flush()
        db.add(CaregiverAccessGrant(
            person_id=created_session["person"]["id"],
            caregiver_id=other_caregiver_id,
            caregiver_profile_id=profile.id,
            role="family",
            access_scope="full_record",
            status="active",
            permissions=["view_lcr", "manage_responsibilities", "complete_assigned_reminders"],
            granted_by_caregiver_id=created_session["caregiver"]["id"],
        ))
        stored_loop = db.query(OpenLoopRecord).filter(OpenLoopRecord.id == loop["id"]).one()
        stored_loop.assigned_caregiver_id = other_caregiver_id
        reminder = CareReminder(
            person_id=created_session["person"]["id"],
            created_by_caregiver_id=created_session["caregiver"]["id"],
            assigned_to_caregiver_id=other_caregiver_id,
            title="Reminder assigned to another caregiver",
            due_at=due_at,
            status="open",
        )
        db.add(reminder)
        db.commit()
        reminder_id = reminder.id
    finally:
        db.close()

    response = client.get("/api/v1/open-loops/attention-queue?limit=20", headers=headers)
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    loop_item = next(item for item in items if item["source"] == "open_loop" and item["id"] == loop["id"])
    reminder_item = next(item for item in items if item["source"] == "care_reminder" and item["id"] == reminder_id)

    assert loop_item["attention_state"] == "waiting_for_another_person"
    assert loop_item["assigned_caregiver_name"] == "Assigned caregiver"
    assert loop_item["ownership_status"] == "assigned"
    assert loop_item["due_at"] is not None
    assert reminder_item["attention_state"] == "waiting_for_another_person"
    assert reminder_item["assigned_caregiver_name"] == "Assigned caregiver"
    assert reminder_item["ownership_status"] == "assigned"
    assert reminder_item["due_at"] is not None

def test_attention_queue_pagination_does_not_hide_review_appointments_behind_provider_waits():
    client = TestClient(app)
    created_session, headers = session(client, "Appointment booking state pagination")
    now = datetime.now(timezone.utc)
    db = TestSessionLocal()
    try:
        db.add_all([
            Appointment(
                person_id=created_session["person"]["id"],
                title=f"Provider booking request {index:02d}",
                booking_status="booking_requested",
                scheduled_at=now + timedelta(days=1, minutes=index),
                status="scheduled",
                created_by_caregiver_id=created_session["caregiver"]["id"],
            )
            for index in range(31)
        ])
        review_appointment = Appointment(
            person_id=created_session["person"]["id"],
            title="Caregiver must review unbooked appointment",
            booking_status="not_booked",
            scheduled_at=now + timedelta(days=6),
            status="scheduled",
            created_by_caregiver_id=created_session["caregiver"]["id"],
        )
        db.add(review_appointment)
        db.commit()
        review_id = review_appointment.id
    finally:
        db.close()

    response = client.get("/api/v1/open-loops/attention-queue?limit=30", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["count"] == 32
    assert body["items"][0]["id"] == review_id
    assert body["items"][0]["attention_state"] == "awaiting_review"
    assert body["items"][1]["attention_state"] == "waiting_for_another_person"
    assert body["has_more"] is True

