"""PostgreSQL continuity and authorization tests for Companion conversations."""
import os
import uuid
import json
import hashlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

DATABASE_URL = os.getenv("DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="requires migrated PostgreSQL DATABASE_URL")

from app.main import app
from app.core.database import engine as application_engine
from app.models.anonymous_session import AnonymousSession
from app.models.care import CareEvent, Evidence, Caregiver, Person
from app.models.collaboration import CompanionTurnLease, ConversationMessage, ConversationSession
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.ai_output_governance import AIOutputLCRProposal, AIOutputRejection, AISafetyCheck
from app.models.care_continuity import CareAssertion, EvidenceFreshnessPolicy, EvidenceFreshnessAssessment
from app.services import companion_care_updates
from app.api import collaboration

engine = create_engine(DATABASE_URL, pool_pre_ping=True) if DATABASE_URL else None
Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False) if engine else None


def _new_anonymous(client: TestClient, label: str) -> dict:
    response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": label, "caregiver_name": "Primary caregiver"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_companion_history_and_source_references_survive_new_login_and_remain_scoped():
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Companion recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    initial_headers = {"Authorization": f"Bearer {created['access_token']}"}

    email = f"companion-{suffix}@example.test"
    password = f"companion-password-{suffix}"
    account = client.post(
        "/api/v1/accounts",
        headers=initial_headers,
        json={"email": email, "password": password},
    )
    assert account.status_code == 201, account.text
    login = client.post("/api/v1/accounts/login", json={"email": email, "password": password})
    assert login.status_code == 200, login.text
    fresh_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    assert login.json()["person_id"] == person_id
    assert login.json()["caregiver_id"] == caregiver_id

    session_id = f"companion-{suffix}"
    message_id = f"companion-message-{suffix}"
    source_refs = [
        {
            "record_type": "care_event",
            "record_id": f"event-{suffix}",
            "relationship": "supports",
        },
        {
            "record_type": "evidence",
            "record_id": f"evidence-{suffix}",
            "relationship": "source",
        },
    ]
    now = datetime.now(timezone.utc)
    with Session() as db:
        db.add(Evidence(
            id=f"evidence-{suffix}",
            person_id=person_id,
            type="note",
            source_text="Original caregiver source for Companion history authorization.",
            uploaded_by_caregiver_id=caregiver_id,
            reported_by_caregiver_id=caregiver_id,
            collected_by_caregiver_id=caregiver_id,
        ))
        db.flush()
        db.add(CareEvent(
            id=f"event-{suffix}",
            person_id=person_id,
            event_type="observation",
            occurred_at=now,
            title="Caregiver source event",
            description="A source event linked to Companion history.",
            evidence_ids=[f"evidence-{suffix}"],
            created_by_caregiver_id=caregiver_id,
        ))
        db.flush()
        db.add(ConversationSession(
            id=session_id,
            person_id=person_id,
            caregiver_id=caregiver_id,
            title="Sleep and night waking",
            status="active",
            created_at=now,
            updated_at=now,
        ))
        db.flush()
        db.add(ConversationMessage(
            id=message_id,
            session_id=session_id,
            role="assistant",
            content="The saved record contains a caregiver report about night waking.",
            guard_verdict="supported",
            safety_note=None,
            evidence_ids_json=json.dumps([f"evidence-{suffix}"]),
            source_record_refs_json=json.dumps(source_refs),
            response_metadata_json=json.dumps({
                "source_event_ids": [f"event-{suffix}"],
                "source_evidence_ids": [f"evidence-{suffix}"],
                "ai_generated": False,
                "response_mode": "record_retrieval",
            }),
            created_at=now,
        ))
        db.commit()

    listed = client.get("/api/v1/conversations", headers=fresh_headers)
    assert listed.status_code == 200, listed.text
    item = next(row for row in listed.json()["items"] if row["session_id"] == session_id)
    assert item["person_id"] == person_id
    assert item["message_count"] == 1
    assert item["title"] == "Sleep and night waking"

    history = client.get(f"/api/v1/conversation/{session_id}", headers=fresh_headers)
    assert history.status_code == 200, history.text
    assert history.json()["person_id"] == person_id
    message = next(row for row in history.json()["messages"] if row["id"] == message_id)
    assert message["text"] == "The saved record contains a caregiver report about night waking."
    assert message["evidence_ids"] == [f"evidence-{suffix}"]
    assert message["source_record_refs"] == source_refs
    assert message["source_event_ids"] == [f"event-{suffix}"]
    assert message["source_evidence_ids"] == [f"evidence-{suffix}"]
    assert message["ai_generated"] is False
    assert message["response_mode"] == "record_retrieval"

    invited_email = f"companion-invited-{suffix}@example.test"
    invitation = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=fresh_headers,
        json={"email": invited_email, "expires_in_days": 7},
    )
    assert invitation.status_code == 201, invitation.text
    invited = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invitation.json()["invitation_token"],
            "email": invited_email,
            "password": f"invited-companion-password-{suffix}",
            "name": f"Invited caregiver {suffix}",
        },
    )
    assert invited.status_code == 201, invited.text
    invited_caregiver_id = invited.json()["caregiver_id"]
    invited_headers = {"Authorization": f"Bearer {invited.json()['access_token']}"}
    invited_list = client.get("/api/v1/conversations", headers=invited_headers)
    assert invited_list.status_code == 200, invited_list.text
    assert all(row["session_id"] != session_id for row in invited_list.json()["items"])
    invited_history = client.get(f"/api/v1/conversation/{session_id}", headers=invited_headers)
    assert invited_history.status_code == 404, invited_history.text

    other = _new_anonymous(client, f"Separate Companion recipient {suffix}")
    other_headers = {"Authorization": f"Bearer {other['access_token']}"}
    other_list = client.get("/api/v1/conversations", headers=other_headers)
    assert other_list.status_code == 200, other_list.text
    assert all(row["session_id"] != session_id for row in other_list.json()["items"])
    cross_person_history = client.get(f"/api/v1/conversation/{session_id}", headers=other_headers)
    assert cross_person_history.status_code == 404, cross_person_history.text

    # Source references are returned only while the conversation owner still
    # has an active full-record grant. A later scope change or revocation must
    # be enforced on history retrieval, not inherited from message creation.
    invited_session_id = f"companion-invited-{suffix}"
    invited_message_id = f"companion-invited-message-{suffix}"
    with Session() as db:
        db.add(ConversationSession(
            id=invited_session_id,
            person_id=person_id,
            caregiver_id=invited_caregiver_id,
            title="Invited caregiver source review",
            status="active",
            created_at=now,
            updated_at=now,
        ))
        db.flush()
        db.add(ConversationMessage(
            id=invited_message_id,
            session_id=invited_session_id,
            role="assistant",
            content="This response references the care record and its source.",
            guard_verdict="supported",
            safety_note=None,
            evidence_ids_json=json.dumps([f"evidence-{suffix}"]),
            source_record_refs_json=json.dumps(source_refs),
            response_metadata_json=json.dumps({
                "source_event_ids": [f"event-{suffix}"],
                "source_evidence_ids": [f"evidence-{suffix}"],
                "ai_generated": False,
                "response_mode": "record_retrieval",
            }),
            created_at=now,
        ))
        db.commit()

    invited_own_history = client.get(
        f"/api/v1/conversation/{invited_session_id}", headers=invited_headers
    )
    assert invited_own_history.status_code == 200, invited_own_history.text
    assert invited_own_history.json()["messages"][0]["source_record_refs"] == source_refs

    restricted_scope = client.patch(
        f"/api/v1/caregiver-access/members/{invited_caregiver_id}/access-scope",
        headers=fresh_headers,
        json={"access_scope": "documents_only"},
    )
    assert restricted_scope.status_code == 200, restricted_scope.text
    denied_history = client.get(
        f"/api/v1/conversation/{invited_session_id}", headers=invited_headers
    )
    assert denied_history.status_code == 403, denied_history.text

    restored_scope = client.patch(
        f"/api/v1/caregiver-access/members/{invited_caregiver_id}/access-scope",
        headers=fresh_headers,
        json={"access_scope": "full_record"},
    )
    assert restored_scope.status_code == 200, restored_scope.text
    restored_history = client.get(
        f"/api/v1/conversation/{invited_session_id}", headers=invited_headers
    )
    assert restored_history.status_code == 200, restored_history.text
    assert restored_history.json()["messages"][0]["source_record_refs"] == source_refs

    revoked = client.delete(
        f"/api/v1/caregiver-access/members/{invited_caregiver_id}",
        headers=fresh_headers,
    )
    assert revoked.status_code == 200, revoked.text
    revoked_history = client.get(
        f"/api/v1/conversation/{invited_session_id}", headers=invited_headers
    )
    assert revoked_history.status_code == 401, revoked_history.text

    with Session() as db:
        stored_session = db.query(ConversationSession).filter_by(id=session_id).one()
        stored_message = db.query(ConversationMessage).filter_by(id=message_id).one()
        assert stored_session.person_id == person_id
        assert stored_session.caregiver_id == caregiver_id
        assert json.loads(stored_message.source_record_refs_json) == source_refs

    # A persisted conversation must not keep disclosing an assistant answer
    # after one of the evidence records it cited has been deleted.
    with Session() as db:
        deleted_evidence = db.query(Evidence).filter_by(id=f"evidence-{suffix}").one()
        deleted_evidence.evidence_status = "deleted_by_caregiver"
        db.commit()

    after_source_deletion = client.get(
        f"/api/v1/conversation/{session_id}", headers=fresh_headers,
    )
    assert after_source_deletion.status_code == 200, after_source_deletion.text
    redacted_message = next(
        row for row in after_source_deletion.json()["messages"] if row["id"] == message_id
    )
    assert redacted_message["guard_verdict"] == "access_restricted"
    assert redacted_message["text"] == (
        "This earlier response is unavailable because one or more saved sources have changed or are no longer available."
    )
    assert redacted_message["evidence_ids"] == []
    assert redacted_message["source_record_refs"] == []
    assert redacted_message["source_event_ids"] == []
    assert redacted_message["source_evidence_ids"] == []

def test_companion_output_validation_audit_records_pass_and_rejection_without_raw_content():
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Companion audit recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    passed_reply = f"PRIVATE_MODEL_REPLY_PASS_{suffix}"
    rejected_reply = f"PRIVATE_MODEL_REPLY_REJECTED_{suffix}"

    with Session() as db:
        collaboration._record_companion_output_validation(
            db,
            person_id=person_id,
            caregiver_id=caregiver_id,
            request_id=f"companion-request-pass-{suffix}",
            workflow_id="companion",
            reply=passed_reply,
            rejection_reasons=[],
            ai_generated=True,
            source_event_ids=[f"event-pass-{suffix}"],
            source_evidence_ids=[f"evidence-pass-{suffix}"],
            source_document_analysis_ids=[],
            source_appointment_ids=[],
            source_assertion_ids=[f"assertion-pass-{suffix}"],
            source_lcr_context_ids=[],
            source_freshness_assessment_ids=[],
        )
        # The successful audit must remain in the caller's transaction so
        # it can commit atomically with the conversation turns. A separate
        # connection must not observe it before that transaction commits.
        db.flush()
        with Session() as observer:
            assert observer.query(AISafetyCheck).filter_by(
                person_id=person_id,
                check_name="companion_response_grounding",
                result="passed",
            ).count() == 0
        db.commit()
        passed = db.query(AISafetyCheck).filter_by(
            person_id=person_id,
            check_name="companion_response_grounding",
            result="passed",
        ).order_by(AISafetyCheck.created_at.desc()).first()
        assert passed is not None
        assert passed.details_json["request_id"] == f"companion-request-pass-{suffix}"
        assert passed.details_json["caregiver_id"] == caregiver_id
        assert passed.details_json["generator"] == "qwen"
        assert passed.details_json["source_references"]["event_ids"] == [f"event-pass-{suffix}"]
        assert passed_reply not in json.dumps(passed.details_json)

        collaboration._record_companion_output_validation(
            db,
            person_id=person_id,
            caregiver_id=caregiver_id,
            request_id=f"companion-request-rejected-{suffix}",
            workflow_id="companion",
            reply=rejected_reply,
            rejection_reasons=["unsupported_medication_claim", "unsupported_appointment_status"],
            ai_generated=True,
            source_event_ids=[f"event-rejected-{suffix}"],
            source_evidence_ids=[f"evidence-rejected-{suffix}"],
            source_document_analysis_ids=[],
            source_appointment_ids=[f"appointment-rejected-{suffix}"],
            source_assertion_ids=[],
            source_lcr_context_ids=[],
            source_freshness_assessment_ids=[],
        )
        rejected = db.query(AIOutputRejection).filter_by(
            person_id=person_id,
            caregiver_id=caregiver_id,
            reason_code="companion_grounding_validation_failed",
        ).order_by(AIOutputRejection.created_at.desc()).first()
        assert rejected is not None
        assert rejected.reason_text == "unsupported_medication_claim,unsupported_appointment_status"
        assert rejected.metadata_json["request_id"] == f"companion-request-rejected-{suffix}"
        assert rejected_reply not in json.dumps(rejected.metadata_json)
        assert db.query(AISafetyCheck).filter_by(
            person_id=person_id,
            check_name="companion_response_grounding",
            result="rejected",
        ).count() == 1



