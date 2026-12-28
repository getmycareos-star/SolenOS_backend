"""PostgreSQL acceptance for durable, caregiver-isolated adaptation state."""
import os
import uuid
import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

DATABASE_URL = os.getenv("DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="requires migrated PostgreSQL DATABASE_URL")

from app.main import app
from app.models.caregiver_adaptation import CaregiverAdaptationEvent, CaregiverAdaptationProfile, CaregiverAdaptationRevision
from app.models.caregiver_intelligence import CaregiverProfile, CaregiverResponsibility, CaregiverHandoff
from app.models.care import Caregiver
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.anonymous_session import AnonymousSession
from app.core.caregiver_enums import ResponsibilityStatus, ResponsibilityAcceptanceStatus, HandoffAcceptanceStatus
from app.models.collaboration import ConsentRecord
from app.models.learning_system import ProductUsageEvent
from app.services.caregiver_intelligence import CaregiverIntelligenceService

engine = create_engine(DATABASE_URL, pool_pre_ping=True) if DATABASE_URL else None
Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False) if engine else None


def test_adaptation_is_durable_versioned_and_caregiver_scoped():
    inspector = inspect(engine)
    assert inspector.has_table("caregiver_adaptation_profiles")
    assert inspector.has_table("caregiver_adaptation_events")
    assert inspector.has_table("caregiver_adaptation_revisions")
    assert inspector.has_table("caregiver_availability_reports")
    assert inspector.has_table("caregiver_workflow_baselines")
    assert inspector.has_table("caregiver_responsibility_time_estimates")
    assert inspector.has_table("caregiver_appointment_coverage_events")
    handoff_columns = {item["name"] for ite
…[1 chars truncated — re-run with head/grep/tail for full output]…
ext(row for row in coordination.json()["respite_requests"] if row["id"] == expired_handoff_id)
    assert expired_respite["is_expired"] is True
    assert expired_respite["can_respond"] is False
    declined_respite = next(
        row for row in coordination.json()["respite_requests"]
        if row["status"] == "rejected"
    )
    assert declined_respite["is_expired"] is False
    failed_respite = next(
        row for row in coordination.json()["respite_requests"]
        if row["id"] == failed_handoff_id
    )
    assert failed_respite["status"] == "failed"
    assert failed_respite["outcome"] == "recipient_reported_not_delivered"
    assert failed_respite["failure_reason"] == "Recipient reports the replacement caregiver did not arrive."
    assert failed_respite["is_completed"] is False
    assert failed_respite["failed_by_current_caregiver"] is False
    capacity = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence",
        headers=headers,
    )
    assert capacity.status_code == 200, capacity.text
    care_coordination = capacity.json()["care_coordination"]
    assert care_coordination["respite_support"]["outgoing_pending"] == 1
    assert care_coordination["respite_support"]["expired_uncompleted"] == 1
    assert care_coordination["respite_support"]["declined"] == 1
    assert care_coordination["handoffs"]["pending_outgoing"] == 0
    assert capacity.json()["care_demand_reconciliation"]["respite_support"]["outgoing_pending"] == 1

    with Session() as db:
        db.execute(text(
            "SELECT set_config('app.current_person_id', :person_id, true), "
            "set_config('app.current_caregiver_id', :caregiver_id, true)"
        ), {"person_id": session["person"]["id"], "caregiver_id": target_caregiver_id})
        service = CaregiverIntelligenceService(db)
        accepted = service.accept_handoff(
            requested.json()["id"],
            person_id=session["person"]["id"],
            accepting_caregiver_id=target_profile_id,
        )
        assert accepted is not None
        assert accepted.acceptance_status == HandoffAcceptanceStatus.ACCEPTED
        completed = service.complete_handoff(
            requested.json()["id"],
            "The assigned caregiver reports the planned respite support was provided.",
            person_id=session["person"]["id"],
            completing_caregiver_id=target_profile_id,
            completing_session_caregiver_id=target_caregiver_id,
        )
        assert completed is not None
        assert completed.is_completed is True
    completed_coordination = client.get(
        "/api/v1/caregiver/adaptation/appointment-coverage/coordination",
        headers=headers,
    )
    completed_respite = next(
        row for row in completed_coordination.json()["respite_requests"]
        if row["id"] == requested.json()["id"]
    )
    assert completed_respite["is_completed"] is True
    completed_capacity = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence",
        headers=headers,
    )
    assert completed_capacity.json()["care_coordination"]["respite_support"]["outgoing_completed_reported"] == 1

    self_request = client.post(
        "/api/v1/caregiver/adaptation/respite-requests",
        headers=headers,
        json={
            **request_payload,
            "caregiver_profile_id": session["caregiver"]["profile_id"],
        },
    )
    assert self_request.status_code == 422

    past_request = client.post(
        "/api/v1/caregiver/adaptation/respite-requests",
        headers=headers,
        json={
            **request_payload,
            "effective_time": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
        },
    )
    assert past_request.status_code == 422

    with Session() as db:
        db.execute(text(
            "SELECT set_config('app.current_person_id', :person_id, true), "
            "set_config('app.current_caregiver_id', :caregiver_id, true)"
        ), {"person_id": session["person"]["id"], "caregiver_id": session["caregiver"]["id"]})
        target_grant = db.query(CaregiverAccessGrant).filter(
            CaregiverAccessGrant.person_id == session["person"]["id"],
            CaregiverAccessGrant.caregiver_id == target_caregiver_id,
        ).first()
        target_grant.permissions = ["view_lcr"]
        db.commit()
    target_without_handoff_permission = client.post(
        "/api/v1/caregiver/adaptation/respite-requests",
        headers=headers,
        json=request_payload,
    )
    assert target_without_handoff_permission.status_code == 404


