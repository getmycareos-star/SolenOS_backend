"""PostgreSQL integration coverage for the unified daily attention projection."""
import os
import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

DATABASE_URL = os.getenv("DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="requires migrated PostgreSQL DATABASE_URL")

from app.main import app
from app.models.care import Caregiver, CareEvent, Evidence
from app.models.anonymous_session import AnonymousSession
from app.models.capture_analysis import CaptureAnalysis
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.caregiver_intelligence import CaregiverAppointmentCoverageEvent, CaregiverProfile, CaregiverHandoff
from app.models.ai_output_governance import AIOutputLCRProposal
from app.models.appointment_workspace import AppointmentWorkspaceRecord, AppointmentWorkspaceRevision
from app.models.time_location import Appointment
from app.models.collaboration import EvidenceUpload
from app.core.caregiver_enums import HandoffAcceptanceStatus

engine = create_engine(DATABASE_URL, pool_pre_ping=True) if DATABASE_URL else None
Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False) if engine else None


def test_postgres_daily_queue_merges_appointment_coverage_and_outcome_review():
    suffix = uuid.uuid4().hex[:12]
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": f"Daily queue PostgreSQL {suffix}", "caregiver_name": "Primary caregiver"},
    )
    assert created.status_code == 201, created.text
    person_id = created.json()["person"]["id"]
    caregiver_id = created.json()["caregiver"]["id"]
    headers = {"Authorization": f"Bearer {created.json()['access_token']}"}
    now = datetime.now(timezone.utc)

    sender_id = f"coverage-sender-{suffix}"
    appointment_id = f"queue-appointment-{suffix}"
    workspace_id = f"queue-workspace-{suffix}"
    coverage_event_id = f"queue-coverage-{suffix}"
    proposal_id = f"queue-outcome-{suffix}"
    workspace_payload = {"caregiverReport": "The provider discussed the next follow-up step."}

    with Session() as db:
        db.add(Caregiver(
            id=sender_id,
            person_id=person_id,
            name="Family member who requested coverage",
            relationship="family",
        ))
        db.flush()
        sender_profile = CaregiverProfile(
            person_id=person_id,
            session_caregiver_id=sender_id,
            name="Family member who requested coverage",
            relationship="family",
        )
        db.add(sender_profile)
        db.flush()
        current_profile = db.query(CaregiverProfile).filter(
            CaregiverProfile.person_id == person_id,
            CaregiverProfile.session_caregiver_id == caregiver_id,
        ).one()
        db.add(CaregiverAccessGrant(
            person_id=person_id,
            caregiver_id=sender_id,
            caregiver_profile_id=sender_profile.id,
            role="family",
            access_scope="full_record",
            status="active",
            permissions=["view_lcr", "manage_handoffs"],
            granted_by_caregiver_id=caregiver_id,
        ))
        db.add(Appointment(
            id=appointment_id,
            person_id=person_id,
            title="Follow-up appointment",
            scheduled_at=now + timedelta(days=2),
            status="scheduled",
            created_by_caregiver_id=caregiver_id,
        ))
        db.flush()
        db.add(CaregiverAppointmentCoverageEvent(
            id=coverage_event_id,
            person_id=person_id,
            appointment_id=appointment_id,
            assigned_caregiver_id=caregiver_id,
            actor_caregiver_id=sender_id,
            event_action="proposed",
            coverage_role="attend",
            effective_from=now - timedelta(minutes=1),
            recorded_at=now - timedelta(seconds=30),
            timezone="UTC",
            provenance="postgres_daily_queue_integration_test",
        ))
        concurrent_coverage_event_id = f"queue-coverage-race-{suffix}"
        db.add(CaregiverAppointmentCoverageEvent(
            id=concurrent_coverage_event_id,
            person_id=person_id,
            appointment_id=appointment_id,
            assigned_caregiver_id=caregiver_id,
            actor_caregiver_id=sender_id,
            event_action="proposed",
            coverage_role="transport",
            effective_from=now - timedelta(minutes=1),
            recorded_at=now - timedelta(seconds=20),
            timezone="UTC",
            provenance="postgres_daily_queue_concurrency_test",
        ))
        db.add(CaregiverHandoff(
            id=f"queue-respite-{suffix}",
            person_id=person_id,
            from_caregiver_id=sender_profile.id,
            to_caregiver_id=current_profile.id,
            responsibility_type="respite_support",
            handoff_kind="respite",
            support_scope="daily_care",
            planned_duration_hours=3,
            scope="Temporary daily-care respite support.",
            effective_time=now + timedelta(hours=2),
            context="PostgreSQL daily queue respite request.",
            timestamp=now,
            acceptance_status=HandoffAcceptanceStatus.UNCONFIRMED,
            is_completed=False,
            provenance="postgres_daily_queue_integration_test",
        ))
        workspace = AppointmentWorkspaceRecord(
            id=workspace_id,
            person_id=person_id,
            created_by_caregiver_id=caregiver_id,
            status="after",
            version_number=1,
            payload=workspace_payload,
        )
        db.add(workspace)
        db.flush()
        db.add(AppointmentWorkspaceRevision(
            record_id=workspace_id,
            person_id=person_id,
            revision_number=1,
            payload=workspace_payload,
            change_reason="PostgreSQL daily queue integration fixture",
            changed_by_caregiver_id=caregiver_id,
            idempotency_key=f"queue-workspace-revision-{suffix}",
        ))
        db.add(AIOutputLCRProposal(
            id=proposal_id,
            person_id=person_id,
            caregiver_id=caregiver_id,
            proposal_type="appointment_workspace_outcome",
            proposed_change_json={
                "source_record_id": workspace_id,
                "source_record_version": 1,
                "candidate_index": 0,
                "source_pointer": {"field_name": "caregiverReport"},
                "label": "Caregiver report",
                "source_quote": workspace_payload["caregiverReport"],
            },
            candidate_index=0,
            proposal_version=1,
            status="pending_authorization",
        ))
        db.commit()

    response = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    appointment = next(item for item in body["items"] if item["source"] == "appointment")
    assert appointment["id"] == appointment_id
    assert appointment["attention_state"] == "due_soon"
    assert body["sources"]["appointments"]["count"] == 1
    coverage = next(item for item in body["items"] if item["source"] == "appointment_coverage")
    outcome = next(item for item in body["items"] if item["source"] == "appointment_outcome_review")
    assert coverage["id"] == coverage_event_id
    assert coverage["attention_state"] == "awaiting_acceptance"
    assert coverage["can_accept"] is True
    assert outcome["id"] == proposal_id
    assert outcome["attention_state"] == "awaiting_review"
    assert outcome["source_text_matches"] is True
    assert body["sources"]["appointment_coverage"]["count"] == 2
    assert body["sources"]["appointment_outcome_reviews"]["count"] == 1
    respite = next(item for item in body["items"] if item["source"] == "respite_handoff")
    assert respite["attention_state"] == "awaiting_acceptance"
    assert respite["can_accept"] is True
    assert body["sources"]["respite_handoffs"]["count"] == 1

    first_page = client.get("/api/v1/open-loops/attention-queue?limit=1", headers=headers)
    assert first_page.status_code == 200, first_page.text
    assert len(first_page.json()["items"]) == 1
    assert first_page.json()["has_more"] is True

    response_url = (
        f"/api/v1/caregiver/adaptation/appointments/{appointment_id}/coverage/"
        f"{concurrent_coverage_event_id}/respond"
    )
    def respond(decision: str):
        return client.post(
            response_url,
            headers=headers,
            json={"decision": decision, "timezone": "UTC"},
        )
    with ThreadPoolExecutor(max_workers=2) as executor:
        concurrent_results = list(executor.map(respond, ("accepted", "declined")))
    assert sorted(result.status_code for result in concurrent_results) == [201, 409]
    with Session() as db:
        race_events = db.query(CaregiverAppointmentCoverageEvent).filter(
            CaregiverAppointmentCoverageEvent.person_id == person_id,
            CaregiverAppointmentCoverageEvent.appointment_id == appointment_id,
            CaregiverAppointmentCoverageEvent.assigned_caregiver_id == caregiver_id,
            CaregiverAppointmentCoverageEvent.coverage_role == "transport",
        ).order_by(
            CaregiverAppointmentCoverageEvent.recorded_at.asc(),
            CaregiverAppointmentCoverageEvent.id.asc(),
        ).all()
        assert len(race_events) == 2
        assert race_events[-1].event_action in {"accepted", "declined"}