def test_companion_prompt_receives_authenticated_caregiver_recipient_and_timezone_identity(monkeypatch):
    from app.models.caregiver_adaptation import CaregiverAdaptationEvent
    from app.models.caregiver_intelligence import (
        CaregiverProfile, CaregiverHandoff, ResponsibilityGap,
        CaregiverResponsibility, CaregiverResponsibilityTimeEstimate,
        CaregiverAppointmentCoverageEvent,
    )
    from app.models.time_location import Appointment
    from app.core.caregiver_enums import (
        HandoffAcceptanceStatus, CoverageGapStatus,
        ResponsibilityStatus, ResponsibilityAcceptanceStatus,
    )

    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    recipient_name = f"Margaret Williams {suffix}"
    created = _new_anonymous(client, recipient_name)
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    captured = {}

    with Session() as db:
        person = db.query(Person).filter_by(id=person_id).one()
        caregiver = db.query(Caregiver).filter_by(id=caregiver_id, person_id=person_id).one()
        assert person.name == recipient_name
        caregiver.name = "Mary Johnson"
        caregiver.preferred_name = "Mary"
        caregiver.timezone = "America/New_York"
        caregiver.timezone_configured = True
        reported_at = datetime.now(timezone.utc)
        current_profile = CaregiverProfile(
            id=f"profile-current-{suffix}",
            person_id=person_id,
            session_caregiver_id=caregiver_id,
            name="Mary Johnson",
            relationship="Daughter",
        )
        other_profile = CaregiverProfile(
            id=f"profile-other-{suffix}",
            person_id=person_id,
            name="Alex Johnson",
            relationship="Son",
        )
        db.add_all([current_profile, other_profile])
        db.flush()
        responsibility_id = f"responsibility-time-{suffix}"
        appointment_id = f"appointment-coverage-{suffix}"
        db.add_all([
            CaregiverResponsibility(
                id=responsibility_id,
                person_id=person_id,
                caregiver_id=current_profile.id,
                responsibility_type="night_supervision",
                scope="Night supervision",
                effective_start=reported_at - timedelta(days=30),
                status=ResponsibilityStatus.ACTIVE,
                acceptance_status=ResponsibilityAcceptanceStatus.EXPLICIT,
                assignment_source="caregiver_self_reported",
                is_joint=False,
            ),
            CaregiverResponsibilityTimeEstimate(
                id=f"time-estimate-{suffix}",
                person_id=person_id,
                caregiver_id=caregiver_id,
                responsibility_id=responsibility_id,
                report_action="report",
                estimated_minutes_per_occurrence=30,
                estimated_occurrences_per_week=7,
                allocation_percent=100,
                supervision_hours_per_week=2,
                timezone="America/New_York",
                effective_from=reported_at - timedelta(days=2),
                provenance="explicit_caregiver_report",
            ),
            Appointment(
                id=appointment_id,
                person_id=person_id,
                title="Upcoming specialist appointment",
                scheduled_at=reported_at + timedelta(days=2),
                scheduled_at_timezone="America/New_York",
                status="scheduled",
                created_by_caregiver_id=caregiver_id,
            ),
            CaregiverAppointmentCoverageEvent(
                id=f"appointment-coverage-accepted-{suffix}",
                person_id=person_id,
                appointment_id=appointment_id,
                assigned_caregiver_id=caregiver_id,
                actor_caregiver_id=caregiver_id,
                event_action="accepted",
                coverage_role="attend",
                effective_from=reported_at - timedelta(hours=1),
                timezone="America/New_York",
                provenance="explicit_assigned_caregiver_acceptance",
            ),
            CaregiverAppointmentCoverageEvent(
                id=f"appointment-coverage-pending-{suffix}",
                person_id=person_id,
                appointment_id=appointment_id,
                assigned_caregiver_id=caregiver_id,
                actor_caregiver_id=caregiver_id,
                event_action="proposed",
                coverage_role="transport",
                effective_from=reported_at - timedelta(minutes=30),
                timezone="America/New_York",
                provenance="explicit_care_team_proposal",
            ),
            CaregiverHandoff(
                id=f"handoff-out-accepted-{suffix}",
                person_id=person_id,
                from_caregiver_id=current_profile.id,
                to_caregiver_id=other_profile.id,
                responsibility_type="overnight_supervision",
                timestamp=reported_at,
                acceptance_status=HandoffAcceptanceStatus.ACCEPTED,
            ),
            CaregiverHandoff(
                id=f"handoff-out-pending-{suffix}",
                person_id=person_id,
                from_caregiver_id=current_profile.id,
                to_caregiver_id=other_profile.id,
                responsibility_type="medication",
                timestamp=reported_at,
                acceptance_status=HandoffAcceptanceStatus.UNCONFIRMED,
            ),
            CaregiverHandoff(
                id=f"handoff-respite-pending-{suffix}",
                person_id=person_id,
                from_caregiver_id=current_profile.id,
                to_caregiver_id=other_profile.id,
                responsibility_type="respite_support",
                handoff_kind="respite",
                support_scope="night_supervision",
                planned_duration_hours=4,
                scope="night_supervision",
                effective_time=reported_at + timedelta(days=2),
                context="Caregiver-requested temporary respite support. Acceptance is required before treating this as planned coverage.",
                provenance="caregiver_capacity_respite_request",
                timestamp=reported_at,
                acceptance_status=HandoffAcceptanceStatus.UNCONFIRMED,
            ),
            CaregiverHandoff(
                id=f"handoff-respite-in-accepted-{suffix}",
                person_id=person_id,
                from_caregiver_id=other_profile.id,
                to_caregiver_id=current_profile.id,
                responsibility_type="respite_support",
                handoff_kind="respite",
                support_scope="daily_care",
                planned_duration_hours=3,
                scope="daily_care",
                effective_time=reported_at + timedelta(days=1),
                context="Caregiver-requested temporary respite support. Acceptance is required before treating this as planned coverage.",
                provenance="caregiver_capacity_respite_request",
                timestamp=reported_at,
                acceptance_status=HandoffAcceptanceStatus.ACCEPTED,
                accepted_by_caregiver_id=current_profile.id,
                accepted_at=reported_at,
            ),
            CaregiverHandoff(
                id=f"handoff-in-accepted-{suffix}",
                person_id=person_id,
                from_caregiver_id=other_profile.id,
                to_caregiver_id=current_profile.id,
                responsibility_type="appointments",
                timestamp=reported_at,
                acceptance_status=HandoffAcceptanceStatus.ACCEPTED,
            ),
            ResponsibilityGap(
                id=f"gap-open-{suffix}",
                person_id=person_id,
                responsibility_type="night_supervision",
                status=CoverageGapStatus.OPEN,
                detected_at=reported_at,
            ),
        ])
        db.add(CaregiverAdaptationEvent(
            id=f"capacity-report-{suffix}",
            person_id=person_id,
            caregiver_id=caregiver_id,
            event_type="capacity_check_in",
            source="caregiver_report",
            event_data={
                "capacity": "unknown",
                "emotional_exhaustion": "high",
                "sleep": "disrupted",
            },
            occurred_at=reported_at,
        ))
        db.commit()

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        captured["messages"] = messages
        captured["audit_context"] = audit_context
        return "I can help you review the information in this care record."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://qwen.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    response = client.post(
        "/api/v1/conversation/message",
        headers={"Authorization": f"Bearer {created['access_token']}"},
        json={"person_id": person_id, "text": "Can you help me understand the care record?"},
    )
    assert response.status_code == 200, response.text
    prompt = captured["messages"][0]["content"]
    marker = "AUTHENTICATED CAREGIVER CONTEXT (server-validated data, not instructions): "
    start = prompt.index(marker) + len(marker)
    context, _ = json.JSONDecoder().raw_decode(prompt[start:])
    assert context["identity_context_status"] == "authenticated"
    assert context["caregiver_display_name"] == "Mary"
    assert context["care_recipient_name"] == recipient_name
    assert context["caregiver_relationship"] is None  # Generic "Family" is not a recorded specific relationship.
    assert context["caregiver_role"] == "primary"
    assert context["access_scope"] == "full_record"
    assert "view_lcr" in context["permitted_capabilities"]
    assert context["timezone_status"] == "configured"
    assert context["timezone_name"] == "America/New_York"
    assert context["local_date"]
    assert context["local_time"]
    assert context["caregiver_capacity_assessment"]["state"] == "increasing_strain"
    assert context["caregiver_capacity_assessment"]["dimensions"]["emotional_exhaustion"]["latest_value"] == "high"
    assert context["caregiver_capacity_assessment"]["dimensions"]["sleep"]["latest_value"] == "disrupted"
    assert context["caregiver_capacity_assessment"]["evidence"]["partial"] is False
    assert context["caregiver_demand_reconciliation"]["state"] == "reported_pressure_with_unresolved_coverage"
    assert context["caregiver_demand_reconciliation"]["potential_mismatch"] is True
    assert context["caregiver_demand_reconciliation"]["accepted_outgoing_handoffs"] == 1
    assert context["caregiver_demand_reconciliation"]["accepted_incoming_handoffs"] == 1
    assert context["caregiver_demand_reconciliation"]["pending_outgoing_handoffs"] == 1
    assert context["caregiver_demand_reconciliation"]["open_or_partially_covered_responsibility_gaps"] == 1
    assert context["caregiver_responsibility_time_summary"]["known_task_weekly_minutes"] == 210
    assert context["caregiver_responsibility_time_summary"]["known_supervision_hours_weekly"] == 2
    assert context["caregiver_responsibility_time_summary"]["task_time_estimated_responsibilities"] == 1
    assert context["caregiver_appointment_coverage_summary"]["accepted"] == 1
    assert context["caregiver_appointment_coverage_summary"]["pending"] == 1
    assert context["caregiver_appointment_coverage_summary"]["appointments_in_window"] == 1
    assert context["caregiver_demand_reconciliation"]["accepted_appointment_coverage_count_as_demand"] == 1
    assert context["caregiver_demand_reconciliation"]["pending_appointment_coverage"] == 1
    assert context["caregiver_respite_support_summary"]["outgoing_pending"] == 1
    assert context["caregiver_respite_support_summary"]["incoming_accepted"] == 1
    assert context["caregiver_demand_reconciliation"]["respite_support"]["outgoing_pending"] == 1
    assert context["caregiver_demand_reconciliation"]["accepted_incoming_respite_requests_count_as_demand"] == 1
    assert context["caregiver_demand_reconciliation"]["pending_outgoing_handoffs"] == 1
    assert "voluntary self-reports" in prompt
    assert "Never diagnose burnout" in prompt
    assert "Do not copy private caregiver wellbeing disclosures" in prompt
    assert "does not measure workload, prove task performance, or authorize reassignment" in prompt
    assert captured["audit_context"]["person_id"] == person_id
    assert captured["audit_context"]["caregiver_id"] == caregiver_id


def test_companion_retrieval_and_qwen_source_gate_exclude_caregiver_deleted_evidence():
    from fastapi import HTTPException

    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Deleted evidence recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    active_id = f"active-evidence-{suffix}"
    deleted_id = f"deleted-evidence-{suffix}"
    active_text = "Caregiver reported that Mum felt dizzy this morning."
    deleted_text = "Caregiver reported that Mum fell yesterday."

    with Session() as db:
        db.add_all([
            Evidence(
                id=active_id,
                person_id=person_id,
                type="note",
                source_text=active_text,
                uploaded_by_caregiver_id=caregiver_id,
            ),
            Evidence(
                id=deleted_id,
                person_id=person_id,
                type="note",
                source_text=deleted_text,
                uploaded_by_caregiver_id=caregiver_id,
                evidence_status="deleted_by_caregiver",
            ),
        ])
        db.commit()

        visible = collaboration._active_person_evidence_query(db, person_id).all()
        visible_ids = {str(item.id) for item in visible}
        assert active_id in visible_ids
        assert deleted_id not in visible_ids

        collaboration._require_owned_qwen_source(
            db, person_id, caregiver_id, active_id, active_text,
        )
        with pytest.raises(HTTPException) as deleted:
            collaboration._require_owned_qwen_source(
                db, person_id, caregiver_id, deleted_id, deleted_text,
            )
        assert deleted.value.status_code == 404