def test_appointment_coverage_requires_explicit_proposal_and_caregiver_acceptance():
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Appointment coverage recipient", "caregiver_name": "Appointment caregiver"},
    )
    assert created.status_code == 201, created.text
    session = created.json()
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    appointment = client.post(
        "/api/v1/appointments",
        headers=headers,
        json={
            "person_id": session["person"]["id"],
            "title": "Specialist visit",
            "scheduled_at": None,
            "created_by_caregiver_id": session["caregiver"]["id"],
        },
    )
    assert appointment.status_code == 200, appointment.text
    appointment_id = appointment.json()["id"]
    assert appointment.json()["status"] == "date_unknown"
    before_assignment = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence", headers=headers,
    )
    assert before_assignment.status_code == 200, before_assignment.text
    assert before_assignment.json()["care_coordination"]["appointment_coverage"]["in_scope"] == 0
    coordination_before = client.get(
        "/api/v1/caregiver/adaptation/appointment-coverage/coordination",
        headers=headers,
    )
    assert coordination_before.status_code == 200, coordination_before.text
    appointment_before = next(row for row in coordination_before.json()["items"] if row["appointment_id"] == appointment_id)
    assert appointment_before["coverage_status"] == "no_explicit_coverage_record"
    assert any(option["caregiver_profile_id"] == session["caregiver"]["profile_id"] for option in coordination_before.json()["caregiver_options"])

    future_proposal = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{appointment_id}/coverage",
        headers=headers,
        json={
            "caregiver_profile_id": session["caregiver"]["profile_id"],
            "coverage_role": "attend",
            "timezone": "America/Chicago",
            "effective_from": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        },
    )
    assert future_proposal.status_code == 422

    proposed = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{appointment_id}/coverage",
        headers=headers,
        json={
            "caregiver_profile_id": session["caregiver"]["profile_id"],
            "coverage_role": "attend",
            "timezone": "America/Chicago",
        },
    )
    assert proposed.status_code == 201, proposed.text
    assert proposed.json()["status"] == "proposed"

    before_acceptance = client.get(
        "/api/v1/caregiver/adaptation/appointment-coverage", headers=headers,
    )
    assert before_acceptance.status_code == 200, before_acceptance.text
    item = next(row for row in before_acceptance.json()["items"] if row["appointment_id"] == appointment_id)
    assert item["status"] == "proposed"
    assert item["scheduled_at"] is None
    pending_capacity = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence", headers=headers,
    )
    assert pending_capacity.status_code == 200
    assert pending_capacity.json()["care_coordination"]["appointment_coverage"]["pending"] == 1
    assert pending_capacity.json()["care_coordination"]["appointment_coverage"]["accepted"] == 0
    pending_demand = pending_capacity.json()["care_demand_reconciliation"]
    assert pending_demand["pending_appointment_coverage"] == 1
    assert pending_demand["unresolved_coverage_signal"] is True
    pending_coordination = client.get(
        "/api/v1/caregiver/adaptation/appointment-coverage/coordination",
        headers=headers,
    )
    pending_item = next(row for row in pending_coordination.json()["items"] if row["appointment_id"] == appointment_id)
    assert pending_item["coverage_status"] == "awaiting_confirmation"
    assert pending_item["coverage_records"][0]["status"] == "proposed"

    accepted = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{appointment_id}/coverage/{proposed.json()['id']}/respond",
        headers=headers,
        json={"decision": "accepted", "timezone": "America/Chicago"},
    )
    assert accepted.status_code == 201, accepted.text
    capacity = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence", headers=headers,
    )
    assert capacity.status_code == 200, capacity.text
    appointment_summary = capacity.json()["care_coordination"]["appointment_coverage"]
    assert appointment_summary["accepted"] == 1
    assert appointment_summary["pending"] == 0
    accepted_demand = capacity.json()["care_demand_reconciliation"]
    assert accepted_demand["accepted_appointment_coverage_count_as_demand"] == 1
    assert appointment_summary["appointments_with_unknown_time"] == 1
    accepted_coordination = client.get(
        "/api/v1/caregiver/adaptation/appointment-coverage/coordination",
        headers=headers,
    )
    accepted_item = next(row for row in accepted_coordination.json()["items"] if row["appointment_id"] == appointment_id)
    assert accepted_item["coverage_status"] == "some_coverage_accepted"
    assert accepted_item["coverage_records"][0]["status"] == "accepted"

    transport_proposed = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{appointment_id}/coverage",
        headers=headers,
        json={
            "caregiver_profile_id": session["caregiver"]["profile_id"],
            "coverage_role": "transport",
            "timezone": "America/Chicago",
        },
    )
    assert transport_proposed.status_code == 201, transport_proposed.text
    transport_accepted = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{appointment_id}/coverage/{transport_proposed.json()['id']}/respond",
        headers=headers,
        json={"decision": "accepted", "timezone": "America/Chicago"},
    )
    assert transport_accepted.status_code == 201, transport_accepted.text
    transport_completed = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{appointment_id}/coverage/{transport_accepted.json()['id']}/complete",
        headers=headers,
        json={},
    )
    assert transport_completed.status_code == 201, transport_completed.text
    assert transport_completed.json()["completion_evidence_status"] == "caregiver_reported_not_independently_verified"
    duplicate_completion = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{appointment_id}/coverage/{transport_accepted.json()['id']}/complete",
        headers=headers,
        json={},
    )
    assert duplicate_completion.status_code == 409
    completed_coordination = client.get(
        "/api/v1/caregiver/adaptation/appointment-coverage/coordination",
        headers=headers,
    )
    completed_item = next(row for row in completed_coordination.json()["items"] if row["appointment_id"] == appointment_id)
    assert any(row["status"] == "completed" for row in completed_item["coverage_records"])

    future_appointment = client.post(
        "/api/v1/appointments",
        headers=headers,
        json={
            "person_id": session["person"]["id"],
            "title": "Future specialist visit",
            "scheduled_at": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
            "scheduled_at_timezone": "UTC",
            "created_by_caregiver_id": session["caregiver"]["id"],
        },
    )
    assert future_appointment.status_code == 200, future_appointment.text
    future_appointment_id = future_appointment.json()["id"]
    future_role = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{future_appointment_id}/coverage",
        headers=headers,
        json={
            "caregiver_profile_id": session["caregiver"]["profile_id"],
            "coverage_role": "attend",
            "timezone": "America/Chicago",
        },
    )
    assert future_role.status_code == 201, future_role.text
    future_accepted = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{future_appointment_id}/coverage/{future_role.json()['id']}/respond",
        headers=headers,
        json={"decision": "accepted", "timezone": "America/Chicago"},
    )
    assert future_accepted.status_code == 201, future_accepted.text
    premature_completion = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{future_appointment_id}/coverage/{future_accepted.json()['id']}/complete",
        headers=headers,
        json={},
    )
    assert premature_completion.status_code == 409

    withdrawn = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{appointment_id}/coverage/{accepted.json()['id']}/withdraw",
        headers=headers,
        json={},
    )
    assert withdrawn.status_code == 201, withdrawn.text
    after_withdrawal = client.get(
        "/api/v1/caregiver/adaptation/appointment-coverage", headers=headers,
    )
    assert after_withdrawal.status_code == 200, after_withdrawal.text
    withdrawn_item = next(row for row in after_withdrawal.json()["items"] if row["appointment_id"] == appointment_id)
    assert withdrawn_item["status"] == "withdrawn"

    with pytest.raises(DBAPIError):
        with engine.begin() as connection:
            connection.execute(
                text(
                    "SELECT set_config('app.current_person_id', :person_id, true), "
                    "set_config('app.current_caregiver_id', :caregiver_id, true)"
                ),
                {"person_id": session["person"]["id"], "caregiver_id": session["caregiver"]["id"]},
            )
            connection.execute(
                text("UPDATE caregiver_appointment_coverage_events SET provenance = 'tampered' WHERE id = :id"),
                {"id": proposed.json()["id"]},
            )