def test_postgres_daily_attention_queue_accepts_offsets_beyond_legacy_ceiling():
    suffix = uuid.uuid4().hex[:12]
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": f"Daily queue pagination {suffix}", "caregiver_name": "Primary caregiver"},
    )
    assert created.status_code == 201, created.text
    headers = {"Authorization": f"Bearer {created.json()['access_token']}"}
    responsibility = client.post(
        "/api/v1/open-loops",
        headers=headers,
        json={
            "loop_type": "follow_up",
            "title": "Persisted responsibility beyond the first pages",
            "description": "A source-backed caregiver follow-up.",
            "evidence": [{"kind": "caregiver_report", "text": "Caregiver report"}],
        },
    )
    assert responsibility.status_code == 201, responsibility.text

    response = client.get(
        "/api/v1/open-loops/attention-queue?limit=30&offset=5001",
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["items"] == []
    assert body["count"] == 1
    assert body["has_more"] is False

def test_postgres_daily_attention_queue_isolates_care_recipients():
    suffix = uuid.uuid4().hex[:12]
    client = TestClient(app)
    first = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": f"Daily queue scope A {suffix}", "caregiver_name": "Caregiver A"},
    )
    second = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": f"Daily queue scope B {suffix}", "caregiver_name": "Caregiver B"},
    )
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    first_headers = {"Authorization": f"Bearer {first.json()['access_token']}"}
    second_headers = {"Authorization": f"Bearer {second.json()['access_token']}"}
    created = client.post(
        "/api/v1/open-loops",
        headers=first_headers,
        json={
            "loop_type": "follow_up",
            "title": "Private care-recipient responsibility",
            "description": "A source-backed caregiver follow-up.",
            "evidence": [{"kind": "caregiver_report", "text": "Caregiver report"}],
        },
    )
    assert created.status_code == 201, created.text

    first_queue = client.get("/api/v1/open-loops/attention-queue", headers=first_headers)
    second_queue = client.get("/api/v1/open-loops/attention-queue", headers=second_headers)
    assert first_queue.status_code == 200, first_queue.text
    assert second_queue.status_code == 200, second_queue.text
    assert any(item["id"] == created.json()["id"] for item in first_queue.json()["items"])
    assert second_queue.json()["items"] == []
    assert second_queue.json()["count"] == 0


