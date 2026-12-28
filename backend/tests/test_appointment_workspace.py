import json
import os
from datetime import datetime, timedelta, timezone
import hashlib
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

import app.main as main_module
import app.api.appointment_workspace as appointment_workspace
from app.core.database import Base, get_db, SessionLocal as DefaultSessionLocal
from app.main import app
from app.models.anonymous_session import AnonymousSession
from app.models.appointment_workspace import AppointmentWorkspaceRecord
from app.models.care import Caregiver, CareEvent, Correction, Evidence
from app.models.collaboration import EvidenceUpload
from app.models.time_location import Appointment
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.care_continuity import EvidenceFreshnessPolicy, EvidenceFreshnessAssessment, EvidenceReviewRecord, EvidenceClaimAssessment, EvidenceCompletenessPolicy, EvidenceCompletenessAssessment, CareAssertion, CareRecordRelationship, CareStateRevision, CareDependencyReassessment
from app.models.ai_output_governance import AIOutputLCRProposal, AIOutputLCRDecision
from app.models.open_loop import OpenLoopRecord
from app.models.open_loop_intelligence import OpenLoopIntelligence

_test_postgres_url = os.environ.get("TEST_POSTGRES_URL")
if not _test_postgres_url or not _test_postgres_url.startswith(("postgresql://", "postgresql+")):
    raise RuntimeError("Appointment workspace integration tests require PostgreSQL via TEST_POSTGRES_URL.")
if make_url(_test_postgres_url).host not in {"localhost", "127.0.0.1", "::1"}:
    raise RuntimeError("Integration tests refuse non-local PostgreSQL hosts to prevent production database writes.")
TEST_SCHEMA = "appointment_workspace_" + uuid.uuid4().hex[:12]
admin_engine = create_engine(_test_postgres_url, pool_pre_ping=True)
with admin_engine.begin() as connection:
    connection.exec_driver_sql(f'CREATE S
…[1 chars truncated — re-run with head/grep/tail for full output]…
       OpenLoopRecord.source_id.like(f"{record_id}:%"),
        ).one()
        assert any(
            item.get("workspace_revision_id") == revision["id"]
            and item.get("workspace_revision_number") == 1
            and item.get("record_id") == record_id
            for item in loop.evidence
        ), "the follow-up must identify the exact immutable workspace revision that produced it"

    updated = test_client.patch(f"/api/v1/appointment-workspaces/{record_id}", headers=headers, json={
        "expected_version": 1,
        "status": "follow_up_pending",
        "change_reason": "Clarify the clinic callback owner",
        "payload": {"healthcareInteraction": {
            "type": "consultation",
            "provider": "Primary care clinician",
            "questions": [{
                "id": "revision-linked-question",
                "question": "When should the clinic call back?",
                "status": "awaiting_response",
                "owner": "Family caregiver",
                "intended_answerer_label": "Clinic",
                "intended_answerer_role": "clinic",
                "next_action": "Call the clinic if no response arrives",
            }],
        }},
    })
    assert updated.status_code == 200, updated.text
    revisions_after_update = test_client.get(
        f"/api/v1/appointment-workspaces/{record_id}/revisions",
        headers=headers,
    )
    assert revisions_after_update.status_code == 200, revisions_after_update.text
    latest_revision = revisions_after_update.json()["items"][-1]
    assert latest_revision["revision_number"] == 2
    with TestSessionLocal() as db:
        loop = db.query(OpenLoopRecord).filter(
            OpenLoopRecord.person_id == owner["person"]["id"],
            OpenLoopRecord.source_type == "appointment_workspace_follow_up",
            OpenLoopRecord.source_id.like(f"{record_id}:%"),
        ).one()
        assert any(
            item.get("workspace_revision_id") == latest_revision["id"]
            and item.get("workspace_revision_number") == 2
            for item in loop.evidence
        ), "an updated follow-up must point to the exact new workspace revision"