def test_joint_responsibility_requires_explicit_personal_time_allocation():
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Joint workload recipient", "caregiver_name": "Joint workload caregiver"},
    )
    assert created.status_code == 201, created.text
    session = created.json()
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    responsibility = client.post(
        "/api/v1/caregiver-responsibilities",
        headers=headers,
        json={
            "person_id": session["person"]["id"],
            "caregiver_id": session["caregiver"]["id"],
            "responsibility_type": "Shared evening supervision",
            "effective_start": datetime.now(timezone.utc).isoformat(),
            "status": "joint",
            "acceptance_status": "explicit",
            "assignment_source": "caregiver_self_reported",
            "is_joint": True,
        },
    )
    assert responsibility.status_code == 200, responsibility.text
    responsibility_id = responsibility.json()["id"]
    base_payload = {
        "estimated_minutes_per_occurrence": 60,
        "estimated_occurrences_per_week": 7,
        "intensity_level": "high",
        "timezone": "America/Chicago",
    }
    missing_allocation = client.post(
        f"/api/v1/caregiver/adaptation/responsibilities/{responsibility_id}/time-estimates",
        headers=headers,
        json=base_payload,
    )
    assert missing_allocation.status_code == 422
    invalid_intensity = client.post(
        f"/api/v1/caregiver/adaptation/responsibilities/{responsibility_id}/time-estimates",
        headers=headers,
        json={**base_payload, "allocation_percent": 25, "intensity_level": "extreme"},
    )
    assert invalid_intensity.status_code == 422
    invalid_allocation = client.post(
        f"/api/v1/caregiver/adaptation/responsibilities/{responsibility_id}/time-estimates",
        headers=headers,
        json={**base_payload, "allocation_percent": 125},
    )
    assert invalid_allocation.status_code == 422
    allocated = client.post(
        f"/api/v1/caregiver/adaptation/responsibilities/{responsibility_id}/time-estimates",
        headers=headers,
        json={**base_payload, "allocation_percent": 25},
    )
    assert allocated.status_code == 201, allocated.text
    assert allocated.json()["estimated_weekly_minutes"] == 420
    assert allocated.json()["allocation_percent"] == 25
    assert allocated.json()["allocated_weekly_minutes"] == 105
    assert allocated.json()["intensity_level"] == "high"
    itemized = client.get(
        "/api/v1/caregiver/adaptation/responsibility-time-estimates",
        headers=headers,
    )
    assert itemized.status_code == 200, itemized.text
    item = next(row for row in itemized.json()["items"] if row["responsibility_id"] == responsibility_id)
    assert item["joint_allocation"] == "reported"
    assert item["estimate"]["allocated_weekly_minutes"] == 105
    assessment = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence",
        headers=headers,
    )
    assert assessment.status_code == 200, assessment.text
    capacity_load = assessment.json()["care_coordination"]["authenticated_caregiver_responsibilities"]
    assert capacity_load["known_task_weekly_minutes"] == 105
    assert capacity_load["reported_intensity_responsibilities"] == 1
    assert capacity_load["reported_intensity_by_level"]["high"] == 1
    assert capacity_load["reported_intensity_weekly_task_minutes_by_level"]["high"] == 105