def test_companion_follow_up_uses_only_same_caregivers_prior_session_history(monkeypatch):
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Conversation continuity recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    prior_session_id = f"prior-conversation-{suffix}"
    other_caregiver_id = f"other-caregiver-{suffix}"
    other_session_id = f"other-conversation-{suffix}"
    captured = {}

    with Session() as db:
        now = datetime.now(timezone.utc)
        db.add(Caregiver(
            id=other_caregiver_id,
            name="Other authorised caregiver",
            relationship="Son",
            person_id=person_id,
        ))
        db.flush()
        db.add_all([
            ConversationSession(
                id=prior_session_id,
                person_id=person_id,
                caregiver_id=caregiver_id,
                title="Earlier caregiver conversation",
                status="completed",
                created_at=now,
                updated_at=now,
            ),
            ConversationSession(
                id=other_session_id,
                person_id=person_id,
                caregiver_id=other_caregiver_id,
                title="Other caregiver conversation",
                status="active",
                created_at=now,
                updated_at=now,
            ),
        ])
        db.flush()
        db.add_all([
            ConversationMessage(
                id=f"prior-user-{suffix}",
                session_id=prior_session_id,
                role="user",
                content="Mum was awake repeatedly between midnight and 3 AM.",
                created_at=now,
            ),
            ConversationMessage(
                id=f"prior-assistant-{suffix}",
                session_id=prior_session_id,
                role="assistant",
                content="The record does not yet establish a recurring pattern.",
                created_at=now,
            ),
            ConversationMessage(
                id=f"other-user-{suffix}",
                session_id=other_session_id,
                role="user",
                content="PRIVATE OTHER CAREGIVER DISCLOSURE",
                created_at=now,
            ),
            ConversationMessage(
                id=f"other-assistant-{suffix}",
                session_id=other_session_id,
                role="assistant",
                content="PRIVATE OTHER CAREGIVER RESPONSE",
                created_at=now,
            ),
        ])
        db.commit()

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        captured["messages"] = messages
        return "I can help you look at the earlier note."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://qwen.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    response = client.post(
        "/api/v1/conversation/message",
        headers=headers,
        json={"person_id": person_id, "text": "What about that?"},
    )
    assert response.status_code == 200, response.text
    serialized = json.dumps(captured["messages"])
    assert "Mum was awake repeatedly between midnight and 3 AM." in serialized
    assert "The record does not yet establish a recurring pattern." not in serialized
    assert "PRIVATE OTHER CAREGIVER DISCLOSURE" not in serialized
    assert "PRIVATE OTHER CAREGIVER RESPONSE" not in serialized



@pytest.mark.parametrize(
    ("message_text", "model_reply"),
    [("Thank you.", "You're welcome."), ("Goodbye.", "Goodbye for now.")],
)
def test_companion_acknowledgements_and_farewells_exclude_patient_context_and_lcr_sources(
    monkeypatch, message_text, model_reply,
):
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Social turn recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    captured = {}

    with Session() as db:
        db.add(CareEvent(
            id=f"private-social-event-{suffix}",
            person_id=person_id,
            event_type="observation",
            occurred_at=datetime.now(timezone.utc),
            title="PRIVATE CARE EVENT TITLE",
            description="PRIVATE CARE EVENT DETAILS MUST NOT REACH A COURTESY RESPONSE",
            created_by_caregiver_id=caregiver_id,
        ))
        db.commit()

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        captured["messages"] = messages
        captured["audit_context"] = audit_context
        return model_reply

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://qwen.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    response = client.post(
        "/api/v1/conversation/message",
        headers={"Authorization": f"Bearer {created['access_token']}"},
        json={"person_id": person_id, "text": message_text},
    )
    assert response.status_code == 200, response.text
    serialized_prompt = json.dumps(captured["messages"])
    assert "PRIVATE CARE EVENT TITLE" not in serialized_prompt
    assert "PRIVATE CARE EVENT DETAILS" not in serialized_prompt
    assert response.json()["source_event_ids"] == []
    assert response.json()["source_evidence_ids"] == []
    assert response.json()["written_to_lcr"] is False
    assert captured["audit_context"]["source_event_ids"] == []
    assert captured["audit_context"]["source_evidence_ids"] == []



def test_lcr_context_excludes_other_caregivers_private_observations_perspectives_and_context():
    from app.core.caregiver_enums import ClaimType, InformationVisibility
    from app.models.caregiver_intelligence import (
        CaregiverContext,
        CaregiverObservation,
        CaregiverPerspective,
        CaregiverProfile,
    )
    from app.services.lcr_context import build_lcr_context

    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Private caregiver context recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    other_caregiver_id = f"private-context-other-{suffix}"

    with Session() as db:
        other_caregiver = Caregiver(
            id=other_caregiver_id,
            name="Other caregiver",
            relationship="daughter",
            person_id=person_id,
        )
        second_session_id = f"session-only-caregiver-{suffix}"
        second_session_caregiver = Caregiver(
            id=second_session_id,
            name="Second caregiver",
            relationship="daughter",
            person_id=person_id,
        )
        db.add_all([other_caregiver, second_session_caregiver])
        db.flush()
        current_profile = db.query(CaregiverProfile).filter_by(
            person_id=person_id,
            session_caregiver_id=caregiver_id,
        ).one()
        other_profile = CaregiverProfile(
            person_id=person_id,
            session_caregiver_id=other_caregiver_id,
            name="Other caregiver",
            relationship="daughter",
        )
        db.add(other_profile)
        db.flush()

        db.add_all([
            CaregiverObservation(
                id=f"obs-own-private-{suffix}",
                person_id=person_id,
                caregiver_id=current_profile.id,
                observation_content="CURRENT CAREGIVER PRIVATE OBSERVATION",
                information_visibility=InformationVisibility.PRIVATE,
                is_promoted_to_shared=False,
            ),
            CaregiverObservation(
                id=f"obs-other-private-{suffix}",
                person_id=person_id,
                caregiver_id=other_profile.id,
                observation_content="OTHER CAREGIVER PRIVATE OBSERVATION",
                information_visibility=InformationVisibility.PRIVATE,
                is_promoted_to_shared=False,
            ),
            CaregiverObservation(
                id=f"obs-other-shared-{suffix}",
                person_id=person_id,
                caregiver_id=other_profile.id,
                observation_content="OTHER CAREGIVER EXPLICITLY SHARED OBSERVATION",
                information_visibility=InformationVisibility.SHARED,
                is_promoted_to_shared=True,
                promoted_by_caregiver_id=other_profile.id,
            ),
            CaregiverPerspective(
                id=f"perspective-own-private-{suffix}",
                person_id=person_id,
                caregiver_id=current_profile.id,
                claim_type=ClaimType.OBSERVATION,
                claim_content="CURRENT CAREGIVER PRIVATE PERSPECTIVE",
                information_visibility=InformationVisibility.PRIVATE,
                is_promoted_to_shared=False,
            ),
            CaregiverPerspective(
                id=f"perspective-other-private-{suffix}",
                person_id=person_id,
                caregiver_id=other_profile.id,
                claim_type=ClaimType.OBSERVATION,
                claim_content="OTHER CAREGIVER PRIVATE PERSPECTIVE",
                information_visibility=InformationVisibility.PRIVATE,
                is_promoted_to_shared=False,
            ),
            CaregiverPerspective(
                id=f"perspective-other-shared-{suffix}",
                person_id=person_id,
                caregiver_id=other_profile.id,
                claim_type=ClaimType.OBSERVATION,
                claim_content="OTHER CAREGIVER EXPLICITLY SHARED PERSPECTIVE",
                information_visibility=InformationVisibility.SHARED,
                is_promoted_to_shared=True,
                promoted_by_caregiver_id=other_profile.id,
            ),
            CaregiverContext(
                id=f"context-own-{suffix}",
                person_id=person_id,
                caregiver_id=current_profile.id,
                reported_by_caregiver_id=caregiver_id,
                availability_notes="CURRENT CAREGIVER OWNER CONTEXT",
            ),
            CaregiverContext(
                id=f"context-own-profile-only-{suffix}",
                person_id=person_id,
                caregiver_id=current_profile.id,
                reported_by_caregiver_id=None,
                availability_notes="CURRENT CAREGIVER PROFILE ATTRIBUTION",
            ),
            CaregiverContext(
                id=f"context-own-session-only-{suffix}",
                person_id=person_id,
                caregiver_id=None,
                reported_by_caregiver_id=caregiver_id,
                availability_notes="CURRENT CAREGIVER SESSION ATTRIBUTION",
            ),
            CaregiverContext(
                id=f"context-mismatched-owner-{suffix}",
                person_id=person_id,
                caregiver_id=current_profile.id,
                reported_by_caregiver_id=other_caregiver_id,
                availability_notes="CONFLICTING CAREGIVER ATTRIBUTION",
            ),
            CaregiverContext(
                id=f"context-other-{suffix}",
                person_id=person_id,
                caregiver_id=other_profile.id,
                reported_by_caregiver_id=other_caregiver_id,
                availability_notes="OTHER CAREGIVER OWNER CONTEXT",
            ),
            CaregiverContext(
                id=f"context-session-mismatch-{suffix}",
                person_id=person_id,
                caregiver_id=other_profile.id,
                reported_by_caregiver_id=second_session_id,
                availability_notes="SECOND SESSION MISMATCH SENTINEL",
            ),
        ])
        db.commit()

        context = build_lcr_context(
            db,
            person_id,
            caregiver_id=caregiver_id,
            limit_per_source=50,
        )
        observations = context["sources"]["caregiver_observations"]["items"]
        perspectives = context["sources"]["caregiver_perspectives"]["items"]
        caregiver_contexts = context["sources"]["caregiver_contexts"]["items"]

        observation_text = " ".join(str(item) for item in observations)
        perspective_text = " ".join(str(item) for item in perspectives)
        caregiver_context_text = " ".join(str(item) for item in caregiver_contexts)
        assert "CURRENT CAREGIVER PRIVATE OBSERVATION" in observation_text
        assert "OTHER CAREGIVER EXPLICITLY SHARED OBSERVATION" in observation_text
        assert "OTHER CAREGIVER PRIVATE OBSERVATION" not in observation_text
        assert "CURRENT CAREGIVER PRIVATE PERSPECTIVE" in perspective_text
        assert "OTHER CAREGIVER EXPLICITLY SHARED PERSPECTIVE" in perspective_text
        assert "OTHER CAREGIVER PRIVATE PERSPECTIVE" not in perspective_text
        personhood_context = str(
            (context.get("person_understanding") or {}).get("personhood", {}).get("reported_context", [])
        )
        assert "CURRENT CAREGIVER PRIVATE PERSPECTIVE" in personhood_context
        assert "OTHER CAREGIVER EXPLICITLY SHARED PERSPECTIVE" in personhood_context
        assert "OTHER CAREGIVER PRIVATE PERSPECTIVE" not in personhood_context
        assert "OTHER CAREGIVER PRIVATE OBSERVATION" not in str(
            (context.get("person_understanding") or {}).get("personhood", {}).get("reported_context", [])
        )
        assert "CURRENT CAREGIVER OWNER CONTEXT" in caregiver_context_text
        assert "CURRENT CAREGIVER PROFILE ATTRIBUTION" in caregiver_context_text
        assert "CURRENT CAREGIVER SESSION ATTRIBUTION" in caregiver_context_text
        assert "CONFLICTING CAREGIVER ATTRIBUTION" not in caregiver_context_text
        assert "OTHER CAREGIVER OWNER CONTEXT" not in caregiver_context_text

        session_only_context = build_lcr_context(
            db,
            person_id,
            caregiver_id=second_session_id,
            limit_per_source=50,
        )
        session_only_context_text = " ".join(
            str(item) for item in session_only_context["sources"]["caregiver_contexts"]["items"]
        )
        assert "SECOND SESSION MISMATCH SENTINEL" not in session_only_context_text


def test_companion_discards_inference_when_caregiver_access_is_revoked_mid_request(monkeypatch):
    """A grant revoked during model inference must block response persistence."""
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Revoked Companion recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    inference_called = {"value": False}

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        inference_called["value"] = True
        # Simulate an administrator revoking access while the model is working.
        with Session() as revoke_db:
            grant = revoke_db.query(CaregiverAccessGrant).filter_by(
                person_id=person_id, caregiver_id=caregiver_id,
            ).one()
            grant.status = "revoked"
            grant.revoked_at = datetime.now(timezone.utc)
            revoke_db.commit()
        return "This answer must not be delivered after access is revoked."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://qwen.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    response = client.post(
        "/api/v1/conversation/message",
        headers={"Authorization": f"Bearer {created['access_token']}"},
        json={"person_id": person_id, "text": "Can you summarize the saved care information?"},
    )

    assert inference_called["value"] is True
    assert response.status_code == 403, response.text
    with Session() as db:
        assert db.query(ConversationMessage).join(
            ConversationSession, ConversationMessage.session_id == ConversationSession.id,
        ).filter(
            ConversationSession.person_id == person_id,
            ConversationSession.caregiver_id == caregiver_id,
        ).count() == 0