def test_postgres_daily_attention_queue_rejects_revoked_caregiver_access():
    suffix = uuid.uuid4().hex[:12]
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": f"Daily queue revoked grant {suffix}", "caregiver_name": "Caregiver"},
    )
    assert created.status_code == 201, created.text
    body = created.json()
    headers = {"Authorization": f"Bearer {body['access_token']}"}
    with Session() as db:
        grant = db.query(CaregiverAccessGrant).filter(
            CaregiverAccessGrant.person_id == body["person"]["id"],
            CaregiverAccessGrant.caregiver_id == body["caregiver"]["id"],
        ).one()
        grant.status = "revoked"
        grant.revoked_at = datetime.now(timezone.utc)
        db.commit()

    response = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert response.status_code == 403, response.text

def test_postgres_daily_attention_queue_reflects_delegation_only_after_recipient_accepts():
    suffix = uuid.uuid4().hex[:12]
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": f"Daily queue delegation {suffix}", "caregiver_name": "Delegating caregiver"},
    )
    assert created.status_code == 201, created.text
    body = created.json()
    person_id = body["person"]["id"]
    actor_id = body["caregiver"]["id"]
    actor_headers = {"Authorization": f"Bearer {body['access_token']}"}
    target_id = f"daily-queue-recipient-{suffix}"
    target_token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)

    loop_response = client.post(
        "/api/v1/open-loops",
        headers=actor_headers,
        json={
            "loop_type": "follow_up",
            "title": "Call the clinic and record its response",
            "description": "The clinic response is still outstanding.",
            "assigned_caregiver_id": actor_id,
            "evidence": [{"kind": "caregiver_report", "text": "Caregiver report"}],
        },
    )
    assert loop_response.status_code == 201, loop_response.text
    loop = loop_response.json()

    with Session() as db:
        db.add(Caregiver(
            id=target_id,
            person_id=person_id,
            name="Receiving caregiver",
            relationship="family",
        ))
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
            token_hash=hashlib.sha256(target_token.encode("utf-8")).hexdigest(),
            expires_at=now + timedelta(days=7),
        ))
        db.commit()

    delegation_payload = {
        "to_caregiver_id": target_id,
        "reason": "Please take over the clinic follow-up.",
        "expected_version": loop["version"],
        "idempotency_key": f"daily-queue-delegate-{suffix}",
    }
    delegated = client.post(
        f"/api/v1/open-loops/{loop['id']}/delegate",
        headers=actor_headers,
        json=delegation_payload,
    )
    assert delegated.status_code == 201, delegated.text
    assert delegated.json()["status"] == "pending"

    target_headers = {"Authorization": f"Bearer {target_token}"}
    pending_queue = client.get("/api/v1/open-loops/attention-queue", headers=target_headers)
    assert pending_queue.status_code == 200, pending_queue.text
    pending_item = next(
        item for item in pending_queue.json()["items"]
        if item["source"] == "responsibility_transfer" and item["id"] == delegated.json()["id"]
    )
    assert pending_item["attention_state"] == "awaiting_acceptance"
    assert pending_item["can_accept"] is True

    accepted = client.post(
        f"/api/v1/caregiver-access/responsibility-transfers/{delegated.json()['id']}/accept",
        headers=target_headers,
        json={},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["accepted"] is True

    sender_queue = client.get("/api/v1/open-loops/attention-queue", headers=actor_headers)
    recipient_queue = client.get("/api/v1/open-loops/attention-queue", headers=target_headers)
    assert sender_queue.status_code == 200, sender_queue.text
    assert recipient_queue.status_code == 200, recipient_queue.text
    sender_item = next(
        item for item in sender_queue.json()["items"]
        if item["source"] == "open_loop" and item["id"] == loop["id"]
    )
    recipient_item = next(
        item for item in recipient_queue.json()["items"]
        if item["source"] == "open_loop" and item["id"] == loop["id"]
    )
    assert sender_item["assigned_caregiver_id"] == target_id
    assert sender_item["attention_state"] == "waiting_for_another_person"
    assert recipient_item["assigned_caregiver_id"] == target_id
    assert recipient_item["ownership_status"] == "assigned"

def test_postgres_daily_queue_includes_only_current_daily_care_and_document_review_work():
    suffix = uuid.uuid4().hex[:12]
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": f"Daily queue source review {suffix}", "caregiver_name": "Caregiver"},
    )
    assert created.status_code == 201, created.text
    body = created.json()
    person_id = body["person"]["id"]
    caregiver_id = body["caregiver"]["id"]
    headers = {"Authorization": f"Bearer {body['access_token']}"}
    now = datetime.now(timezone.utc)

    with Session() as db:
        superseded_event = CareEvent(
            person_id=person_id,
            event_type="quick_daily_checkin",
            status="recorded",
            title="Older daily care update",
            description="Original caregiver report.",
            created_by_caregiver_id=caregiver_id,
        )
        current_event = CareEvent(
            person_id=person_id,
            event_type="daily_care_entry",
            status="recorded",
            title="Current daily care update",
            description="Current caregiver report.",
            created_by_caregiver_id=caregiver_id,
        )
        db.add_all([superseded_event, current_event])
        db.flush()
        db.add_all([
            CaptureAnalysis(
                person_id=person_id,
                caregiver_id=caregiver_id,
                source_event_id=superseded_event.id,
                source_text="Older daily care extraction.",
                extraction_status="available",
                candidates={"observations": [{"subject": "sleep", "observation": "Woke frequently", "review_status": "pending_review"}]},
                created_at=now - timedelta(minutes=2),
            ),
            CaptureAnalysis(
                person_id=person_id,
                caregiver_id=caregiver_id,
                source_event_id=superseded_event.id,
                source_text="Latest reviewed daily care extraction.",
                extraction_status="available",
                candidates={"observations": [{"subject": "sleep", "observation": "Reviewed", "review_status": "accepted_by_caregiver"}]},
                created_at=now - timedelta(minutes=1),
            ),
            CaptureAnalysis(
                person_id=person_id,
                caregiver_id=caregiver_id,
                source_event_id=current_event.id,
                source_text="Current daily care extraction.",
                extraction_status="available",
                candidates={"observations": [{"subject": "mobility", "observation": "Needed assistance", "review_status": "pending_review"}]},
                created_at=now,
            ),
        ])
        document = Evidence(
            person_id=person_id,
            type="document",
            source_text="Original uploaded discharge summary.",
            uploaded_by_caregiver_id=caregiver_id,
        )
        unprocessed_document = Evidence(
            person_id=person_id,
            type="document",
            source_text="Original uploaded imaging report.",
            uploaded_by_caregiver_id=caregiver_id,
        )
        db.add_all([document, unprocessed_document])
        db.flush()
        db.add(EvidenceUpload(
            evidence_id=unprocessed_document.id,
            filename="imaging-report.pdf",
            mime_type="application/pdf",
            size_bytes=128,
            sha256=(suffix + "a" * 64)[:64],
            content=b"%PDF-1.4",
        ))
        db.add(CaptureAnalysis(
            person_id=person_id,
            caregiver_id=caregiver_id,
            source_evidence_id=document.id,
            source_text="Extracted discharge summary.",
            extraction_status="available",
            candidates={
                "kind": "document_extraction_v1",
                "document_intelligence": {
                    "observations": [{
                        "subject": "follow-up",
                        "observation": "Review with clinician",
                        "review_status": "pending_review",
                        "source_quote": "Review with clinician.",
                    }],
                    "visible_candidate_indexes": [0],
                    "candidate_overflow": False,
                    "unprocessed_page_numbers": [],
                    "unreadable_page_numbers": [],
                },
            },
        ))
        db.commit()

    response = client.get("/api/v1/open-loops/attention-queue", headers=headers)
    assert response.status_code == 200, response.text
    queue = response.json()
    daily_items = [item for item in queue["items"] if item["source"] == "daily_care_review"]
    document_items = [item for item in queue["items"] if item["source"] == "document_review"]
    assert len(daily_items) == 1
    assert daily_items[0]["source_record_id"] == current_event.id
    assert daily_items[0]["pending_candidate_count"] == 1
    assert len(document_items) == 2
    assert any(item["attention_state"] == "awaiting_review" for item in document_items)
    assert any(item["workflow_status"] == "not_started" for item in document_items)
    assert queue["sources"]["daily_care"]["count"] == 1
    assert queue["sources"]["documents"]["count"] == 2

