"""Regression tests for durable Open Loop dependency coordination."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.core.database import Base, get_db, SessionLocal as DefaultSessionLocal
from app.main import app
from app.models.care import Evidence, Correction
from app.models.open_loop import OpenLoopRecord, OpenLoopEvent
from app.models.care_continuity import CareDependencyReassessment, CareStateRevision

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


def _session(client):
    response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Coordination test", "caregiver_name": "Family caregiver"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    return {"Authorization": f"Bearer {body['access_token']}"}


def _loop(client, headers, title):
    response = client.post(
        "/api/v1/open-loops",
        headers=headers,
        json={
            "loop_type": "unresolved_concern",
            "title": title,
            "description": f"Unresolved coordination matter: {title}",
            "evidence": [{"kind": "caregiver_report", "text": "Test report"}],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _add_dependency(client, headers, dependent_id, prerequisite_id):
    return client.post(
        f"/api/v1/open-loops/{dependent_id}/dependencies",
        headers=headers,
        json={"prerequisite_id": prerequisite_id, "mandatory": True},
    )


def test_dependency_cycle_is_rejected_for_the_complete_existing_path():
    client = TestClient(app)
    headers = _session(client)
    first = _loop(client, headers, "First prerequisite")
    second = _loop(client, headers, "Second step")
    third = _loop(client, headers, "Third step")

    assert _add_dependency(client, headers, second["id"], first["id"]).status_code == 200
    assert _add_dependency(client, headers, third["id"], second["id"]).status_code == 200

    cycle = _add_dependency(client, headers, first["id"], third["id"])
    assert cycle.status_code == 409, cycle.text
    assert "cycle" in cycle.json()["detail"].lower()


def test_reopening_prerequisite_reblocks_its_assigned_dependent():
    client = TestClient(app)
    headers = _session(client)
    prerequisite = _loop(client, headers, "Clinic response")
    dependent = _loop(client, headers, "Arrange next appointment")

    linked = _add_dependency(client, headers, dependent["id"], prerequisite["id"])
    assert linked.status_code == 200, linked.text
    assert linked.json()["blocked"] is True

    # Simulate an earlier, independently verified closure. The reopen endpoint
    # is the real API boundary under test; the direct setup avoids weakening
    # the production closure-evidence requirement just to construct history.
    db = TestSessionLocal()
    try:
        row = db.query(OpenLoopRecord).filter_by(id=prerequisite["id"]).one()
        row.status = "closed"
        row.closure_result = "verified"
        row.closed_at = datetime.now(timezone.utc)
        db.commit()
    finally:
        db.close()

    reassessed = client.post("/api/v1/open-loops/reassess", headers=headers, json={})
    assert reassessed.status_code == 200, reassessed.text
    current = client.get(f"/api/v1/open-loops/{dependent['id']}", headers=headers)
    assert current.status_code == 200, current.text
    assert current.json()["loop"]["status"] == "open"

    prerequisite_now = client.get(f"/api/v1/open-loops/{prerequisite['id']}", headers=headers).json()["loop"]
    reopened = client.post(
        f"/api/v1/open-loops/{prerequisite['id']}/reopen",
        headers=headers,
        json={
            "text": "The earlier closure needs to be reviewed because the clinic response changed.",
            "expected_version": prerequisite_now["version"],
        },
    )
    assert reopened.status_code == 200, reopened.text

    refreshed = client.get(f"/api/v1/open-loops/{dependent['id']}", headers=headers)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["loop"]["status"] == "blocked"


def test_reassessment_does_not_clear_a_non_dependency_block():
    client = TestClient(app)
    headers = _session(client)
    loop = _loop(client, headers, "Clarify the current support instructions")

    blocked = client.patch(
        f"/api/v1/open-loops/{loop['id']}",
        headers=headers,
        json={
            "status": "blocked",
            "reason": "The available information needs clarification before this can proceed.",
            "expected_version": loop["version"],
        },
    )
    assert blocked.status_code == 200, blocked.text
    assert blocked.json()["status"] == "blocked"

    reassessed = client.post("/api/v1/open-loops/reassess", headers=headers, json={})
    assert reassessed.status_code == 200, reassessed.text

    refreshed = client.get(f"/api/v1/open-loops/{loop['id']}", headers=headers)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["loop"]["status"] == "blocked"

def test_appointment_followup_refresh_cannot_clear_a_mandatory_dependency_block():
    from app.services.appointment_followup_sync import sync_appointment_followups

    client = TestClient(app)
    session_response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Appointment coordination test", "caregiver_name": "Family caregiver"},
    )
    assert session_response.status_code == 201, session_response.text
    session_body = session_response.json()
    headers = {"Authorization": f"Bearer {session_body['access_token']}"}
    person_id = session_body["person"]["id"]
    caregiver_id = session_body["caregiver"]["id"]
    workspace_id = "coordination-workspace-test"

    payload = {
        "followUps": [{
            "id": "stable-follow-up-id",
            "action": "Call the clinic to confirm the next appointment",
            "status": "open",
        }]
    }
    db = TestSessionLocal()
    try:
        sync_appointment_followups(
            db,
            person_id=person_id,
            caregiver_id=caregiver_id,
            workspace_id=workspace_id,
            payload=payload,
        )
        db.commit()
        follow_up = db.query(OpenLoopRecord).filter(
            OpenLoopRecord.person_id == person_id,
            OpenLoopRecord.source_type == "appointment_workspace_follow_up",
            OpenLoopRecord.source_id.like(f"{workspace_id}:%"),
        ).one()
        follow_up_id = follow_up.id
    finally:
        db.close()

    prerequisite = _loop(client, headers, "Clinic response must be recorded first")
    linked = _add_dependency(client, headers, follow_up_id, prerequisite["id"])
    assert linked.status_code == 200, linked.text
    assert linked.json()["blocked"] is True

    db = TestSessionLocal()
    try:
        sync_appointment_followups(
            db,
            person_id=person_id,
            caregiver_id=caregiver_id,
            workspace_id=workspace_id,
            payload=payload,
        )
        db.commit()
        refreshed = db.query(OpenLoopRecord).filter_by(id=follow_up_id).one()
        assert refreshed.status == "blocked"
        assert refreshed.dependency_blocked is True
    finally:
        db.close()

    current = client.get(f"/api/v1/open-loops/{follow_up_id}", headers=headers)
    assert current.status_code == 200, current.text
    attempted_open = client.patch(
        f"/api/v1/open-loops/{follow_up_id}",
        headers=headers,
        json={
            "status": "open",
            "expected_version": current.json()["loop"]["version"],
        },
    )
    assert attempted_open.status_code == 409, attempted_open.text

def test_reopened_prerequisite_flags_closed_dependents_until_caregiver_review():
    client = TestClient(app)
    headers = _session(client)
    prerequisite = _loop(client, headers, "Clinic response")
    completed_step = _loop(client, headers, "Arrange the follow-up appointment")

    linked = _add_dependency(client, headers, completed_step["id"], prerequisite["id"])
    assert linked.status_code == 200, linked.text

    # Construct a previously verified completion while the prerequisite is
    # closed, then add a downstream item that relies on that completion.
    db = TestSessionLocal()
    try:
        source = db.query(OpenLoopRecord).filter_by(id=prerequisite["id"]).one()
        source.status = "closed"
        source.outcome_status = "outcome_verified"
        source.closure_result = "verified"
        source.closed_at = datetime.now(timezone.utc)
        source.version += 1

        completed = db.query(OpenLoopRecord).filter_by(id=completed_step["id"]).one()
        completed.status = "closed"
        completed.outcome_status = "outcome_verified"
        completed.closure_result = "verified"
        completed.closure_evidence = [{"kind": "test", "text": "Verified completion"}]
        completed.closed_at = datetime.now(timezone.utc)
        completed.dependency_blocked = False
        completed.version += 1
        db.commit()
    finally:
        db.close()

    downstream = _loop(client, headers, "Prepare the next care transition")
    downstream_link = _add_dependency(client, headers, downstream["id"], completed_step["id"])
    assert downstream_link.status_code == 200, downstream_link.text
    assert downstream_link.json()["blocked"] is False

    source_now = client.get(f"/api/v1/open-loops/{prerequisite['id']}", headers=headers).json()["loop"]
    reopened = client.post(
        f"/api/v1/open-loops/{prerequisite['id']}/reopen",
        headers=headers,
        json={
            "text": "The earlier clinic response needs to be checked again.",
            "expected_version": source_now["version"],
        },
    )
    assert reopened.status_code == 200, reopened.text

    completed_now = client.get(f"/api/v1/open-loops/{completed_step['id']}", headers=headers)
    assert completed_now.status_code == 200, completed_now.text
    assert completed_now.json()["loop"]["status"] == "closed"
    assert completed_now.json()["loop"]["dependency_review_required"] is True

    downstream_now = client.get(f"/api/v1/open-loops/{downstream['id']}", headers=headers)
    assert downstream_now.status_code == 200, downstream_now.text
    assert downstream_now.json()["loop"]["status"] == "blocked"
    assert downstream_now.json()["loop"]["dependency_blocked"] is True

    # Even after the original prerequisite is closed again, the old dependent
    # completion stays under review until a caregiver explicitly confirms it.
    db = TestSessionLocal()
    try:
        source = db.query(OpenLoopRecord).filter_by(id=prerequisite["id"]).one()
        source.status = "closed"
        source.outcome_status = "outcome_verified"
        source.closure_result = "verified"
        source.closed_at = datetime.now(timezone.utc)
        source.version += 1
        db.commit()
    finally:
        db.close()

    completed_now = client.get(f"/api/v1/open-loops/{completed_step['id']}", headers=headers).json()["loop"]
    reviewed = client.post(
        f"/api/v1/open-loops/{completed_step['id']}/review-dependency",
        headers=headers,
        json={
            "text": "I checked the completed appointment arrangement and it remains valid.",
            "expected_version": completed_now["version"],
        },
    )
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["loop"]["dependency_review_required"] is False

    downstream_after_review = client.get(f"/api/v1/open-loops/{downstream['id']}", headers=headers)
    assert downstream_after_review.status_code == 200, downstream_after_review.text
    assert downstream_after_review.json()["loop"]["status"] == "open"

def test_deferred_follow_up_does_not_reopen_ahead_of_its_prerequisite():
    from app.api.open_loops import _reopen_due_deferred_loops

    client = TestClient(app)
    headers = _session(client)
    prerequisite = _loop(client, headers, "Receive the clinic response")
    deferred = _loop(client, headers, "Arrange the next appointment")

    current = client.get(f"/api/v1/open-loops/{deferred['id']}", headers=headers).json()["loop"]
    due_time = datetime.now(timezone.utc) - timedelta(minutes=1)
    deferred_update = client.patch(
        f"/api/v1/open-loops/{deferred['id']}",
        headers=headers,
        json={
            "status": "deferred",
            "deferred_reason": "Waiting for the clinic response before arranging the appointment.",
            "review_at": due_time.isoformat(),
            "expected_version": current["version"],
        },
    )
    assert deferred_update.status_code == 200, deferred_update.text

    linked = _add_dependency(client, headers, deferred["id"], prerequisite["id"])
    assert linked.status_code == 200, linked.text

    db = TestSessionLocal()
    try:
        reopened_count = _reopen_due_deferred_loops(db, datetime.now(timezone.utc))
        db.commit()
        stored = db.query(OpenLoopRecord).filter_by(id=deferred["id"]).one()
        assert reopened_count == 1
        assert stored.status == "blocked"
        assert stored.dependency_blocked is True
        assert stored.review_at is None
    finally:
        db.close()

def test_reappearing_appointment_follow_up_respects_existing_prerequisites():
    from app.services.appointment_followup_sync import sync_appointment_followups

    client = TestClient(app)
    session_response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Appointment reappearance test", "caregiver_name": "Family caregiver"},
    )
    assert session_response.status_code == 201, session_response.text
    body = session_response.json()
    headers = {"Authorization": f"Bearer {body['access_token']}"}
    person_id = body["person"]["id"]
    caregiver_id = body["caregiver"]["id"]
    workspace_id = "reappearing-follow-up-workspace"
    payload = {
        "followUps": [{
            "id": "reappearing-stable-id",
            "action": "Call the clinic to confirm the next appointment",
            "status": "open",
        }]
    }

    db = TestSessionLocal()
    try:
        sync_appointment_followups(
            db, person_id=person_id, caregiver_id=caregiver_id,
            workspace_id=workspace_id, payload=payload,
        )
        db.commit()
        follow_up = db.query(OpenLoopRecord).filter(
            OpenLoopRecord.person_id == person_id,
            OpenLoopRecord.source_type == "appointment_workspace_follow_up",
            OpenLoopRecord.source_id.like(f"{workspace_id}:%"),
        ).one()
        follow_up_id = follow_up.id
    finally:
        db.close()

    prerequisite = _loop(client, headers, "Receive the clinic response first")
    linked = _add_dependency(client, headers, follow_up_id, prerequisite["id"])
    assert linked.status_code == 200, linked.text

    db = TestSessionLocal()
    try:
        sync_appointment_followups(
            db, person_id=person_id, caregiver_id=caregiver_id,
            workspace_id=workspace_id, payload={"followUps": []},
        )
        db.commit()
        cancelled = db.query(OpenLoopRecord).filter_by(id=follow_up_id).one()
        assert cancelled.status == "cancelled"
    finally:
        db.close()

    db = TestSessionLocal()
    try:
        sync_appointment_followups(
            db, person_id=person_id, caregiver_id=caregiver_id,
            workspace_id=workspace_id, payload=payload,
        )
        db.commit()
        reappeared = db.query(OpenLoopRecord).filter_by(id=follow_up_id).one()
        assert reappeared.status == "blocked"
        assert reappeared.dependency_blocked is True
    finally:
        db.close()



def test_structured_healthcare_items_reconcile_to_stable_open_loops_and_preserve_lifecycle():
    from app.services.appointment_followup_sync import sync_appointment_followups

    client = TestClient(app)
    session_response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Healthcare lifecycle test", "caregiver_name": "Family caregiver"},
    )
    assert session_response.status_code == 201, session_response.text
    body = session_response.json()
    person_id = body["person"]["id"]
    caregiver_id = body["caregiver"]["id"]
    workspace_id = "healthcare-lifecycle-workspace"

    payload = {
        "healthcareInteraction": {
            "type": "hospital_discharge",
            "investigations": [
                {"id": "blood-test-1", "name": "Blood test", "status": "pending", "owner_role": "clinic", "next_action": "Call the clinic to confirm the test result"},
                {"id": "cancelled-scan-1", "name": "Cancelled scan", "status": "cancelled"},
                {"id": "documented-next-step", "name": "Follow-up blood test", "status": "action_documented"},
                {"id": "reviewed-result", "name": "Reviewed imaging result", "status": "reviewed"},
            ],
            "referrals": [
                {"id": "memory-referral-1", "specialty_or_provider": "Memory clinic", "status": "issued"},
                {"id": "old-referral", "specialty_or_provider": "Completed physiotherapy referral", "status": "completed"},
            ],
            "recommendations": [
                {
                    "id": "review-recommendation",
                    "text": "A clinician review was recommended",
                    "status": "reported",
                    "follow_up_required": True,
                    "next_action": "Call the clinic to arrange the review",
                },
                {
                    "id": "narrative-only",
                    "text": "Continue the usual routine",
                    "status": "reported",
                },
                {
                    "id": "follow-up-needs-clarification",
                    "text": "Arrange the next review",
                    "status": "reported",
                    "follow_up_required": True,
                },
            ],
            "discharge_instructions": [
                {"id": "routine-instruction", "text": "Keep the discharge paperwork available"},
            ],
        }
    }

    db = TestSessionLocal()
    try:
        first = sync_appointment_followups(
            db, person_id=person_id, caregiver_id=caregiver_id,
            workspace_id=workspace_id, payload=payload,
        )
        db.commit()
        assert first == {"created": 8, "updated": 0, "cancelled_not_completed": 0}

        loops = db.query(OpenLoopRecord).filter(
            OpenLoopRecord.person_id == person_id,
            OpenLoopRecord.source_type == "appointment_workspace_follow_up",
            OpenLoopRecord.source_id.like(f"{workspace_id}:%"),
        ).all()
        assert len(loops) == 8
        by_title = {loop.title: loop for loop in loops}
        assert "Review the reported referral outcome and check whether another step remains: Completed physiotherapy referral" in by_title
        assert "Clarify why the investigation was cancelled and what happens next: Cancelled scan" in by_title
        assert "Continue the usual routine" not in by_title
        assert "Clarify the next step for: Arrange the next review" in by_title
        assert all(loop.status == "open" for loop in loops)
        completed_referral = by_title["Review the reported referral outcome and check whether another step remains: Completed physiotherapy referral"]
        assert completed_referral.outcome_status == "outcome_reported"
        assert completed_referral.closed_at is None
        assert by_title["Clarify why the investigation was cancelled and what happens next: Cancelled scan"].outcome_status == "outcome_unknown"
        lab = next(loop for loop in loops if loop.title == "Call the clinic to confirm the test result")
        lab_id = lab.id
        assert lab.evidence[0]["healthcare_source_category"] == "investigations"
        assert lab.evidence[0]["healthcare_source_status"] == "pending"
        documented_next_step = next(loop for loop in loops if "Follow-up blood test" in loop.title)
        assert documented_next_step.outcome_status == "outcome_unknown", "documenting the next step is not completing it"
        reviewed_result = next(loop for loop in loops if "Reviewed imaging result" in loop.title)
        assert reviewed_result.outcome_status == "outcome_unknown", "a reported review does not confirm the follow-through step"

        repeated = sync_appointment_followups(
            db, person_id=person_id, caregiver_id=caregiver_id,
            workspace_id=workspace_id, payload=payload,
        )
        db.commit()
        assert repeated["created"] == 0
        assert db.query(OpenLoopRecord).filter(
            OpenLoopRecord.person_id == person_id,
            OpenLoopRecord.source_type == "appointment_workspace_follow_up",
            OpenLoopRecord.source_id.like(f"{workspace_id}:%"),
        ).count() == 8

        revised = {
            "healthcareInteraction": {
                **payload["healthcareInteraction"],
                "investigations": [
                    {"id": "blood-test-1", "name": "Blood test", "status": "result_available", "owner_role": "clinic", "next_action": "Call the clinic to confirm the test result"},
                ],
            }
        }
        changed = sync_appointment_followups(
            db, person_id=person_id, caregiver_id=caregiver_id,
            workspace_id=workspace_id, payload=revised,
        )
        db.commit()
        assert changed["created"] == 0
        lab = db.query(OpenLoopRecord).filter_by(id=lab_id).one()
        assert lab.status == "open"
        assert lab.title == "Call the clinic to confirm the test result", "the explicit action should remain stable while the source status changes"
        assert lab.outcome_status == "outcome_unknown"
        assert any(
            item.get("healthcare_source_status") == "result_available"
            for item in lab.evidence
        )
        events = db.query(OpenLoopEvent).filter(
            OpenLoopEvent.loop_id == lab_id,
            OpenLoopEvent.event_type == "source_reconciled",
        ).all()
        assert events

        removed = sync_appointment_followups(
            db, person_id=person_id, caregiver_id=caregiver_id,
            workspace_id=workspace_id, payload={},
        )
        db.commit()
        assert removed["cancelled_not_completed"] == 5, "only the five still-active source loops are newly cancelled"
        lab = db.query(OpenLoopRecord).filter_by(id=lab_id).one()
        assert lab.status == "cancelled"
        assert lab.closure_result == "cancelled_not_resolved"
        assert lab.outcome_status == "outcome_unknown"
    finally:
        db.close()


def test_healthcare_follow_up_surfaces_withdrawn_source_evidence_without_closing_the_action():
    from app.services.appointment_followup_sync import sync_appointment_followups

    client = TestClient(app)
    session_response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Healthcare evidence lifecycle", "caregiver_name": "Family caregiver"},
    )
    assert session_response.status_code == 201, session_response.text
    body = session_response.json()
    person_id = body["person"]["id"]
    caregiver_id = body["caregiver"]["id"]
    headers = {"Authorization": f"Bearer {body['access_token']}"}

    db = TestSessionLocal()
    evidence = Evidence(
        person_id=person_id,
        type="document",
        source_text="Laboratory report source.",
        uploaded_by_caregiver_id=caregiver_id,
        evidence_status="recorded",
    )
    db.add(evidence)
    db.flush()
    evidence_id = evidence.id
    sync_appointment_followups(
        db,
        person_id=person_id,
        caregiver_id=caregiver_id,
        workspace_id="healthcare-source-review-workspace",
        payload={"healthcareInteraction": {
            "type": "consultation",
            "investigations": [{
                "id": "lab-source-review",
                "name": "Blood test",
                "status": "pending",
                "evidence_ids": [evidence_id],
            }],
        }},
    )
    db.commit()
    loop = db.query(OpenLoopRecord).filter(
        OpenLoopRecord.person_id == person_id,
        OpenLoopRecord.source_type == "appointment_workspace_follow_up",
    ).one()
    loop_id = loop.id
    db.close()

    current = client.get("/api/v1/open-loops", headers=headers)
    assert current.status_code == 200, current.text
    current_item = next(item for item in current.json()["items"] if item["id"] == loop_id)
    assert current_item["source_review_state"] == "linked_sources_current"
    assert current_item["requires_source_review"] is False

    db = TestSessionLocal()
    db.query(Evidence).filter(Evidence.id == evidence_id).update({"evidence_status": "withdrawn"})
    db.commit()
    db.close()

    withdrawn = client.get(f"/api/v1/open-loops/{loop_id}", headers=headers)
    assert withdrawn.status_code == 200, withdrawn.text
    item = withdrawn.json()["loop"]
    assert item["source_review_state"] == "review_required"
    assert item["requires_source_review"] is True
    assert item["linked_evidence"] == [{
        "evidence_id": evidence_id,
        "state": "retired_or_withdrawn",
    }]
    assert item["status"] == "open"
    assert item["outcome_status"] == "outcome_unknown"


def test_unanswered_healthcare_questions_become_owned_open_loops_and_reported_answers_stay_unverified():
    from app.services.appointment_followup_sync import sync_appointment_followups

    client = TestClient(app)
    session_response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Question continuity", "caregiver_name": "Family caregiver"},
    )
    assert session_response.status_code == 201, session_response.text
    body = session_response.json()
    person_id = body["person"]["id"]
    caregiver_id = body["caregiver"]["id"]
    db = TestSessionLocal()
    try:
        payload = {"healthcareInteraction": {
            "type": "consultation",
            "provider": "Prescribing clinician",
            "facility": "Northside clinic",
            "occurred_at": "2026-12-06T09:00:00+00:00",
            "questions": [
            {
                "id": "question-open",
                "question": "Should the evening dose timing change?",
                "status": "open",
                "intended_answerer_role": "professional",
                "intended_answerer_label": "Prescribing clinician",
            },
            {
                "id": "question-awaiting",
                "question": "When will the blood test result be available?",
                "status": "awaiting_response",
                "owner": "Family caregiver",
                "owner_role": "caregiver",
                "intended_answerer_role": "clinic",
                "intended_answerer_label": "Clinic",
            },
            {
                "id": "question-answered",
                "question": "Was the referral received?",
                "status": "answered",
                "intended_answerer_role": "specialist",
                "intended_answerer_label": "Receiving specialist",
            },
            {
                "id": "question-withdrawn",
                "question": "Does the old appointment still need confirmation?",
                "status": "withdrawn",
                "intended_answerer_role": "clinic",
                "intended_answerer_label": "Clinic",
            },
        ]}}
        result = sync_appointment_followups(
            db, person_id=person_id, caregiver_id=caregiver_id,
            workspace_id="healthcare-question-workspace", payload=payload,
        )
        db.commit()
        assert result["created"] == 3
        loops = db.query(OpenLoopRecord).filter(
            OpenLoopRecord.person_id == person_id,
            OpenLoopRecord.source_type == "appointment_workspace_follow_up",
            OpenLoopRecord.source_id.like("healthcare-question-workspace:%"),
        ).all()
        assert len(loops) == 3
        assert all("old appointment" not in loop.title.casefold() for loop in loops), "withdrawn questions must not remain active follow-ups"
        answered = next(loop for loop in loops if "reported answer" in loop.title.casefold())
        assert answered.status == "open"
        assert answered.outcome_status == "outcome_reported"
        assert answered.closed_at is None
        assert any(
            item.get("healthcare_source_category") == "questions"
            and item.get("healthcare_source_status") == "answered"
            for item in answered.evidence
        )
        awaiting = next(loop for loop in loops if "blood test result" in loop.title.casefold())
        assert awaiting.status == "open"
        assert awaiting.outcome_status == "outcome_unknown"
        assert any(
            item.get("reported_owner") == "Family caregiver"
            and item.get("intended_answerer_label") == "Clinic"
            and item.get("intended_answerer_role") == "clinic"
            and item.get("healthcare_interaction_type") == "consultation"
            and item.get("healthcare_provider") == "Prescribing clinician"
            and item.get("healthcare_facility") == "Northside clinic"
            and item.get("healthcare_interaction_occurred_at") == "2026-12-06T09:00:00+00:00"
            for item in awaiting.evidence
        ), "the follow-up owner and intended answerer must remain distinct in the audit evidence"

        revised_questions = {
            "healthcareInteraction": {
                "questions": [
                    {
                        "id": "question-open",
                        "question": "Should the evening dose timing change?",
                        "status": "withdrawn",
                        "intended_answerer_role": "professional",
                        "intended_answerer_label": "Prescribing clinician",
                    },
                    {
                        "id": "question-awaiting",
                        "question": "When will the blood test result be available?",
                        "status": "awaiting_response",
                        "owner": "Family caregiver",
                        "owner_role": "caregiver",
                        "intended_answerer_role": "clinic",
                        "intended_answerer_label": "Different clinic",
                    },
                    {
                        "id": "question-answered",
                        "question": "Was the referral received?",
                        "status": "answered",
                        "intended_answerer_role": "specialist",
                        "intended_answerer_label": "Receiving specialist",
                    },
                ],
            },
        }
        revised = sync_appointment_followups(
            db, person_id=person_id, caregiver_id=caregiver_id,
            workspace_id="healthcare-question-workspace", payload=revised_questions,
        )
        db.commit()
        assert revised["cancelled_not_completed"] == 1
        withdrawn_loop = next(loop for loop in loops if "evening dose timing" in loop.title.casefold())
        db.refresh(withdrawn_loop)
        assert withdrawn_loop.status == "cancelled"
        assert withdrawn_loop.closure_result == "cancelled_not_resolved"
        assert withdrawn_loop.outcome_status == "outcome_unknown"
        db.refresh(awaiting)
        assert any(item.get("intended_answerer_label") == "Different clinic" for item in awaiting.evidence)
        answerer_revision_events = db.query(OpenLoopEvent).filter(
            OpenLoopEvent.loop_id == awaiting.id,
            OpenLoopEvent.event_type == "source_reconciled",
        ).all()
        assert answerer_revision_events, "changing the intended answerer must create an auditable source reconciliation"
    finally:
        db.close()


def test_healthcare_follow_up_source_review_block_prevents_reliance_on_active_but_insufficient_evidence():
    from app.models.care_continuity import EvidenceReviewRecord
    from app.services.appointment_followup_sync import sync_appointment_followups

    client = TestClient(app)
    session_response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Healthcare source review block", "caregiver_name": "Family caregiver"},
    )
    assert session_response.status_code == 201, session_response.text
    body = session_response.json()
    person_id = body["person"]["id"]
    caregiver_id = body["caregiver"]["id"]
    headers = {"Authorization": f"Bearer {body['access_token']}"}

    db = TestSessionLocal()
    evidence = Evidence(
        person_id=person_id,
        type="document",
        source_text="A document whose quality review is insufficient.",
        uploaded_by_caregiver_id=caregiver_id,
        evidence_status=None,
    )
    db.add(evidence)
    db.flush()
    evidence_id = evidence.id
    sync_appointment_followups(
        db,
        person_id=person_id,
        caregiver_id=caregiver_id,
        workspace_id="healthcare-review-block-workspace",
        payload={"healthcareInteraction": {
            "type": "consultation",
            "investigations": [{
                "id": "review-blocked-test",
                "name": "Blood test",
                "status": "pending",
                "evidence_ids": [evidence_id],
            }],
        }},
    )
    db.add(EvidenceReviewRecord(
        evidence_id=evidence_id,
        person_id=person_id,
        review_type="quality",
        outcome="insufficient",
        rationale="The saved source does not contain enough readable information to support this follow-up.",
        criteria=[],
        policy_version="test-v1",
        source_attribution_snapshot="{}",
        reviewed_by_caregiver_id=caregiver_id,
    ))
    db.commit()
    loop_id = db.query(OpenLoopRecord).filter(
        OpenLoopRecord.person_id == person_id,
        OpenLoopRecord.source_type == "appointment_workspace_follow_up",
    ).one().id
    db.close()

    response = client.get(f"/api/v1/open-loops/{loop_id}", headers=headers)
    assert response.status_code == 200, response.text
    item = response.json()["loop"]
    assert item["source_review_state"] == "review_required"
    assert item["requires_source_review"] is True
    assert item["linked_evidence"] == [{
        "evidence_id": evidence_id,
        "state": "review_blocked",
    }]
    assert item["status"] == "open"


def test_open_loop_dependency_review_supersedes_correction_invalidation_ledger():
    client = TestClient(app)
    headers = _session(client)
    loop_payload = _loop(client, headers, "Confirm the corrected clinic instruction")
    db = TestSessionLocal()
    try:
        loop = db.query(OpenLoopRecord).filter_by(id=loop_payload["id"]).one()
        # Correction review must work for active responsibilities too; the
        # previous endpoint incorrectly allowed only closed completions.
        loop.status = "open"
        loop.outcome_status = "outcome_unknown"
        loop.closure_result = None
        loop.closed_at = None
        loop.dependency_review_required = True
        correction = Correction(
            id="correction-open-loop-ledger",
            person_id=loop.person_id,
            target_type="care_event",
            target_id="event-open-loop-ledger",
            original_text="Old clinic instruction",
            corrected_text="Corrected clinic instruction",
            reason="Caregiver correction",
            caregiver_id=loop.caregiver_id,
            processing_status="completed",
            processing_attempts=1,
        )
        db.add(correction)
        db.flush()
        db.add_all([
            CareStateRevision(
                person_id=loop.person_id,
                target_type="care_events",
                target_id="event-open-loop-ledger",
                revision_number=1,
                change_kind="created",
            ),
            CareStateRevision(
                person_id=loop.person_id,
                target_type="care_events",
                target_id="event-open-loop-ledger",
                revision_number=2,
                change_kind="corrected",
            ),
        ])
        db.add(CareDependencyReassessment(
            id="reassessment-open-loop-ledger",
            person_id=loop.person_id,
            correction_id=correction.id,
            changed_record_type="care_event",
            changed_record_id="event-open-loop-ledger",
            dependent_type="open_loop_record",
            dependent_id=loop.id,
            consumer_kind="care_record",
            dependency_path=[
                {"record_type": "care_event", "record_id": "event-open-loop-ledger"},
                {"record_type": "open_loop_record", "record_id": loop.id},
            ],
            prerequisite_revision_vector=[{
                "record_type": "care_event",
                "record_id": "event-open-loop-ledger",
                "revision_table": "care_events",
                "revision_number": 1,
                "revision_status": "known",
            }],
            outcome_status="review_required",
            reason_code="prerequisite_corrected",
        ))
        db.commit()
        loop_id = loop.id
    finally:
        db.close()

    current = client.get(f"/api/v1/open-loops/{loop_id}", headers=headers)
    assert current.status_code == 200, current.text
    reviewed = client.post(
        f"/api/v1/open-loops/{loop_id}/review-dependency",
        headers=headers,
        json={
            "text": "I checked the corrected clinic instruction and confirmed this responsibility remains valid.",
            "expected_version": current.json()["loop"]["version"],
        },
    )
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["loop"]["dependency_review_required"] is False
    assert reviewed.json()["loop"]["status"] == "open"

    db = TestSessionLocal()
    try:
        review_event = db.query(OpenLoopEvent).filter_by(
            loop_id=loop_id,
            event_type="dependency_review_confirmed",
        ).one()
        assert review_event.after_state["dependency_review_required"] is False
        assert review_event.after_state["event_context"]["caregiver_confirmed_open_responsibility_remains_valid"] is True
        invalidation = db.query(CareDependencyReassessment).filter_by(
            id="reassessment-open-loop-ledger",
        ).one()
        review = db.query(CareDependencyReassessment).filter_by(
            supersedes_id=invalidation.id,
        ).one()
        assert review.outcome_status == "reviewed_current"
        assert "corrected clinic instruction" in review.review_rationale.lower()
        assert review.prerequisite_revision_vector == [{
            "record_type": "care_event",
            "record_id": "event-open-loop-ledger",
            "revision_table": "care_events",
            "revision_number": 2,
            "revision_status": "known",
        }]
    finally:
        db.close()