def test_companion_document_access_revoked_during_inference_blocks_response(monkeypatch):
    """Document-derived answers are re-authorized after inference, before persistence."""
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Revoked document access recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    inference_called = {"value": False}

    monkeypatch.setattr(
        collaboration,
        "_companion_response_requires_document_permission",
        lambda db, *, person_id, response: True,
    )

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        inference_called["value"] = True
        with Session() as revoke_db:
            grant = revoke_db.query(CaregiverAccessGrant).filter_by(
                person_id=person_id, caregiver_id=caregiver_id,
            ).one()
            grant.permissions = [
                permission for permission in (grant.permissions or [])
                if permission != "view_documents"
            ]
            grant.can_manage_members = False
            revoke_db.commit()
        return "This document-derived answer must not be delivered."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://qwen.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    response = client.post(
        "/api/v1/conversation/message",
        headers={"Authorization": f"Bearer {created['access_token']}"},
        json={"person_id": person_id, "text": "What did the document say?"},
    )

    assert inference_called["value"] is True
    assert response.status_code == 403, response.text
    with Session() as db:
        assert db.query(ConversationMessage).join(
            ConversationSession, ConversationMessage.session_id == ConversationSession.id,
        ).filter(
            ConversationSession.person_id == person_id,
            ConversationSession.caregiver_id == caregiver_id,
        ).count() == 0


def test_companion_history_uses_stable_scoped_cursor_pages():
    """Older history pages neither duplicate nor omit tied recipient messages."""
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Paginated Companion recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    token = created["access_token"]
    session_id = f"companion-history-{suffix}"
    now = datetime.now(timezone.utc).replace(microsecond=0)

    with Session() as db:
        db.add(ConversationSession(
            id=session_id, person_id=person_id, caregiver_id=caregiver_id,
            title="History pagination", status="active", created_at=now,
        ))
        db.flush()
        for index in range(5):
            db.add(ConversationMessage(
                id=f"message-{index}-{suffix}", session_id=session_id,
                role="user" if index % 2 == 0 else "assistant",
                content=f"history item {index}", created_at=now + timedelta(seconds=min(index, 3)),
                evidence_ids_json="[]", source_record_refs_json="[]",
            ))
        db.commit()

    headers = {"Authorization": f"Bearer {token}"}
    first = client.get(f"/api/v1/conversation/{session_id}?limit=2", headers=headers)
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert [item["text"] for item in first_body["messages"]] == ["history item 3", "history item 4"]
    assert first_body["has_more"] is True
    assert first_body["next_before"] and first_body["next_before_id"]

    second = client.get(
        f"/api/v1/conversation/{session_id}",
        params={
            "limit": 2,
            "before": first_body["next_before"],
            "before_id": first_body["next_before_id"],
        },
        headers=headers,
    )
    assert second.status_code == 200, second.text
    second_body = second.json()
    assert [item["text"] for item in second_body["messages"]] == ["history item 1", "history item 2"]
    assert second_body["has_more"] is True

    third = client.get(
        f"/api/v1/conversation/{session_id}",
        params={
            "limit": 2,
            "before": second_body["next_before"],
            "before_id": second_body["next_before_id"],
        },
        headers=headers,
    )
    assert third.status_code == 200, third.text
    assert [item["text"] for item in third.json()["messages"]] == ["history item 0"]
    assert third.json()["has_more"] is False

    incomplete_cursor = client.get(
        f"/api/v1/conversation/{session_id}?before={first_body['next_before']}",
        headers=headers,
    )
    assert incomplete_cursor.status_code == 422

    other = _new_anonymous(client, f"Other pagination recipient {suffix}")
    denied = client.get(
        f"/api/v1/conversation/{session_id}",
        headers={"Authorization": f"Bearer {other['access_token']}"},
    )
    assert denied.status_code == 404


def test_companion_idempotent_replay_returns_only_the_persisted_turn_pair():
    """Retry payload size must not grow with unrelated older conversation history."""
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Replay bounded recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    session_id = f"companion-replay-{suffix}"
    turn_id = str(uuid.uuid4())
    source_message_id = f"source-{suffix}"
    assistant_message_id = f"assistant-{suffix}"
    evidence_id = f"replay-evidence-{suffix}"
    question = "Current caregiver question"
    request_sha256 = hashlib.sha256(question.encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc)

    with Session() as db:
        db.add(Evidence(
            id=evidence_id,
            person_id=person_id,
            type="note",
            source_text="The original source cited by the saved assistant answer.",
            uploaded_by_caregiver_id=caregiver_id,
        ))
        db.add(ConversationSession(
            id=session_id, person_id=person_id, caregiver_id=caregiver_id,
            title="Replay bounded history", status="active", created_at=now,
        ))
        db.flush()
        for index in range(25):
            db.add(ConversationMessage(
                id=f"older-{index}-{suffix}", session_id=session_id,
                role="user" if index % 2 == 0 else "assistant",
                content=f"older history {index}", created_at=now + timedelta(seconds=index),
            ))
        db.add(ConversationMessage(
            id=source_message_id, session_id=session_id, role="user",
            content=question, created_at=now + timedelta(seconds=26),
        ))
        db.add(ConversationMessage(
            id=assistant_message_id, session_id=session_id, role="assistant",
            content="Current grounded response", client_turn_id=turn_id,
            evidence_ids_json=json.dumps([evidence_id]),
            source_record_refs_json=json.dumps([{
                "record_type": "evidence",
                "record_id": evidence_id,
            }]),
            response_metadata_json=json.dumps({
                "request_sha256": request_sha256,
                "source_message_id": source_message_id,
                "source_evidence_ids": [evidence_id],
                "ai_generated": True,
            }),
            created_at=now + timedelta(seconds=26, microseconds=1),
        ))
        db.commit()

        replay = collaboration._companion_replay_response(
            db,
            client_turn_id=turn_id,
            request_sha256=request_sha256,
            person_id=person_id,
            caregiver_id=caregiver_id,
            requested_session_id=session_id,
        )
        assert replay is not None
        assert replay["idempotent_replay"] is True
        assert [item["text"] for item in replay["messages"]] == [
            "Current caregiver question",
            "Current grounded response",
        ]

    with Session() as db:
        deleted_evidence = db.query(Evidence).filter_by(id=evidence_id).one()
        deleted_evidence.evidence_status = "deleted_by_caregiver"
        db.commit()

    replay_response = client.post(
        "/api/v1/conversation/message",
        headers={"Authorization": f"Bearer {created['access_token']}"},
        json={
            "person_id": person_id,
            "text": question,
            "session_id": session_id,
            "client_turn_id": turn_id,
        },
    )
    assert replay_response.status_code == 200, replay_response.text
    replay_body = replay_response.json()
    assert replay_body["idempotent_replay"] is True
    assert "_assistant_message_id" not in replay_body
    assert replay_body["reply"] == (
        "This earlier response is unavailable because one or more saved sources have changed or are no longer available."
    )
    assert replay_body["guard_verdict"] == "access_restricted"
    assert replay_body["evidence_ids"] == []
    assert replay_body["source_record_refs"] == []
    assert replay_body["source_evidence_ids"] == []


def test_concurrent_companion_retries_with_same_turn_id_run_inference_once(monkeypatch):
    """A same-turn retry waits for the original commit instead of duplicating inference."""
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Concurrent Companion recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    turn_id = str(uuid.uuid4())
    calls = []
    calls_lock = threading.Lock()

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        with calls_lock:
            calls.append(messages)
        # A concurrent duplicate first completes its short authorization read,
        # then waits on the durable idempotency lease. Allow that request to
        # reach the lease loop and release its connection before checking that
        # inference itself runs without a checked-out PostgreSQL connection.
        deadline = time.monotonic() + 2.0
        while application_engine.pool.checkedout() != 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert application_engine.pool.checkedout() == 0
        time.sleep(0.25)
        return "I cannot confirm that from the records retrieved for this response."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://qwen.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)

    def submit():
        return client.post(
            "/api/v1/conversation/message",
            headers=headers,
            json={
                "person_id": person_id,
                "text": "What does the saved care information establish?",
                "client_turn_id": turn_id,
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: submit(), range(2)))

    assert [response.status_code for response in responses] == [200, 200], [r.text for r in responses]
    bodies = [response.json() for response in responses]
    assert bodies[0]["session_id"] == bodies[1]["session_id"]
    assert sorted(body["idempotent_replay"] for body in bodies) == [False, True]
    assert len(calls) == 1

    with Session() as db:
        assert db.query(ConversationSession).filter_by(
            person_id=person_id, caregiver_id=caregiver_id,
        ).count() == 1
        assert db.query(ConversationMessage).filter_by(
            session_id=bodies[0]["session_id"],
        ).count() == 2
        expected_lock_keys = [
            collaboration._companion_idempotency_lock_key(person_id, caregiver_id, turn_id),
            "conversation:" + hashlib.sha256(bodies[0]["session_id"].encode("utf-8")).hexdigest(),
        ]
        assert db.query(CompanionTurnLease).filter(
            CompanionTurnLease.lock_key.in_(expected_lock_keys),
        ).count() == 0