def test_appointment_assertion_projection_respects_canonical_lcr_currentness():
    from app.api.appointment_workspace import _appointment_assertion_integrity_projection
    from types import SimpleNamespace

    assertion = SimpleNamespace(assertion_status="accepted")
    assert _appointment_assertion_integrity_projection(
        assertion, {"dependency_currentness": "blocked", "information_status": "assertion_dependency_blocked"}
    )["currentness_status"] == "blocked"
    assert _appointment_assertion_integrity_projection(
        assertion, {"dependency_currentness": "unknown", "information_status": "assertion_dependency_currentness_unknown"}
    )["currentness_status"] == "unknown"
    assert _appointment_assertion_integrity_projection(
        assertion, {"dependency_currentness": "current", "information_status": "caregiver_reported_assertion"}
    )["currentness_status"] == "current"
    assert _appointment_assertion_integrity_projection(
        SimpleNamespace(assertion_status="withdrawn"),
        {"dependency_currentness": "current", "information_status": "caregiver_reported_assertion"},
    )["currentness_status"] == "historical"
    assert _appointment_assertion_integrity_projection(assertion, None)["currentness_status"] == "unknown"


def test_correction_invalidated_appointment_requires_explicit_dependency_review(client):
    test_client, first, _second = client
    person_id = first["person"]["id"]
    caregiver_id = first["caregiver"]["id"]
    db = TestSessionLocal()
    try:
        appointment = Appointment(
            id="appointment-correction-review",
            person_id=person_id,
            title="Clinic appointment",
            status="scheduled",
            created_by_caregiver_id=caregiver_id,
        )
        correction = Correction(
            id="correction-appointment-review",
            person_id=person_id,
            target_type="care_event",
            target_id="event-appointment-review",
            original_text="Old clinic instruction",
            corrected_text="Corrected clinic instruction",
            reason="Caregiver correction",
            caregiver_id=caregiver_id,
            processing_status="completed",
            processing_attempts=1,
        )
        db.add_all([appointment, correction])
        db.flush()
        db.add_all([
            CareStateRevision(
                person_id=person_id,
                target_type="care_events",
                target_id="event-appointment-review",
                revision_number=1,
                change_kind="created",
            ),
            CareStateRevision(
                person_id=person_id,
                target_type="care_events",
                target_id="event-appointment-review",
                revision_number=2,
                change_kind="corrected",
            ),
        ])
        db.add(CareDependencyReassessment(
            id="reassessment-appointment-review",
            person_id=person_id,
            correction_id=correction.id,
            changed_record_type="care_event",
            changed_record_id="event-appointment-review",
            dependent_type="appointment",
            dependent_id=appointment.id,
            consumer_kind="appointment",
            dependency_path=[
                {"record_type": "care_event", "record_id": "event-appointment-review"},
                {"record_type": "appointment", "record_id": appointment.id},
            ],
            prerequisite_revision_vector=[{
                "record_type": "care_event",
                "record_id": "event-appointment-review",
                "revision_table": "care_events",
                "revision_number": 1,
                "revision_status": "known",
            }],
            outcome_status="review_required",
            reason_code="prerequisite_corrected",
        ))
        db.commit()
        appointment_id = appointment.id
        created_at = appointment.created_at
        updated_at = appointment.updated_at
    finally:
        db.close()

    blocked_transition = test_client.patch(
        f"/api/v1/appointments/{appointment_id}/lifecycle",
        headers={"Authorization": f"Bearer {first['access_token']}"},
        json={"status": "completed"},
    )
    assert blocked_transition.status_code == 409, blocked_transition.text

    response = test_client.post(
        f"/api/v1/appointments/{appointment_id}/review-dependency",
        headers={"Authorization": f"Bearer {first['access_token']}"},
        json={
            "expected_revision": 1,
            "outcome": "still_valid",
            "reason": "I reviewed the corrected clinic information and this appointment remains valid.",
            "expected_created_at": created_at.isoformat(),
            "expected_updated_at": updated_at.isoformat() if updated_at else None,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "scheduled"

    db = TestSessionLocal()
    try:
        review = db.query(CareDependencyReassessment).filter_by(
            person_id=person_id,
            dependent_type="appointment",
            dependent_id=appointment_id,
            outcome_status="reviewed_current",
        ).one()
        assert review.supersedes_id == "reassessment-appointment-review"
        assert "remains valid" in review.review_rationale
        assert review.prerequisite_revision_vector == [{
            "record_type": "care_event",
            "record_id": "event-appointment-review",
            "revision_table": "care_events",
            "revision_number": 2,
            "revision_status": "known",
        }]
    finally:
        db.close()


def test_daily_intelligence_revision_vector_captures_latest_source_revisions(client):
    _test_client, first, _second = client
    person_id = first["person"]["id"]
    db = TestSessionLocal()
    try:
        db.add_all([
            CareStateRevision(
                person_id=person_id, target_type="care_events", target_id="event-vector",
                revision_number=1, change_kind="created",
            ),
            CareStateRevision(
                person_id=person_id, target_type="care_events", target_id="event-vector",
                revision_number=2, change_kind="updated",
            ),
            CareStateRevision(
                person_id=person_id, target_type="appointments", target_id="appointment-vector",
                revision_number=3, change_kind="created",
            ),
            CareStateRevision(
                person_id=person_id, target_type="care_windows", target_id="window-vector",
                revision_number=4, change_kind="created",
            ),
        ])
        db.commit()
        from app.api.v1 import _daily_intelligence_source_revision_vector
        vector = _daily_intelligence_source_revision_vector(
            db,
            person_id=person_id,
            event_ids=["event-vector"],
            appointment_ids=["appointment-vector"],
            care_window_ids=["window-vector"],
        )
        assert vector == [
            {
                "record_type": "care_event", "record_id": "event-vector",
                "revision_table": "care_events", "revision_number": 2,
                "revision_status": "known",
            },
            {
                "record_type": "appointment", "record_id": "appointment-vector",
                "revision_table": "appointments", "revision_number": 3,
                "revision_status": "known",
            },
            {
                "record_type": "care_window", "record_id": "window-vector",
                "revision_table": "care_windows", "revision_number": 4,
                "revision_status": "known",
            },
        ]
    finally:
        db.close()


def test_invalidated_appointment_workspace_requires_acknowledged_revision_and_closes_ledger(client):
    test_client, session, _ = client
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    created = test_client.post(
        "/api/v1/appointment-workspaces",
        headers=headers,
        json={
            "status": "preparation",
            "payload": {"visit_purpose": "Review corrected care instructions"},
            "change_reason": "Initial preparation",
        },
    )
    assert created.status_code == 201, created.text
    record_id = created.json()["id"]
    person_id = session["person"]["id"]
    caregiver_id = session["caregiver"]["id"]

    db = TestSessionLocal()
    try:
        correction = Correction(
            id="correction-workspace-review",
            person_id=person_id,
            target_type="care_event",
            target_id="event-workspace-review",
            original_text="Old instruction",
            corrected_text="Corrected instruction",
            reason="Caregiver correction",
            caregiver_id=caregiver_id,
            processing_status="completed",
            processing_attempts=1,
        )
        db.add(correction)
        db.flush()
        # The source changed after the dependent workspace was invalidated.
        # Rebuilding the workspace must refresh this prerequisite revision
        # vector rather than reject the caregiver's corrected revision.
        db.add_all([
            CareStateRevision(
                person_id=person_id,
                target_type="care_events",
                target_id="event-workspace-review",
                revision_number=1,
                change_kind="created",
            ),
            CareStateRevision(
                person_id=person_id,
                target_type="care_events",
                target_id="event-workspace-review",
                revision_number=2,
                change_kind="corrected",
            ),
        ])
        db.add(CareDependencyReassessment(
            id="reassessment-workspace-review",
            person_id=person_id,
            correction_id=correction.id,
            changed_record_type="care_event",
            changed_record_id="event-workspace-review",
            dependent_type="appointment_workspace_record",
            dependent_id=record_id,
            consumer_kind="appointment",
            dependency_path=[
                {"record_type": "care_event", "record_id": "event-workspace-review"},
                {"record_type": "appointment_workspace_record", "record_id": record_id},
            ],
            prerequisite_revision_vector=[{
                "record_type": "care_event",
                "record_id": "event-workspace-review",
                "revision_table": "care_events",
                "revision_number": 1,
                "revision_status": "known",
            }],
            outcome_status="review_required",
            reason_code="prerequisite_corrected",
        ))
        db.commit()
        persisted_workspace = db.query(AppointmentWorkspaceRecord).filter_by(
            id=record_id, person_id=person_id,
        ).one()
        serialized_workspace = appointment_workspace._record_out(persisted_workspace, db)
        assert serialized_workspace["dependency_reassessment_status"] == "review_required"
        assert serialized_workspace["source_freshness"]["status"] == "stale"
        assert serialized_workspace["source_freshness"]["reason"] == "care_dependency_reassessment_required"
    finally:
        db.close()

    listed = test_client.get("/api/v1/appointment-workspaces", headers=headers)
    assert listed.status_code == 200, listed.text
    listed_workspace = next(item for item in listed.json()["items"] if item["id"] == record_id)
    assert listed_workspace["dependency_reassessment_status"] == "review_required"
    assert listed_workspace["source_freshness"]["status"] == "stale"
    assert listed_workspace["source_freshness"]["reason"] == "care_dependency_reassessment_required"

    update_payload = {
        "expected_version": 1,
        "status": "preparation",
        "payload": {"visit_purpose": "Updated using the corrected care instructions"},
        "change_reason": "Reviewed the correction and rebuilt the appointment preparation",
    }
    blocked = test_client.patch(
        f"/api/v1/appointment-workspaces/{record_id}",
        headers=headers,
        json=update_payload,
    )
    assert blocked.status_code == 409, blocked.text

    reviewed = test_client.patch(
        f"/api/v1/appointment-workspaces/{record_id}",
        headers=headers,
        json={**update_payload, "dependency_review_acknowledged": True},
    )
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["version_number"] == 2

    db = TestSessionLocal()
    try:
        review = db.query(CareDependencyReassessment).filter_by(
            person_id=person_id,
            dependent_type="appointment_workspace_record",
            dependent_id=record_id,
            outcome_status="reviewed_corrected",
        ).one()
        assert review.supersedes_id == "reassessment-workspace-review"
        assert "rebuilt the appointment preparation" in review.review_rationale
        assert review.prerequisite_revision_vector == [{
            "record_type": "care_event",
            "record_id": "event-workspace-review",
            "revision_table": "care_events",
            "revision_number": 2,
            "revision_status": "known",
        }]
    finally:
        db.close()

def test_appointment_workspace_dependency_barrier_overrides_current_freshness():
    """A pending or unreadable dependency ledger must never leave a workspace current."""
    freshness = {
        "status": "current",
        "reason": None,
        "interpretation_limit": "No later care-state revision was found.",
    }
    result = appointment_workspace._apply_dependency_reassessment_freshness(
        freshness,
        "review_required",
    )
    assert result["status"] == "stale"
    assert result["reason"] == "care_dependency_reassessment_required"
    assert result["dependency_reassessment_status"] == "review_required_or_ledger_unavailable"
    assert "review the changed care information" in result["interpretation_limit"]


def test_appointment_workspace_dependency_barrier_preserves_existing_stale_reason():
    """A dependency barrier must not erase a more specific appointment staleness cause."""
    freshness = {
        "status": "stale",
        "reason": "appointment_changed_after_workspace_save",
        "interpretation_limit": "The appointment changed after this preparation was saved.",
    }
    result = appointment_workspace._apply_dependency_reassessment_freshness(
        freshness,
        "review_required",
    )
    assert result["status"] == "stale"
    assert result["reason"] == "appointment_changed_after_workspace_save"
    assert result["dependency_reassessment_status"] == "review_required_or_ledger_unavailable"


def test_appointment_workspace_without_dependency_check_is_not_promoted_to_current():
    """Serialization without a database must not claim a snapshot is current."""
    freshness = {
        "status": "unknown",
        "reason": "care_state_revision_history_unavailable",
        "interpretation_limit": "The care-state revision history is unavailable.",
    }
    result = appointment_workspace._apply_dependency_reassessment_freshness(
        freshness,
        "not_checked",
    )
    assert result["status"] == "unknown"




def test_appointment_preparation_dependency_gate_covers_every_shared_lcr_source():
    from app.api.appointment_workspace import APPOINTMENT_DEPENDENCY_GATED_LCR_SOURCES
    from app.services.lcr_context import _LCR_SOURCE_DEPENDENCY_TYPES

    assert set(_LCR_SOURCE_DEPENDENCY_TYPES).issubset(APPOINTMENT_DEPENDENCY_GATED_LCR_SOURCES)
    assert {"decisions", "decision_outcomes"}.issubset(APPOINTMENT_DEPENDENCY_GATED_LCR_SOURCES)