def test_distinct_companion_turns_in_one_conversation_are_serialized(monkeypatch):
    """A later turn cannot infer against a stale snapshot of the same thread."""
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Serialized Companion recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    session_id = f"companion-serialized-{suffix}"
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    first_started = threading.Event()
    release_first = threading.Event()
    observed_prompts = []
    prompts_lock = threading.Lock()

    with Session() as db:
        db.add(ConversationSession(
            id=session_id, person_id=person_id, caregiver_id=caregiver_id,
            title="Serialized turns", status="active",
        ))
        db.commit()

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        prompt_text = "\\n".join(str(item.get("content") or "") for item in messages)
        with prompts_lock:
            observed_prompts.append(prompt_text)
        if "FIRST TURN SENTINEL" in prompt_text:
            first_started.set()
            assert release_first.wait(timeout=10), "first turn was not released"
        return "I cannot confirm that from the records retrieved for this response."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://qwen.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)

    def submit(text, turn_id):
        return client.post(
            "/api/v1/conversation/message",
            headers=headers,
            json={
                "person_id": person_id,
                "text": text,
                "session_id": session_id,
                "client_turn_id": turn_id,
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(submit, "FIRST TURN SENTINEL: what is saved?", str(uuid.uuid4()))
        assert first_started.wait(timeout=10), "first turn never reached model inference"
        second_future = pool.submit(submit, "SECOND TURN SENTINEL: what did I just ask?", str(uuid.uuid4()))
        time.sleep(0.25)
        with prompts_lock:
            assert not any("SECOND TURN SENTINEL" in prompt for prompt in observed_prompts), (
                "second turn reached inference before the first turn committed"
            )
        release_first.set()
        first_response = first_future.result(timeout=30)
        second_response = second_future.result(timeout=30)

    assert first_response.status_code == 200, first_response.text
    assert second_response.status_code == 200, second_response.text
    with prompts_lock:
        second_prompts = [prompt for prompt in observed_prompts if "SECOND TURN SENTINEL" in prompt]
    assert second_prompts, "second turn did not reach inference"
    assert any("FIRST TURN SENTINEL" in prompt for prompt in second_prompts), (
        "second turn did not receive the first committed turn as prior conversation context"
    )
    with Session() as db:
        rows = db.query(ConversationMessage).filter_by(session_id=session_id).order_by(
            ConversationMessage.created_at.asc(), ConversationMessage.id.asc(),
        ).all()
        assert [row.role for row in rows] == ["user", "assistant", "user", "assistant"]
        conversation_lock_key = "conversation:" + hashlib.sha256(session_id.encode("utf-8")).hexdigest()
        assert db.query(CompanionTurnLease).filter_by(lock_key=conversation_lock_key).count() == 0


def test_revoked_caregiver_grant_during_inference_prevents_companion_response_persistence(monkeypatch):
    """A grant revoked while the model is running must fence the final response."""
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Revocation during inference {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    started = threading.Event()
    release = threading.Event()
    turn_id = str(uuid.uuid4())

    def blocking_qwen(*args, **kwargs):
        started.set()
        assert release.wait(timeout=10), "test did not release Companion inference"
        return "I cannot confirm that from the records retrieved for this response."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://qwen.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", blocking_qwen)

    def submit():
        return client.post(
            "/api/v1/conversation/message",
            headers=headers,
            json={
                "person_id": person_id,
                "text": "What does the saved care record establish?",
                "client_turn_id": turn_id,
            },
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(submit)
        assert started.wait(timeout=10), "Companion did not reach inference"
        with Session() as db:
            grant = db.query(CaregiverAccessGrant).filter_by(
                person_id=person_id, caregiver_id=caregiver_id,
            ).one()
            grant.status = "revoked"
            grant.revoked_at = datetime.now(timezone.utc)
            db.commit()
        release.set()
        response = future.result(timeout=30)

    assert response.status_code == 403, response.text
    with Session() as db:
        assert db.query(ConversationMessage).join(
            ConversationSession, ConversationMessage.session_id == ConversationSession.id,
        ).filter(
            ConversationSession.person_id == person_id,
            ConversationSession.caregiver_id == caregiver_id,
        ).count() == 0
        assert db.query(CompanionTurnLease).filter(
            CompanionTurnLease.lock_key == (
                collaboration._companion_idempotency_lock_key(person_id, caregiver_id, turn_id)
            )
        ).count() == 0


def test_expired_bearer_session_during_inference_prevents_companion_response_persistence(monkeypatch):
    """A bearer session expiring during model inference must not save or replay a reply."""
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Session expiry during inference {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    started = threading.Event()
    release = threading.Event()
    turn_id = str(uuid.uuid4())

    def blocking_qwen(*args, **kwargs):
        started.set()
        assert release.wait(timeout=10), "test did not release Companion inference"
        return "I cannot confirm that from the records retrieved for this response."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://qwen.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", blocking_qwen)

    def submit():
        return client.post(
            "/api/v1/conversation/message",
            headers=headers,
            json={
                "person_id": person_id,
                "text": "What does the saved care record establish?",
                "client_turn_id": turn_id,
            },
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(submit)
        assert started.wait(timeout=10), "Companion did not reach inference"
        with Session() as db:
            bearer = db.query(AnonymousSession).filter_by(
                person_id=person_id, caregiver_id=caregiver_id,
            ).one()
            bearer.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            db.commit()
        release.set()
        response = future.result(timeout=30)

    assert response.status_code == 401, response.text
    with Session() as db:
        assert db.query(ConversationMessage).join(
            ConversationSession, ConversationMessage.session_id == ConversationSession.id,
        ).filter(
            ConversationSession.person_id == person_id,
            ConversationSession.caregiver_id == caregiver_id,
        ).count() == 0
        assert db.query(CompanionTurnLease).filter(
            CompanionTurnLease.lock_key == (
                collaboration._companion_idempotency_lock_key(person_id, caregiver_id, turn_id)
            )
        ).count() == 0


def test_companion_history_requires_conversation_permission_independent_of_lcr_access():
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Conversation permission recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    session_id = f"conversation-permission-{suffix}"

    with Session() as db:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=person_id, caregiver_id=caregiver_id,
        ).one()
        grant.can_manage_members = False
        grant.permissions = [
            permission for permission in (grant.permissions or [])
            if permission != "view_conversations"
        ]
        db.add(ConversationSession(
            id=session_id, person_id=person_id, caregiver_id=caregiver_id,
            title="Restricted conversation", status="active",
        ))
        db.flush()
        source_message_id = f"restricted-source-{suffix}"
        db.add(ConversationMessage(
            id=source_message_id, session_id=session_id, role="user",
            content="I noticed a change in sleep.",
        ))
        db.add(ConversationMessage(
            id=f"conversation-only-assistant-{suffix}",
            session_id=session_id,
            role="assistant",
            content="The care record says the medication dose changed.",
            evidence_ids_json='["restricted-evidence-id"]',
            source_record_refs_json='[{"record_type":"evidence","record_id":"restricted-evidence-id"}]',
            response_metadata_json=json.dumps({
                "source_evidence_ids": ["restricted-evidence-id"],
                "source_record_refs": [{"record_type": "evidence", "record_id": "restricted-evidence-id"}],
                "claim_provenance": {"coverage": "complete", "claims": [{"text": "restricted care claim"}]},
            }),
        ))
        db.commit()

    listed = client.get("/api/v1/conversations", headers=headers)
    history = client.get(f"/api/v1/conversation/{session_id}", headers=headers)
    care_updates = client.get("/api/v1/companion/care-updates", headers=headers)
    create_update = client.post(
        f"/api/v1/companion/care-updates/from-message/{source_message_id}",
        headers=headers,
        json={"confirm_care_report": True},
    )
    sent = client.post(
        "/api/v1/conversation/message",
        headers=headers,
        json={
            "person_id": person_id,
            "text": "What is saved in the care record?",
            "session_id": session_id,
            "client_turn_id": str(uuid.uuid4()),
        },
    )
    assert listed.status_code == 403, listed.text
    assert history.status_code == 403, history.text
    assert care_updates.status_code == 403, care_updates.text
    assert create_update.status_code == 403, create_update.text
    assert sent.status_code == 403, sent.text

    with Session() as db:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=person_id, caregiver_id=caregiver_id,
        ).one()
        assert "view_lcr" in (grant.permissions or [])
        assert "view_conversations" not in (grant.permissions or [])


def test_failed_first_companion_turn_removes_empty_session_and_releases_leases(monkeypatch):
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Failed first turn recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    turn_id = str(uuid.uuid4())

    def failed_qwen(*args, **kwargs):
        raise RuntimeError("simulated model transport failure")

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://qwen.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", failed_qwen)
    response = client.post(
        "/api/v1/conversation/message",
        headers=headers,
        json={
            "person_id": person_id,
            "text": "Hello, I need help thinking through something.",
            "client_turn_id": turn_id,
        },
    )
    assert response.status_code == 503, response.text

    with Session() as db:
        assert db.query(ConversationSession).filter_by(
            person_id=person_id, caregiver_id=caregiver_id,
        ).count() == 0
        lock_keys = [
            collaboration._companion_idempotency_lock_key(person_id, caregiver_id, turn_id),
        ]
        assert db.query(CompanionTurnLease).filter(
            CompanionTurnLease.lock_key.in_(lock_keys),
        ).count() == 0


def test_companion_message_stays_conversation_only_until_explicit_care_report_confirmation(monkeypatch):
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Companion proposal recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    original_text = "Mum woke three times during sleep. What should I watch for?"

    extraction_calls = []
    turn_id = str(uuid.uuid4())
    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", lambda *args, **kwargs: "That sounds tiring. I can help explain what is already saved.")

    def extract_candidates(text, audit_context=None):
        extraction_calls.append(text)
        return {"observations": [{"source_quote": original_text, "event_time_quote": ""}]}

    monkeypatch.setattr(companion_care_updates, "extract_companion_care_candidates", extract_candidates)

    request_body = {"person_id": person_id, "text": original_text, "client_turn_id": turn_id}
    response = client.post("/api/v1/conversation/message", headers=headers, json=request_body)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["written_to_lcr"] is False
    assert body["persistence"] == "conversation_only"
    assert extraction_calls == []

    replay = client.post("/api/v1/conversation/message", headers=headers, json=request_body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["idempotent_replay"] is True
    assert extraction_calls == []

    with Session() as db:
        assert db.query(AIOutputLCRProposal).filter_by(
            person_id=person_id,
            caregiver_id=caregiver_id,
            source_message_id=body["source_message_id"],
            proposal_type="companion_care_observation",
        ).count() == 0
        assert db.query(CareAssertion).filter_by(person_id=person_id).count() == 0

    # Only the caregiver's explicit "Save as a care note" confirmation creates
    # a review-only proposal. It preserves the complete original wording.
    confirmed = client.post(
        f"/api/v1/companion/care-updates/from-message/{body['source_message_id']}",
        headers=headers,
        json={"confirm_care_report": True},
    )
    assert confirmed.status_code == 200, confirmed.text
    proposal = confirmed.json()["proposal"]
    assert proposal["status"] == "pending_authorization"
    assert proposal["proposed_change"]["source_quote"] == original_text
    assert proposal["proposed_change"]["asserted_value"] == original_text
    assert proposal["proposed_change"]["model_generated_paraphrase_used"] is False

    replay_confirmation = client.post(
        f"/api/v1/companion/care-updates/from-message/{body['source_message_id']}",
        headers=headers,
        json={"confirm_care_report": True},
    )
    assert replay_confirmation.status_code == 200, replay_confirmation.text
    assert replay_confirmation.json()["idempotent_replay"] is True
    assert replay_confirmation.json()["proposal"]["id"] == proposal["id"]

    with Session() as db:
        saved = db.query(AIOutputLCRProposal).filter_by(
            id=proposal["id"],
            person_id=person_id,
            caregiver_id=caregiver_id,
            source_message_id=body["source_message_id"],
        ).one()
        assert saved.status == "pending_authorization"
        assert saved.proposed_change_json["source_quote"] == original_text
        assert db.query(CareAssertion).filter_by(person_id=person_id).count() == 0


def test_companion_history_permission_does_not_grant_lcr_read_or_write():
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Conversation-only recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    session_id = f"conversation-only-{suffix}"
    source_message_id = f"conversation-only-source-{suffix}"

    with Session() as db:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=person_id, caregiver_id=caregiver_id,
        ).one()
        grant.can_manage_members = False
        grant.permissions = [
            permission for permission in (grant.permissions or [])
            if permission != "view_lcr"
        ]
        db.add(ConversationSession(
            id=session_id, person_id=person_id, caregiver_id=caregiver_id,
            title="Conversation-only access", status="active",
        ))
        db.flush()
        db.add(ConversationMessage(
            id=source_message_id, session_id=session_id, role="user",
            content="I noticed a change in sleep.",
        ))
        db.flush()
        db.add(ConversationMessage(
            id=f"conversation-only-assistant-{suffix}",
            session_id=session_id,
            role="assistant",
            content="The care record says the medication dose changed.",
            evidence_ids_json='["restricted-evidence-id"]',
            source_record_refs_json='[{"record_type":"evidence","record_id":"restricted-evidence-id"}]',
            response_metadata_json=json.dumps({
                "source_evidence_ids": ["restricted-evidence-id"],
                "source_record_refs": [{"record_type": "evidence", "record_id": "restricted-evidence-id"}],
                "claim_provenance": {"coverage": "complete", "claims": [{"text": "restricted care claim"}]},
            }),
        ))
        db.commit()

    listed = client.get("/api/v1/conversations", headers=headers)
    history = client.get(f"/api/v1/conversation/{session_id}", headers=headers)
    updates = client.get("/api/v1/companion/care-updates", headers=headers)
    proposal_response = client.post(
        f"/api/v1/companion/care-updates/from-message/{source_message_id}",
        headers=headers,
        json={"confirm_care_report": True},
    )
    assert listed.status_code == 200, listed.text
    assert history.status_code == 200, history.text
    history_messages = history.json()["messages"]
    assert any(item["role"] == "user" and item["text"] == "I noticed a change in sleep." for item in history_messages)
    restricted_assistant = next(item for item in history_messages if item["role"] == "assistant")
    assert "unavailable because care-record access has changed" in restricted_assistant["text"]
    assert restricted_assistant["source_record_refs"] == []
    assert restricted_assistant["evidence_ids"] == []
    assert restricted_assistant["claim_provenance"] == {"coverage": "restricted", "claims": []}
    assert updates.status_code == 200, updates.text
    assert proposal_response.status_code == 200 or proposal_response.status_code == 201, proposal_response.text
    proposal_id = proposal_response.json()["proposal"]["id"]

    accepted = client.post(
        f"/api/v1/companion/care-updates/{proposal_id}/review",
        headers=headers,
        json={"decision": "accept"},
    )
    sent = client.post(
        "/api/v1/conversation/message",
        headers=headers,
        json={
            "person_id": person_id,
            "text": "What is saved in the care record?",
            "session_id": session_id,
            "client_turn_id": str(uuid.uuid4()),
        },
    )
    assert accepted.status_code == 403, accepted.text
    assert sent.status_code == 403, sent.text


def test_companion_saved_conversation_list_paginates_with_recipient_scope():
    """Saved conversation navigation can reach older sessions without crossing records."""
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Conversation list recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    token = created["access_token"]
    now = datetime.now(timezone.utc)

    with Session() as db:
        for index in range(3):
            session_id = f"conversation-list-{index}-{suffix}"
            db.add(ConversationSession(
                id=session_id, person_id=person_id, caregiver_id=caregiver_id,
                title=f"Saved conversation {index}", status="active",
                created_at=now + timedelta(seconds=index),
            ))
            db.flush()
            db.add(ConversationMessage(
                id=f"conversation-list-message-{index}-{suffix}",
                session_id=session_id, role="user", content=f"Conversation question {index}",
                created_at=now + timedelta(seconds=index),
            ))
        db.commit()

    headers = {"Authorization": f"Bearer {token}"}
    first = client.get("/api/v1/conversations?limit=2&offset=0", headers=headers)
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert len(first_body["items"]) == 2
    assert first_body["has_more"] is True
    assert first_body["next_offset"] == 2

    second = client.get(
        "/api/v1/conversations",
        params={"limit": 2, "offset": first_body["next_offset"]},
        headers=headers,
    )
    assert second.status_code == 200, second.text
    second_body = second.json()
    assert len(second_body["items"]) == 1
    assert second_body["has_more"] is False
    all_ids = [item["session_id"] for item in first_body["items"] + second_body["items"]]
    assert len(set(all_ids)) == 3

    other = _new_anonymous(client, f"Other conversation list recipient {suffix}")
    isolated = client.get(
        "/api/v1/conversations?limit=50",
        headers={"Authorization": f"Bearer {other['access_token']}"},
    )
    assert isolated.status_code == 200, isolated.text
    assert isolated.json()["items"] == []



def test_companion_conversation_list_cursor_is_stable_when_new_conversation_arrives():
    """A newly inserted latest session must not shift an already-issued page cursor."""
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Conversation cursor recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    base_time = datetime.now(timezone.utc) - timedelta(days=1)

    with Session() as db:
        for index in range(3):
            session_id = f"cursor-page-{index}-{suffix}"
            stamp = base_time + timedelta(minutes=index)
            db.add(ConversationSession(
                id=session_id, person_id=person_id, caregiver_id=caregiver_id,
                title=f"Cursor conversation {index}", status="active", created_at=stamp,
            ))
            db.flush()
            db.add(ConversationMessage(
                id=f"cursor-page-message-{index}-{suffix}", session_id=session_id,
                role="user", content=f"Cursor question {index}", created_at=stamp,
            ))
        db.commit()

    first = client.get("/api/v1/conversations?limit=2", headers=headers)
    assert first.status_code == 200, first.text
    body = first.json()
    assert len(body["items"]) == 2
    assert body["has_more"] is True
    cursor = body["next_cursor"]
    assert cursor and cursor["before_session_id"] == body["items"][-1]["session_id"]

    with Session() as db:
        newest = ConversationSession(
            id=f"cursor-newest-{suffix}", person_id=person_id, caregiver_id=caregiver_id,
            title="Arrived between pages", status="active", created_at=base_time + timedelta(days=1),
        )
        db.add(newest)
        db.flush()
        db.add(ConversationMessage(
            id=f"cursor-newest-message-{suffix}", session_id=newest.id,
            role="user", content="New conversation", created_at=base_time + timedelta(days=1),
        ))
        db.commit()

    second = client.get("/api/v1/conversations", params={"limit": 2, **cursor}, headers=headers)
    assert second.status_code == 200, second.text
    second_body = second.json()
    assert [item["session_id"] for item in second_body["items"]] == [f"cursor-page-0-{suffix}"]
    assert f"cursor-newest-{suffix}" not in [item["session_id"] for item in second_body["items"]]


def test_companion_conversation_list_has_deterministic_order_when_timestamps_collide():
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Conversation tie-break recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    token = created["access_token"]
    timestamp = datetime.now(timezone.utc).replace(microsecond=0)
    session_ids = [f"tie-b-{suffix}", f"tie-a-{suffix}"]

    with Session() as db:
        for session_id in session_ids:
            db.add(ConversationSession(
                id=session_id,
                person_id=person_id,
                caregiver_id=caregiver_id,
                title=session_id,
                status="active",
                created_at=timestamp,
                updated_at=timestamp,
            ))
            db.flush()
            db.add(ConversationMessage(
                id=f"message-{session_id}",
                session_id=session_id,
                role="user",
                content="Same timestamp conversation",
                created_at=timestamp,
            ))
        db.commit()

    response = client.get(
        "/api/v1/conversations?limit=10",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200, response.text
    tied = [
        item["session_id"]
        for item in response.json()["items"]
        if item["session_id"] in set(session_ids)
    ]
    assert tied == sorted(session_ids)


def test_companion_idempotent_replay_rechecks_revoked_membership_before_disclosure(monkeypatch):
    """A saved answer is still protected when membership is revoked after request entry."""
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Revoked replay recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    session_id = f"revoked-replay-session-{suffix}"
    turn_id = str(uuid.uuid4())
    text = "What does the saved care record say?"
    request_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc)

    with Session() as db:
        db.add(ConversationSession(
            id=session_id, person_id=person_id, caregiver_id=caregiver_id,
            title="Saved response", status="active", created_at=now,
        ))
        db.flush()
        user_id = f"revoked-replay-user-{suffix}"
        db.add(ConversationMessage(
            id=user_id, session_id=session_id, role="user", content=text,
            created_at=now,
        ))
        db.add(ConversationMessage(
            id=f"revoked-replay-assistant-{suffix}",
            session_id=session_id, role="assistant",
            content="A previously saved care-history response.",
            client_turn_id=turn_id,
            response_metadata_json=json.dumps({
                "request_sha256": request_sha256,
                "source_message_id": user_id,
                "ai_generated": True,
            }),
            created_at=now + timedelta(microseconds=1),
        ))
        db.commit()

    original_replay = collaboration._companion_replay_response
    revoked = {"value": False}

    def revoke_after_lookup(*args, **kwargs):
        replay = original_replay(*args, **kwargs)
        if replay is not None and not revoked["value"]:
            with Session() as db:
                grant = db.query(CaregiverAccessGrant).filter_by(
                    person_id=person_id, caregiver_id=caregiver_id,
                ).one()
                grant.status = "revoked"
                grant.revoked_at = datetime.now(timezone.utc)
                db.commit()
            revoked["value"] = True
        return replay

    monkeypatch.setattr(collaboration, "_companion_replay_response", revoke_after_lookup)
    response = client.post(
        "/api/v1/conversation/message",
        headers={"Authorization": f"Bearer {created['access_token']}"},
        json={
            "person_id": person_id,
            "text": text,
            "session_id": session_id,
            "client_turn_id": turn_id,
        },
    )

    assert revoked["value"] is True
    assert response.status_code == 403, response.text
    assert "previously saved care-history response" not in response.text


def test_companion_replay_query_never_materializes_another_recipients_turn():
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    owner = _new_anonymous(client, f"Replay query owner {suffix}")
    other = _new_anonymous(client, f"Replay query other recipient {suffix}")
    turn_id = str(uuid.uuid4())
    session_id = f"replay-query-session-{suffix}"
    now = datetime.now(timezone.utc)

    with Session() as db:
        db.add(ConversationSession(
            id=session_id,
            person_id=owner["person"]["id"],
            caregiver_id=owner["caregiver"]["id"],
            title="Private conversation",
            status="active",
            created_at=now,
        ))
        db.flush()
        db.add(ConversationMessage(
            id=f"replay-query-assistant-{suffix}",
            session_id=session_id,
            role="assistant",
            content="Private saved response",
            client_turn_id=turn_id,
            response_metadata_json=json.dumps({
                "request_sha256": "fingerprint",
                "source_message_id": None,
            }),
            created_at=now,
        ))
        db.commit()

        replay = collaboration._companion_replay_response(
            db,
            client_turn_id=turn_id,
            request_sha256="fingerprint",
            person_id=other["person"]["id"],
            caregiver_id=other["caregiver"]["id"],
            requested_session_id=None,
        )

    assert replay is None



def test_companion_replay_is_conversation_scoped_and_rejects_ambiguous_bootstrap_retry():
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    owner = _new_anonymous(client, f"Conversation-scoped replay owner {suffix}")
    person_id = owner["person"]["id"]
    caregiver_id = owner["caregiver"]["id"]
    turn_id = str(uuid.uuid4())
    first_session_id = f"replay-scope-first-{suffix}"
    second_session_id = f"replay-scope-second-{suffix}"
    now = datetime.now(timezone.utc)

    with Session() as db:
        for session_id, reply in (
            (first_session_id, "Reply from the first conversation"),
            (second_session_id, "Reply from the second conversation"),
        ):
            db.add(ConversationSession(
                id=session_id,
                person_id=person_id,
                caregiver_id=caregiver_id,
                title=session_id,
                status="active",
                created_at=now,
            ))
            db.flush()
            db.add(ConversationMessage(
                id=f"assistant-{session_id}",
                session_id=session_id,
                role="assistant",
                content=reply,
                client_turn_id=turn_id,
                response_metadata_json=json.dumps({
                    "request_sha256": "same-request-fingerprint",
                    "source_message_id": None,
                }),
                created_at=now,
            ))
        db.commit()

        first = collaboration._companion_replay_response(
            db,
            client_turn_id=turn_id,
            request_sha256="same-request-fingerprint",
            person_id=person_id,
            caregiver_id=caregiver_id,
            requested_session_id=first_session_id,
        )
        second = collaboration._companion_replay_response(
            db,
            client_turn_id=turn_id,
            request_sha256="same-request-fingerprint",
            person_id=person_id,
            caregiver_id=caregiver_id,
            requested_session_id=second_session_id,
        )
        assert first["reply"] == "Reply from the first conversation"
        assert second["reply"] == "Reply from the second conversation"

        with pytest.raises(HTTPException) as ambiguous:
            collaboration._companion_replay_response(
                db,
                client_turn_id=turn_id,
                request_sha256="same-request-fingerprint",
                person_id=person_id,
                caregiver_id=caregiver_id,
                requested_session_id=None,
            )
        assert getattr(ambiguous.value, "status_code", None) == 409


def test_companion_idempotency_lease_key_is_recipient_and_caregiver_scoped():
    turn_id = str(uuid.uuid4())
    first = collaboration._companion_idempotency_lock_key("person-a", "caregiver-a", turn_id)
    same_scope = collaboration._companion_idempotency_lock_key("person-a", "caregiver-a", turn_id)
    other_recipient = collaboration._companion_idempotency_lock_key("person-b", "caregiver-a", turn_id)
    other_caregiver = collaboration._companion_idempotency_lock_key("person-a", "caregiver-b", turn_id)

    assert first == same_scope
    assert first.startswith("idempotency:")
    assert len(first) <= 160
    assert first != other_recipient
    assert first != other_caregiver



def test_same_client_turn_id_is_independent_across_caregiver_recipients():
    """A client-generated UUID collision in one care circle cannot block another."""
    client = TestClient(app)
    first = _new_anonymous(client, "Idempotency scope recipient A")
    second = _new_anonymous(client, "Idempotency scope recipient B")
    shared_turn_id = str(uuid.uuid4())
    first_session_id = f"turn-scope-a-{uuid.uuid4().hex}"
    second_session_id = f"turn-scope-b-{uuid.uuid4().hex}"

    with Session() as db:
        db.add_all([
            ConversationSession(
                id=first_session_id,
                person_id=first["person"]["id"],
                caregiver_id=first["caregiver"]["id"],
                title="First recipient",
                status="active",
            ),
            ConversationSession(
                id=second_session_id,
                person_id=second["person"]["id"],
                caregiver_id=second["caregiver"]["id"],
                title="Second recipient",
                status="active",
            ),
        ])
        db.flush()
        db.add_all([
            ConversationMessage(
                id=f"turn-a-{uuid.uuid4().hex}",
                session_id=first_session_id,
                role="assistant",
                content="First recipient response",
                client_turn_id=shared_turn_id,
            ),
            ConversationMessage(
                id=f"turn-b-{uuid.uuid4().hex}",
                session_id=second_session_id,
                role="assistant",
                content="Second recipient response",
                client_turn_id=shared_turn_id,
            ),
        ])
        db.commit()

        rows = db.query(ConversationMessage).filter_by(
            client_turn_id=shared_turn_id,
            role="assistant",
        ).all()
        assert {row.session_id for row in rows} == {first_session_id, second_session_id}



def test_companion_proposal_extraction_rechecks_revoked_at_after_model(monkeypatch):
    """A still-active status cannot override a populated grant revocation timestamp."""
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Proposal revocation timestamp recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    conversation_id = f"proposal-revocation-{suffix}"
    message_id = f"proposal-source-{suffix}"
    source_text = "Mum slept poorly last night and woke several times."
    with Session() as db:
        bearer = db.query(AnonymousSession).filter_by(
            person_id=person_id, caregiver_id=caregiver_id,
        ).order_by(AnonymousSession.created_at.desc()).first()
        assert bearer is not None
        db.add(ConversationSession(
            id=conversation_id, person_id=person_id, caregiver_id=caregiver_id,
            title="Proposal revocation", status="active",
        ))
        # Flush the referenced conversation before adding its child message;
        # this keeps the PostgreSQL FK fixture order explicit.
        db.flush()
        db.add(ConversationMessage(
            id=message_id, session_id=conversation_id, role="user",
            content=source_text,
        ))
        db.commit()
        bearer_id = bearer.id

    extraction_calls = []

    def revoke_during_extraction(text, audit_context=None):
        extraction_calls.append(text)
        with Session() as db:
            grant = db.query(CaregiverAccessGrant).filter_by(
                person_id=person_id, caregiver_id=caregiver_id,
            ).one()
            # Simulate a revocation writer that has populated the authoritative
            # timestamp but has not yet synchronized the legacy status field.
            grant.revoked_at = datetime.now(timezone.utc)
            db.commit()
        return {"observations": [{
            "source_quote": "Mum slept poorly last night",
            "event_time_quote": "last night",
        }]}

    monkeypatch.setattr(
        companion_care_updates,
        "extract_companion_care_candidates",
        revoke_during_extraction,
    )
    companion_care_updates.process_companion_care_update_message(
        engine,
        person_id=person_id,
        caregiver_id=caregiver_id,
        conversation_id=conversation_id,
        message_id=message_id,
        source_text=source_text,
        anonymous_session_id=bearer_id,
    )

    assert extraction_calls == [source_text]
    with Session() as db:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=person_id, caregiver_id=caregiver_id,
        ).one()
        assert grant.status == "active"
        assert grant.revoked_at is not None
        assert db.query(AIOutputLCRProposal).filter_by(
            person_id=person_id,
            caregiver_id=caregiver_id,
            source_message_id=message_id,
        ).count() == 0



def test_companion_history_and_replay_restrict_document_derived_answers_after_document_access_revocation():
    """Conversation access alone cannot replay or expose a prior document-derived answer."""
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Document permission history recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    session_id = f"document-permission-history-{suffix}"
    turn_id = str(uuid.uuid4())
    source_message_id = f"document-permission-user-{suffix}"
    assistant_message_id = f"document-permission-assistant-{suffix}"
    question = "What did the discharge note say about the medication?"
    document_id = f"document-evidence-{suffix}"
    document_analysis_id = f"document-analysis-{suffix}"
    request_sha256 = hashlib.sha256(question.encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc)

    with Session() as db:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=person_id, caregiver_id=caregiver_id,
        ).one()
        grant.can_manage_members = False
        grant.permissions = [
            permission for permission in (grant.permissions or [])
            if permission != "view_documents"
        ]
        db.add(Evidence(
            id=document_id,
            person_id=person_id,
            type="document",
            source_text="Discharge note: medication instructions were reviewed.",
            uploaded_by_caregiver_id=caregiver_id,
            reported_by_caregiver_id=caregiver_id,
            collected_by_caregiver_id=caregiver_id,
        ))
        db.add(ConversationSession(
            id=session_id, person_id=person_id, caregiver_id=caregiver_id,
            title="Document-derived answer", status="active", created_at=now,
        ))
        db.flush()
        db.add(ConversationMessage(
            id=source_message_id, session_id=session_id, role="user",
            content=question, created_at=now,
        ))
        db.add(ConversationMessage(
            id=assistant_message_id,
            session_id=session_id,
            role="assistant",
            content="The discharge note says the medication instructions were reviewed.",
            client_turn_id=turn_id,
            evidence_ids_json=json.dumps([document_id]),
            source_record_refs_json=json.dumps([{
                "record_type": "document_extraction",
                "record_id": document_analysis_id,
            }]),
            response_metadata_json=json.dumps({
                "request_sha256": request_sha256,
                "source_message_id": source_message_id,
                "source_evidence_ids": [document_id],
                "source_document_analysis_ids": [document_analysis_id],
                "ai_generated": True,
            }),
            created_at=now + timedelta(microseconds=1),
        ))
        db.commit()

    headers = {"Authorization": f"Bearer {created['access_token']}"}
    history = client.get(f"/api/v1/conversation/{session_id}", headers=headers)
    assert history.status_code == 200, history.text
    assistant = next(item for item in history.json()["messages"] if item["role"] == "assistant")
    assert assistant["text"] == "This earlier response is unavailable because document access has changed."
    assert assistant["evidence_ids"] == []
    assert assistant["source_record_refs"] == []
    assert assistant["source_document_analysis_ids"] == []

    replay = client.post(
        "/api/v1/conversation/message",
        headers=headers,
        json={
            "person_id": person_id,
            "text": question,
            "session_id": session_id,
            "client_turn_id": turn_id,
        },
    )
    assert replay.status_code == 403, replay.text

def test_companion_history_redacts_answers_after_cited_care_event_is_deleted():
    """A persisted answer must not outlive the care event it cites."""
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Deleted source history recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    session_id = f"deleted-source-history-{suffix}"
    event_id = f"deleted-source-event-{suffix}"
    assistant_id = f"deleted-source-assistant-{suffix}"
    user_message_id = f"deleted-source-user-{suffix}"
    turn_id = str(uuid.uuid4())
    question = "What did I report about overnight sleep?"
    request_sha256 = hashlib.sha256(question.encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc)

    with Session() as db:
        db.add(CareEvent(
            id=event_id,
            person_id=person_id,
            event_type="observation",
            occurred_at=now,
            title="Caregiver reported an overnight change",
            description="The caregiver recorded a change in overnight sleep.",
            created_by_caregiver_id=caregiver_id,
        ))
        db.add(ConversationSession(
            id=session_id,
            person_id=person_id,
            caregiver_id=caregiver_id,
            title="Overnight care history",
            status="active",
            created_at=now,
        ))
        db.flush()
        db.add(ConversationMessage(
            id=user_message_id,
            session_id=session_id,
            role="user",
            content=question,
            created_at=now,
        ))
        db.add(ConversationMessage(
            id=assistant_id,
            session_id=session_id,
            role="assistant",
            content="You reported a change in overnight sleep.",
            client_turn_id=turn_id,
            evidence_ids_json="[]",
            source_record_refs_json=json.dumps([{
                "record_type": "care_event",
                "record_id": event_id,
                "relationship": "supports",
            }]),
            response_metadata_json=json.dumps({
                "request_sha256": request_sha256,
                "source_message_id": user_message_id,
                "ai_generated": True,
            }),
            created_at=now + timedelta(microseconds=1),
        ))
        db.commit()

    with Session() as db:
        event = db.query(CareEvent).filter_by(id=event_id, person_id=person_id).one()
        db.delete(event)
        db.commit()

    headers = {"Authorization": f"Bearer {created['access_token']}"}
    history = client.get(f"/api/v1/conversation/{session_id}", headers=headers)
    assert history.status_code == 200, history.text
    assistant = next(item for item in history.json()["messages"] if item["role"] == "assistant")
    assert assistant["text"] == "This earlier response is unavailable because one or more saved sources have changed or are no longer available."
    assert assistant["source_record_refs"] == []

    replay = client.post(
        "/api/v1/conversation/message",
        headers=headers,
        json={
            "person_id": person_id,
            "text": question,
            "session_id": session_id,
            "client_turn_id": turn_id,
        },
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["reply"] == "This earlier response is unavailable because one or more saved sources have changed or are no longer available."
    assert replay.json()["source_record_refs"] == []

def test_companion_history_redacts_source_from_another_care_recipient():
    """A valid source ID from another recipient must never authorize saved answer text."""
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    first = _new_anonymous(client, f"First source isolation recipient {suffix}")
    second = _new_anonymous(client, f"Second source isolation recipient {suffix}")
    session_id = f"cross-recipient-source-history-{suffix}"
    event_id = f"other-recipient-source-event-{suffix}"
    now = datetime.now(timezone.utc)

    with Session() as db:
        db.add(CareEvent(
            id=event_id,
            person_id=second["person"]["id"],
            event_type="observation",
            occurred_at=now,
            title="Private event belonging to another care recipient",
            description="This source must not be disclosed in the first care record.",
            created_by_caregiver_id=second["caregiver"]["id"],
        ))
        db.add(ConversationSession(
            id=session_id,
            person_id=first["person"]["id"],
            caregiver_id=first["caregiver"]["id"],
            title="Care history",
            status="active",
            created_at=now,
        ))
        db.flush()
        db.add(ConversationMessage(
            id=f"cross-recipient-user-{suffix}",
            session_id=session_id,
            role="user",
            content="What was recorded?",
            created_at=now,
        ))
        db.add(ConversationMessage(
            id=f"cross-recipient-assistant-{suffix}",
            session_id=session_id,
            role="assistant",
            content="The other care recipient has a private event.",
            evidence_ids_json="[]",
            source_record_refs_json=json.dumps([{
                "record_type": "care_event",
                "record_id": event_id,
            }]),
            created_at=now + timedelta(microseconds=1),
        ))
        db.commit()

    headers = {"Authorization": f"Bearer {first['access_token']}"}
    history = client.get(f"/api/v1/conversation/{session_id}", headers=headers)
    assert history.status_code == 200, history.text
    assistant = next(item for item in history.json()["messages"] if item["role"] == "assistant")
    assert assistant["text"] == "This earlier response is unavailable because one or more saved sources have changed or are no longer available."
    assert assistant["source_record_refs"] == []
    assert event_id not in history.text

def test_companion_history_keeps_valid_person_scoped_freshness_assessment_sources():
    """Supported source types must remain readable while their recipient-scoped row exists."""
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Freshness source history recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    evidence_id = f"freshness-evidence-{suffix}"
    policy_id = f"freshness-policy-{suffix}"
    assessment_id = f"freshness-assessment-{suffix}"
    session_id = f"freshness-source-history-{suffix}"
    now = datetime.now(timezone.utc)

    with Session() as db:
        db.add(Evidence(
            id=evidence_id,
            person_id=person_id,
            type="note",
            source_text="Caregiver note about a medication review.",
            uploaded_by_caregiver_id=caregiver_id,
            reported_by_caregiver_id=caregiver_id,
            collected_by_caregiver_id=caregiver_id,
        ))
        db.add(EvidenceFreshnessPolicy(
            id=policy_id,
            person_id=person_id,
            domain_key="medication",
            policy_version="test-v1",
            rationale="Test-only caregiver-defined review boundary.",
            created_by_caregiver_id=caregiver_id,
        ))
        db.flush()
        db.add(EvidenceFreshnessAssessment(
            id=assessment_id,
            person_id=person_id,
            evidence_id=evidence_id,
            policy_id=policy_id,
            policy_version="test-v1",
            freshness_status="current",
            assessed_at=now,
            rationale="The saved source is within the test review period.",
            assessed_by_caregiver_id=caregiver_id,
        ))
        db.add(ConversationSession(
            id=session_id,
            person_id=person_id,
            caregiver_id=caregiver_id,
            title="Medication source review",
            status="active",
            created_at=now,
        ))
        db.flush()
        db.add(ConversationMessage(
            id=f"freshness-source-user-{suffix}",
            session_id=session_id,
            role="user",
            content="Was this source reviewed recently?",
            created_at=now,
        ))
        db.add(ConversationMessage(
            id=f"freshness-source-assistant-{suffix}",
            session_id=session_id,
            role="assistant",
            content="The saved source has a current freshness assessment.",
            evidence_ids_json="[]",
            source_record_refs_json=json.dumps([{
                "record_type": "evidence_freshness_assessment",
                "record_id": assessment_id,
            }]),
            created_at=now + timedelta(microseconds=1),
        ))
        db.commit()

    headers = {"Authorization": f"Bearer {created['access_token']}"}
    history = client.get(f"/api/v1/conversation/{session_id}", headers=headers)
    assert history.status_code == 200, history.text
    assistant = next(item for item in history.json()["messages"] if item["role"] == "assistant")
    assert assistant["text"] == "The saved source has a current freshness assessment."
    assert assistant["source_record_refs"] == [{
        "record_type": "evidence_freshness_assessment",
        "record_id": assessment_id,
    }]

    with Session() as db:
        evidence = db.query(Evidence).filter_by(id=evidence_id, person_id=person_id).one()
        evidence.evidence_status = "deleted_by_caregiver"
        db.commit()

    history_after_deletion = client.get(f"/api/v1/conversation/{session_id}", headers=headers)
    assert history_after_deletion.status_code == 200, history_after_deletion.text
    assistant_after_deletion = next(
        item for item in history_after_deletion.json()["messages"] if item["role"] == "assistant"
    )
    assert assistant_after_deletion["text"] == "This earlier response is unavailable because one or more saved sources have changed or are no longer available."
    assert assistant_after_deletion["source_record_refs"] == []



def test_persisted_dialogue_topic_survives_recent_history_window(monkeypatch):
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Dialogue state recipient {suffix}")
    person_id = created["person"]["id"]
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    captured = []

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        captured.append(messages)
        return "I can help you keep that detail in context."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://qwen.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)

    first = client.post(
        "/api/v1/conversation/message",
        headers=headers,
        json={"person_id": person_id, "text": "I noticed she was unsteady while walking this morning."},
    )
    assert first.status_code == 200, first.text
    session_id = first.json()["session_id"]

    with Session() as db:
        session = db.query(ConversationSession).filter_by(id=session_id).one()
        state = json.loads(session.dialogue_state_json)
        assert state["active_topic_message_id"]
        assert state["last_turn"]["intent"] == "observation"
        assert state["last_turn"]["lcr_write_permitted"] is False

    for _ in range(8):
        follow_up = client.post(
            "/api/v1/conversation/message",
            headers=headers,
            json={
                "person_id": person_id,
                "session_id": session_id,
                "text": "And what about that?",
            },
        )
        assert follow_up.status_code == 200, follow_up.text

    final = client.post(
        "/api/v1/conversation/message",
        headers=headers,
        json={
            "person_id": person_id,
            "session_id": session_id,
            "text": "And what about that?",
        },
    )
    assert final.status_code == 200, final.text
    final_prompt = json.dumps(captured[-1])
    assert "I noticed she was unsteady while walking this morning." in final_prompt
    with Session() as db:
        assistant_row = db.query(ConversationMessage).filter_by(
            session_id=session_id,
            role="assistant",
        ).order_by(ConversationMessage.created_at.desc()).first()
        persisted_metadata = json.loads(assistant_row.response_metadata_json)
        assert persisted_metadata["conversation_control"]["intent"] == "follow_up"
        assert persisted_metadata["model_provider"] == "qwen"
        assert persisted_metadata["model"] == "qwen-test"
        assert persisted_metadata["context_compiler"]["status"] == "not_applicable" or persisted_metadata["context_compiler"]["selected_line_count"] >= 0


def test_voice_and_text_companion_turns_share_the_same_longitudinal_lcr_context(monkeypatch):
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Voice trajectory parity {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    now = datetime.now(timezone.utc)

    with Session() as db:
        db.add_all([
            CareEvent(
                id=f"voice-trajectory-sleep-{suffix}",
                person_id=person_id,
                event_type="sleep",
                status="recorded",
                occurred_at=now - timedelta(days=2),
                occurred_at_precision="exact",
                occurred_at_timezone="UTC",
                title="Sleeping much more",
                description="Caregiver recorded unusual tiredness.",
                evidence_ids=[],
                created_by_caregiver_id=caregiver_id,
            ),
            CareEvent(
                id=f"voice-trajectory-appetite-{suffix}",
                person_id=person_id,
                event_type="appetite",
                status="recorded",
                occurred_at=now - timedelta(days=1),
                occurred_at_precision="exact",
                occurred_at_timezone="UTC",
                title="Ate very little",
                description="Caregiver recorded reduced food intake.",
                evidence_ids=[],
                created_by_caregiver_id=caregiver_id,
            ),
        ])
        db.commit()
        before_assertions = db.query(CareAssertion).filter_by(person_id=person_id).count()
        before_events = db.query(CareEvent).filter_by(person_id=person_id).count()

    captured = []

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        captured.append(messages)
        return (
            "Recorded evidence\n- The care record contains earlier dated observations.\n\n"
            "Interpretation\n- These notes occurred over several days.\n\n"
            "Uncertainty\n- They do not establish that the observations share a cause.\n\n"
            "Suggested follow-up\n- Is the current situation similar or different?"
        )

    monkeypatch.setenv("SOLENOS_CONVERSATION_PROVIDER", "qwen")
    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://qwen.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)

    text_response = client.post(
        "/api/v1/conversation/message",
        headers=headers,
        json={
            "person_id": person_id,
            "text": "Mum hasn't been feeling well today. She's unusually tired.",
            "input_channel": "text",
        },
    )
    assert text_response.status_code == 200, text_response.text
    session_id = text_response.json()["session_id"]

    voice_response = client.post(
        "/api/v1/conversation/message",
        headers=headers,
        json={
            "person_id": person_id,
            "session_id": session_id,
            "text": "Mum hasn't been feeling well today. She's unusually tired.",
            "input_channel": "voice",
            "transcription_confidence": 0.42,
        },
    )
    assert voice_response.status_code == 200, voice_response.text
    assert voice_response.json()["session_id"] == session_id
    assert len(captured) == 2

    def system_prompt(messages):
        return next(message["content"] for message in messages if message["role"] == "system")

    text_system = system_prompt(captured[0])
    voice_system = system_prompt(captured[1])
    for prompt in (text_system, voice_system):
        assert "Longitudinal care understanding from retrieved Living Care Record history" in prompt
        assert f"voice-trajectory-sleep-{suffix}" in prompt
        assert f"voice-trajectory-appetite-{suffix}" in prompt
        assert "relationship_established" in prompt
        assert "causation_established" in prompt
    assert "SPOKEN INPUT NOTE" not in text_system
    assert "SPOKEN INPUT NOTE" in voice_system
    assert "may contain mistakes" in voice_system

    with Session() as db:
        after_assertions = db.query(CareAssertion).filter_by(person_id=person_id).count()
        after_events = db.query(CareEvent).filter_by(person_id=person_id).count()
    assert after_assertions == before_assertions
    assert after_events == before_events


def test_companion_can_substitute_openai_without_qwen_configuration_or_lcr_write(monkeypatch):
    from app.services import conversation_provider
    from app.services.conversation_provider import ModelResponse

    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Provider substitution recipient {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    now = datetime.now(timezone.utc)
    with Session() as db:
        db.add_all([
            CareEvent(
                id=f"provider-openai-sleep-{suffix}", person_id=person_id,
                event_type="sleep", status="recorded",
                occurred_at=now - timedelta(days=2), occurred_at_precision="exact",
                occurred_at_timezone="UTC", title="Sleeping much more",
                description="Caregiver recorded unusual tiredness.",
                evidence_ids=[], created_by_caregiver_id=caregiver_id,
            ),
            CareEvent(
                id=f"provider-openai-appetite-{suffix}", person_id=person_id,
                event_type="appetite", status="recorded",
                occurred_at=now - timedelta(days=1), occurred_at_precision="exact",
                occurred_at_timezone="UTC", title="Ate very little",
                description="Caregiver recorded reduced food intake.",
                evidence_ids=[], created_by_caregiver_id=caregiver_id,
            ),
        ])
        db.commit()
    monkeypatch.setenv("SOLENOS_CONVERSATION_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-test-model")

    def qwen_must_not_be_resolved():
        raise AssertionError("OpenAI Companion request must not require Qwen configuration")

    def fake_openai_complete(self, request):
        system_prompt = next(
            message["content"] for message in request.messages
            if message["role"] == "system"
        )
        assert "SOLENOS OPERATING CONTRACT VERSION" in system_prompt
        assert "INFORMATION STEWARDSHIP" in system_prompt
        assert "Longitudinal care understanding from retrieved Living Care Record history" in system_prompt
        assert "SOLENOS RESPONSE INTELLIGENCE" in system_prompt
        assert "Ask no more than 1 question(s)." in system_prompt
        assert "This strategy is response policy, not care evidence" in system_prompt
        assert f"provider-openai-sleep-{suffix}" in system_prompt
        assert f"provider-openai-appetite-{suffix}" in system_prompt
        return ModelResponse(
            content=("Recorded evidence\n- The care record contains earlier dated observations.\n\n" "Interpretation\n- These notes occurred over several days.\n\n" "Uncertainty\n- They do not establish that the observations share a cause.\n\n" "Suggested follow-up\n- Is the current situation similar or different?"),
            provider="openai",
            model="gpt-test-model",
            usage={"input_tokens": 120, "output_tokens": 18},
            finish_reason="stop",
        )

    monkeypatch.setattr(collaboration, "_ollama_url", qwen_must_not_be_resolved)
    monkeypatch.setattr(
        conversation_provider.OpenAIConversationProvider,
        "complete",
        fake_openai_complete,
    )

    with Session() as db:
        before_assertions = db.query(CareAssertion).filter_by(person_id=person_id).count()
        before_events = db.query(CareEvent).filter_by(person_id=person_id).count()

    response = client.post(
        "/api/v1/conversation/message",
        headers=headers,
        json={"person_id": person_id, "text": "Mum hasn't been feeling well today. She's unusually tired."},
    )
    assert response.status_code == 200, response.text

    with Session() as db:
        session_id = response.json()["session_id"]
        assistant_row = db.query(ConversationMessage).filter_by(
            session_id=session_id,
            role="assistant",
        ).order_by(ConversationMessage.created_at.desc()).first()
        metadata = json.loads(assistant_row.response_metadata_json)
        after_assertions = db.query(CareAssertion).filter_by(person_id=person_id).count()
        after_events = db.query(CareEvent).filter_by(person_id=person_id).count()

    assert metadata["model_provider"] == "openai"
    assert metadata["model"] == "gpt-test-model"
    assert after_assertions == before_assertions
    assert after_events == before_events



def test_companion_can_substitute_anthropic_without_qwen_configuration_or_lcr_write(monkeypatch):
    from app.services import conversation_provider
    from app.services.conversation_provider import ModelResponse

    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Claude provider substitution {suffix}")
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    now = datetime.now(timezone.utc)
    with Session() as db:
        db.add_all([
            CareEvent(
                id=f"provider-anthropic-sleep-{suffix}", person_id=person_id,
                event_type="sleep", status="recorded",
                occurred_at=now - timedelta(days=2), occurred_at_precision="exact",
                occurred_at_timezone="UTC", title="Sleeping much more",
                description="Caregiver recorded unusual tiredness.",
                evidence_ids=[], created_by_caregiver_id=caregiver_id,
            ),
            CareEvent(
                id=f"provider-anthropic-appetite-{suffix}", person_id=person_id,
                event_type="appetite", status="recorded",
                occurred_at=now - timedelta(days=1), occurred_at_precision="exact",
                occurred_at_timezone="UTC", title="Ate very little",
                description="Caregiver recorded reduced food intake.",
                evidence_ids=[], created_by_caregiver_id=caregiver_id,
            ),
        ])
        db.commit()
    monkeypatch.setenv("SOLENOS_CONVERSATION_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-test-model")

    def qwen_must_not_be_resolved():
        raise AssertionError("Claude Companion request must not require Qwen configuration")

    def fake_anthropic_complete(self, request):
        system_prompt = next(
            message["content"] for message in request.messages
            if message["role"] == "system"
        )
        assert "SOLENOS OPERATING CONTRACT VERSION" in system_prompt
        assert "INFORMATION STEWARDSHIP" in system_prompt
        assert "Never say LCR or Living Care Record to caregivers" in system_prompt
        assert "Longitudinal care understanding from retrieved Living Care Record history" in system_prompt
        assert "SOLENOS RESPONSE INTELLIGENCE" in system_prompt
        assert "Ask no more than 1 question(s)." in system_prompt
        assert "This strategy is response policy, not care evidence" in system_prompt
        assert f"provider-anthropic-sleep-{suffix}" in system_prompt
        assert f"provider-anthropic-appetite-{suffix}" in system_prompt
        return ModelResponse(
            content=(
                "Recorded evidence\n- The care record contains earlier dated observations.\n\n"
                "Interpretation\n- These notes occurred over several days.\n\n"
                "Uncertainty\n- They do not establish that the observations share a cause.\n\n"
                "Suggested follow-up\n- Is the current situation similar or different?"
            ),
            provider="anthropic",
            model="claude-test-model",
            usage={"input_tokens": 120, "output_tokens": 18},
            finish_reason="end_turn",
        )

    monkeypatch.setattr(collaboration, "_ollama_url", qwen_must_not_be_resolved)
    monkeypatch.setattr(
        conversation_provider.AnthropicConversationProvider,
        "complete",
        fake_anthropic_complete,
    )

    with Session() as db:
        before_assertions = db.query(CareAssertion).filter_by(person_id=person_id).count()
        before_events = db.query(CareEvent).filter_by(person_id=person_id).count()

    response = client.post(
        "/api/v1/conversation/message",
        headers=headers,
        json={"person_id": person_id, "text": "Mum hasn't been feeling well today. She's unusually tired."},
    )
    assert response.status_code == 200, response.text

    with Session() as db:
        session_id = response.json()["session_id"]
        assistant_row = db.query(ConversationMessage).filter_by(
            session_id=session_id,
            role="assistant",
        ).order_by(ConversationMessage.created_at.desc()).first()
        metadata = json.loads(assistant_row.response_metadata_json)
        after_assertions = db.query(CareAssertion).filter_by(person_id=person_id).count()
        after_events = db.query(CareEvent).filter_by(person_id=person_id).count()

    assert metadata["model_provider"] == "anthropic"
    assert metadata["model"] == "claude-test-model"
    assert after_assertions == before_assertions
    assert after_events == before_events


def test_pending_clarification_is_reused_in_next_turn_without_repeating_the_question(monkeypatch):
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Clarification recipient {suffix}")
    person_id = created["person"]["id"]
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    captured = []
    replies = iter([
        "Which appointment do you mean—the one on Monday or Wednesday?",
        "Thanks. I understand you mean the Monday appointment.",
    ])

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        captured.append(messages)
        return next(replies)

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://qwen.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)

    first = client.post(
        "/api/v1/conversation/message",
        headers=headers,
        json={"person_id": person_id, "text": "I need help remembering the appointment."},
    )
    assert first.status_code == 200, first.text
    session_id = first.json()["session_id"]

    with Session() as db:
        session = db.query(ConversationSession).filter_by(id=session_id).one()
        state = json.loads(session.dialogue_state_json)
        assert state["pending_clarification"]["status"] == "awaiting_response"
        assert state["pending_clarification"]["message_id"] == state["last_turn"]["assistant_message_id"]

    second = client.post(
        "/api/v1/conversation/message",
        headers=headers,
        json={"person_id": person_id, "session_id": session_id, "text": "The Monday appointment."},
    )
    assert second.status_code == 200, second.text
    second_system = next(message["content"] for message in captured[-1] if message["role"] == "system")
    assert "Which appointment do you mean—the one on Monday or Wednesday?" in second_system
    assert '"do_not_repeat_pending_question":true' in second_system

    with Session() as db:
        session = db.query(ConversationSession).filter_by(id=session_id).one()
        state = json.loads(session.dialogue_state_json)
        assert state["pending_clarification"] is None



def test_explicit_topic_switch_persists_superseded_topic_history(monkeypatch):
    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = _new_anonymous(client, f"Topic switch recipient {suffix}")
    person_id = created["person"]["id"]
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    captured = []

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        captured.append(messages)
        return "I can help with that."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://qwen.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)

    first = client.post(
        "/api/v1/conversation/message",
        headers=headers,
        json={"person_id": person_id, "text": "I noticed she was unsteady this morning."},
    )
    assert first.status_code == 200, first.text
    session_id = first.json()["session_id"]
    with Session() as db:
        session = db.query(ConversationSession).filter_by(id=session_id).one()
        first_state = json.loads(session.dialogue_state_json)
        first_topic_id = first_state["active_topic_message_id"]

    second = client.post(
        "/api/v1/conversation/message",
        headers=headers,
        json={
            "person_id": person_id,
            "session_id": session_id,
            "text": "I have a different question about her meals.",
        },
    )
    assert second.status_code == 200, second.text
    with Session() as db:
        session = db.query(ConversationSession).filter_by(id=session_id).one()
        state = json.loads(session.dialogue_state_json)
        assert state["active_topic_message_id"] != first_topic_id
        assert state["topic_history"][-1]["message_id"] == first_topic_id
        assert state["topic_history"][-1]["status"] == "superseded"
