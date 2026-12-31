from datetime import datetime, timedelta, timezone
import hashlib

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.core.database import Base, SessionLocal as DefaultSessionLocal, get_db
from app.main import app
from app.models.care import Evidence, Correction
from app.models.care_continuity import CareDependencyReassessment, CareStateRevision
from app.models.open_loop import OpenLoopRecord
from app.models.open_loop_intelligence import OpenLoopIntelligence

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
        json={"name": name, "caregiver_name": "Caregiver"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def create_evidence(client, session, source_text="Caregiver recorded that the clinic asked for a follow-up call."):
    response = client.post(
        "/api/v1/evidence",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={
            "person_id": session["person"]["id"],
            "type": "caregiver_report",
            "source_text": source_text,
            "uploaded_by_caregiver_id": session["caregiver"]["id"],
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def approval_payload(evidence_id, **overrides):
    payload = {
        "explicit_approval": True,
        "idempotency_key": "care-action-approval-key-001",
        "suggestion_id": "open-loop:clinic-follow-up-001",
        "title": "Call the clinic to confirm the appointment details",
        "action_type": "call",
        "rationale": "The saved caregiver report records a request for a follow-up call.",
        "limitations": "The record does not establish a clinical urgency.",
        "evidence_ids": [evidence_id],
    }
    payload.update(overrides)

    # Registered actions must be approved from a persisted, versioned open
    # follow-up, not from an arbitrary model-generated suggestion string.
    raw_suggestion_id = str(payload["suggestion_id"])
    if raw_suggestion_id.startswith("open_loop_records:"):
        record_id = raw_suggestion_id.split(":", 1)[1]
    else:
        record_id = raw_suggestion_id
    payload["suggestion_id"] = f"open_loop_records:{record_id}"

    db = TestSessionLocal()
    try:
        evidence = db.query(Evidence).filter_by(id=evidence_id).one()
        record = db.query(OpenLoopRecord).filter_by(
            id=record_id,
            person_id=evidence.person_id,
        ).first()
        if record is None:
            record = OpenLoopRecord(
                id=record_id,
                person_id=evidence.person_id,
                caregiver_id=evidence.uploaded_by_caregiver_id,
                loop_type="follow_up",
                title=payload["title"][:240],
                description=payload["rationale"],
                status="open",
                source_type="evidence",
                source_id=evidence_id,
                source_fingerprint=hashlib.sha256(
                    f"{evidence.person_id}:{record_id}".encode("utf-8")
                ).hexdigest(),
                evidence=[{"evidence_id": evidence_id}],
            )
            db.add(record)
            db.commit()
        payload.setdefault("suggestion_version", int(record.version or 1))
    finally:
        db.close()
    return payload


def headers(session):
    return {"Authorization": f"Bearer {session['access_token']}"}


def test_suggestion_is_not_registered_until_explicit_approval_and_persists():
    client = TestClient(app)
    session = create_session(client, "Action recipient")
    evidence = create_evidence(client, session)

    empty = client.get(
        f"/api/v1/registered-actions/{session['person']['id']}",
        headers=headers(session),
    )
    assert empty.status_code == 200, empty.text
    assert empty.json() == []

    missing_approval = approval_payload(evidence["id"])
    missing_approval.pop("explicit_approval")
    rejected = client.post(
        f"/api/v1/registered-actions/{session['person']['id']}/approve",
        headers=headers(session),
        json=missing_approval,
    )
    assert rejected.status_code == 422, rejected.text

    approved = client.post(
        f"/api/v1/registered-actions/{session['person']['id']}/approve",
        headers=headers(session),
        json=approval_payload(evidence["id"]),
    )
    assert approved.status_code == 201, approved.text
    action = approved.json()
    assert action["status"] == "approved"
    assert action["created_by_caregiver_id"] == session["caregiver"]["id"]
    assert action["source_evidence_ids"] == [evidence["id"]]
    assert action["approved_at"]
    plan_context = client.get(
        "/api/v1/open-loops/open-loop:clinic-follow-up-001/intelligence",
        headers=headers(session),
    )
    assert plan_context.status_code == 200, plan_context.text
    registered_action_source = next(
        item for item in plan_context.json()["context_sources"]
        if item["type"] == "registered_action"
    )
    assert registered_action_source["status"] == "approved"

    replay = client.post(
        f"/api/v1/registered-actions/{session['person']['id']}/approve",
        headers=headers(session),
        json=approval_payload(evidence["id"]),
    )
    assert replay.status_code == 201, replay.text
    assert replay.json()["id"] == action["id"]

    listed = client.get(
        f"/api/v1/registered-actions/{session['person']['id']}",
        headers=headers(session),
    )
    assert listed.status_code == 200, listed.text
    assert [row["id"] for row in listed.json()] == [action["id"]]

    from app.models.action import Action
    db = TestSessionLocal()
    try:
        assert db.query(Action).filter_by(person_id=session["person"]["id"]).count() == 1
        stored_action = db.query(Action).filter_by(person_id=session["person"]["id"]).one()
        assert stored_action.extraction_confidence is None
        assert stored_action.risk_tier == "not_assessed"
        assert stored_action.responsible_caregiver_id == session["caregiver"]["id"]
        plan = db.query(OpenLoopIntelligence).filter_by(
            person_id=session["person"]["id"], loop_id="open-loop:clinic-follow-up-001"
        ).one_or_none()
        assert plan is not None
        assert plan.owner_caregiver_id == session["caregiver"]["id"]
        assert plan.expectations[0]["status"] == "pending"
        assert plan.expectations[0]["id"] == "approved-action-outcome"
        assert plan.expectations[0].get("system_default") is None
        assert {"type": "registered_action", "id": action["id"]} in plan.context_refs
        assert {"type": "evidence", "id": evidence["id"]} in plan.context_refs
    finally:
        db.close()


def test_registered_action_requires_auth_and_isolated_to_care_recipient():
    client = TestClient(app)
    first = create_session(client, "First recipient")
    second = create_session(client, "Second recipient")
    evidence = create_evidence(client, first)
    foreign_evidence = create_evidence(client, second)
    foreign_source_attempt = client.post(
        f"/api/v1/registered-actions/{first['person']['id']}/approve",
        headers=headers(first),
        json=approval_payload(
            foreign_evidence["id"],
            idempotency_key="cross-recipient-evidence-key-008",
            suggestion_id="cross-recipient-evidence-suggestion-008",
        ),
    )
    assert foreign_source_attempt.status_code == 409, foreign_source_attempt.text

    action_response = client.post(
        f"/api/v1/registered-actions/{first['person']['id']}/approve",
        headers=headers(first),
        json=approval_payload(evidence["id"]),
    )
    assert action_response.status_code == 201, action_response.text
    action_id = action_response.json()["id"]

    no_auth = client.get(f"/api/v1/registered-actions/{first['person']['id']}")
    assert no_auth.status_code == 401, no_auth.text

    cross_list = client.get(
        f"/api/v1/registered-actions/{first['person']['id']}",
        headers=headers(second),
    )
    assert cross_list.status_code == 403, cross_list.text

    cross_history = client.get(
        f"/api/v1/registered-actions/{action_id}/history",
        headers=headers(second),
    )
    assert cross_history.status_code == 404, cross_history.text

    cross_status = client.patch(
        f"/api/v1/registered-actions/{action_id}/status",
        headers=headers(second),
        json={"status": "cancelled", "expected_version": 1, "reason": "Not mine"},
    )
    assert cross_status.status_code == 404, cross_status.text


def test_lifecycle_transitions_require_explicit_completion_and_write_actor_audit():
    client = TestClient(app)
    session = create_session(client, "Lifecycle recipient")
    evidence = create_evidence(client, session)
    created = client.post(
        f"/api/v1/registered-actions/{session['person']['id']}/approve",
        headers=headers(session),
        json=approval_payload(evidence["id"]),
    )
    assert created.status_code == 201, created.text
    action = created.json()
    action_id = action["id"]

    started = client.patch(
        f"/api/v1/registered-actions/{action_id}/status",
        headers=headers(session),
        json={"status": "in_progress", "expected_version": action["version"]},
    )
    assert started.status_code == 200, started.text
    assert started.json()["status"] == "in_progress"

    not_confirmed = client.patch(
        f"/api/v1/registered-actions/{action_id}/status",
        headers=headers(session),
        json={"status": "completed", "expected_version": started.json()["version"]},
    )
    assert not_confirmed.status_code == 422, not_confirmed.text

    missing_outcome = client.patch(
        f"/api/v1/registered-actions/{action_id}/status",
        headers=headers(session),
        json={
            "status": "completed",
            "expected_version": started.json()["version"],
            "explicit_completion_confirmation": True,
        },
    )
    assert missing_outcome.status_code == 422, missing_outcome.text
    assert "Record what happened" in missing_outcome.text

    completed = client.patch(
        f"/api/v1/registered-actions/{action_id}/status",
        headers=headers(session),
        json={
            "status": "completed",
            "expected_version": started.json()["version"],
            "explicit_completion_confirmation": True,
            "completion_outcome": "Caregiver recorded that the clinic visit took place and documented the next steps.",
        },
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["status"] == "completed"
    assert completed.json()["completed_at"]

    from app.models.care_continuity import CareActionOutcome
    outcome_db = TestSessionLocal()
    try:
        saved_outcome = outcome_db.query(CareActionOutcome).filter_by(
            person_id=session["person"]["id"],
            action_id=action_id,
        ).one()
        assert saved_outcome.outcome_status == "completed"
        assert saved_outcome.notes == "Caregiver recorded that the clinic visit took place and documented the next steps."
        assert saved_outcome.evidence_ids == []
        assert saved_outcome.created_by_caregiver_id == session["caregiver"]["id"]
    finally:
        outcome_db.close()

    projected_outcomes = client.get(
        f"/api/v1/care-continuity/outcomes/{session['person']['id']}",
        headers=headers(session),
    )
    assert projected_outcomes.status_code == 200, projected_outcomes.text
    assert any(
        row.get("action_id") == action_id
        and row.get("outcome_status") == "completed"
        and row.get("notes") == "Caregiver recorded that the clinic visit took place and documented the next steps."
        for row in projected_outcomes.json()
    )
    current_care = client.get("/api/v1/care-continuity/current-care", headers=headers(session))
    assert current_care.status_code == 200, current_care.text
    projected = next(
        row for row in current_care.json()["items"]
        if row.get("source_collection") == "action_outcomes" and row.get("related_record_id") == action_id
    )
    assert projected["epistemic_status"] == "reported"
    assert projected["source_label"] == "Caregiver report"

    history = client.get(
        f"/api/v1/registered-actions/{action_id}/history",
        headers=headers(session),
    )
    assert history.status_code == 200, history.text
    events = history.json()
    assert [event["new_status"] for event in events] == ["approved", "in_progress", "completed"]
    assert events[-1]["reason"] == "Caregiver recorded that the clinic visit took place and documented the next steps."
    assert all(event["actor_caregiver_id"] == session["caregiver"]["id"] for event in events)

    from app.models.action import ActionLifecycleAudit
    db = TestSessionLocal()
    try:
        audit = db.query(ActionLifecycleAudit).filter_by(action_id=action_id).first()
        original_reason = audit.reason
        audit.reason = "Attempted audit mutation"
        with pytest.raises(ValueError, match="append-only"):
            db.commit()
        db.rollback()
        persisted = db.query(ActionLifecycleAudit).filter_by(id=audit.id).one()
        assert persisted.reason == original_reason
    finally:
        db.close()


def test_deferred_action_retains_history_and_stale_writes_are_rejected():
    client = TestClient(app)
    session = create_session(client, "Deferred recipient")
    evidence = create_evidence(client, session)
    created = client.post(
        f"/api/v1/registered-actions/{session['person']['id']}/approve",
        headers=headers(session),
        json=approval_payload(evidence["id"]),
    )
    action = created.json()

    deferred = client.patch(
        f"/api/v1/registered-actions/{action['id']}/status",
        headers=headers(session),
        json={
            "status": "deferred",
            "expected_version": action["version"],
            "reason": "Caregiver chose to revisit this next week.",
            "deferred_until": (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(),
        },
    )
    assert deferred.status_code == 200, deferred.text
    assert deferred.json()["status"] == "deferred"
    assert deferred.json()["deferred_until"]

    stale = client.patch(
        f"/api/v1/registered-actions/{action['id']}/status",
        headers=headers(session),
        json={"status": "approved", "expected_version": action["version"]},
    )
    assert stale.status_code == 409, stale.text

    history = client.get(
        f"/api/v1/registered-actions/{action['id']}/history",
        headers=headers(session),
    )
    assert [event["new_status"] for event in history.json()] == ["approved", "deferred"]


def test_reminder_is_created_only_when_explicitly_requested_and_linked_once():
    client = TestClient(app)
    session = create_session(client, "Reminder-linked recipient")
    evidence = create_evidence(client, session)
    due_at = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    payload = approval_payload(
        evidence["id"],
        idempotency_key="care-action-reminder-key-002",
        create_reminder=True,
        reminder_due_at=due_at,
    )
    created = client.post(
        f"/api/v1/registered-actions/{session['person']['id']}/approve",
        headers=headers(session),
        json=payload,
    )
    assert created.status_code == 201, created.text
    assert created.json()["deadline"] is None, "A caregiver-selected reminder date must not be represented as a source-established action deadline"
    assert created.json()["linked_reminder_due_at"] is not None

    replay = client.post(
        f"/api/v1/registered-actions/{session['person']['id']}/approve",
        headers=headers(session),
        json=payload,
    )
    assert replay.status_code == 201, replay.text
    assert replay.json()["id"] == created.json()["id"]
    assert replay.json()["linked_reminder_status"] == "open"

    reminders = client.get(
        f"/api/v1/reminders/{session['person']['id']}",
        headers=headers(session),
    )
    assert reminders.status_code == 200, reminders.text
    assert len(reminders.json()) == 1
    assert reminders.json()[0]["action_id"] == created.json()["id"]
    action_list = client.get(
        f"/api/v1/registered-actions/{session['person']['id']}",
        headers=headers(session),
    )
    assert action_list.status_code == 200, action_list.text
    assert action_list.json()[0]["linked_reminder_status"] == "open"
    assert action_list.json()[0]["linked_reminder_due_at"]

    completed = client.patch(
        f"/api/v1/registered-actions/{created.json()['id']}/status",
        headers=headers(session),
        json={
            "status": "completed",
            "expected_version": created.json()["version"],
            "explicit_completion_confirmation": True,
            "completion_outcome": "Caregiver recorded the action outcome and next step.",
        },
    )
    assert completed.status_code == 200, completed.text
    refreshed_reminders = client.get(
        f"/api/v1/reminders/{session['person']['id']}",
        headers=headers(session),
    )
    assert refreshed_reminders.status_code == 200, refreshed_reminders.text
    assert refreshed_reminders.json()[0]["status"] == "completed"
    assert refreshed_reminders.json()[0]["completed_by_caregiver_id"] == session["caregiver"]["id"]
    completed_actions = client.get(
        f"/api/v1/registered-actions/{session['person']['id']}",
        headers=headers(session),
    )
    assert completed_actions.json()[0]["linked_reminder_status"] == "completed"

    from app.models.reminder import CareReminder
    db = TestSessionLocal()
    try:
        assert db.query(CareReminder).filter_by(action_id=created.json()["id"]).count() == 1
    finally:
        db.close()



def test_same_evidence_and_action_cannot_be_registered_under_another_suggestion():
    client = TestClient(app)
    session = create_session(client, "Duplicate candidate recipient")
    evidence = create_evidence(client, session)
    first = client.post(
        f"/api/v1/registered-actions/{session['person']['id']}/approve",
        headers=headers(session),
        json=approval_payload(evidence["id"]),
    )
    assert first.status_code == 201, first.text

    duplicate_payload = approval_payload(
        evidence["id"],
        idempotency_key="different-idempotency-key-002",
        suggestion_id="different-open-loop-candidate-002",
    )
    duplicate = client.post(
        f"/api/v1/registered-actions/{session['person']['id']}/approve",
        headers=headers(session),
        json=duplicate_payload,
    )
    assert duplicate.status_code == 409, duplicate.text

    listed = client.get(
        f"/api/v1/registered-actions/{session['person']['id']}",
        headers=headers(session),
    )
    assert len(listed.json()) == 1


def test_session_with_unlinked_caregiver_cannot_approve():
    import hashlib
    from datetime import datetime, timedelta, timezone
    from app.models.anonymous_session import AnonymousSession

    client = TestClient(app)
    first = create_session(client, "Scoped action recipient")
    second = create_session(client, "Unlinked caregiver recipient")
    evidence = create_evidence(client, first)
    token = "forged-unlinked-caregiver-session-token"
    db = TestSessionLocal()
    try:
        db.add(AnonymousSession(
            person_id=first["person"]["id"],
            caregiver_id=second["caregiver"]["id"],
            token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        ))
        db.commit()
    finally:
        db.close()

    denied = client.post(
        f"/api/v1/registered-actions/{first['person']['id']}/approve",
        headers={"Authorization": f"Bearer {token}"},
        json=approval_payload(evidence["id"]),
    )
    assert denied.status_code == 403, denied.text



def test_deferring_action_reschedules_its_linked_reminder_and_requires_new_date():
    client = TestClient(app)
    session = create_session(client, "Deferred reminder recipient")
    evidence = create_evidence(client, session)
    due_at = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    created = client.post(
        f"/api/v1/registered-actions/{session['person']['id']}/approve",
        headers=headers(session),
        json=approval_payload(
            evidence["id"],
            idempotency_key="deferred-reminder-approval-key-003",
            suggestion_id="deferred-reminder-suggestion-003",
            create_reminder=True,
            reminder_due_at=due_at,
        ),
    )
    assert created.status_code == 201, created.text

    missing_new_date = client.patch(
        f"/api/v1/registered-actions/{created.json()['id']}/status",
        headers=headers(session),
        json={
            "status": "deferred",
            "expected_version": created.json()["version"],
            "reason": "Caregiver chose to postpone.",
        },
    )
    assert missing_new_date.status_code == 422, missing_new_date.text

    new_due_at = (datetime.now(timezone.utc) + timedelta(days=8)).isoformat()
    deferred = client.patch(
        f"/api/v1/registered-actions/{created.json()['id']}/status",
        headers=headers(session),
        json={
            "status": "deferred",
            "expected_version": created.json()["version"],
            "reason": "Caregiver chose to postpone.",
            "deferred_until": new_due_at,
        },
    )
    assert deferred.status_code == 200, deferred.text

    reminders = client.get(
        f"/api/v1/reminders/{session['person']['id']}",
        headers=headers(session),
    )
    assert reminders.status_code == 200, reminders.text
    assert len(reminders.json()) == 1
    assert reminders.json()[0]["status"] == "open"
    assert reminders.json()[0]["due_at"].startswith(new_due_at[:16])



def test_direct_medication_change_is_blocked_but_contacting_clinician_is_allowed():
    client = TestClient(app)
    session = create_session(client, "Medication safety recipient")
    evidence = create_evidence(client, session, "The caregiver wants to clarify a medication concern with the prescribing clinician.")

    blocked_payload = approval_payload(
        evidence["id"],
        idempotency_key="medication-change-block-key-004",
        suggestion_id="medication-change-block-suggestion-004",
        title="Increase medication dosage to 10 mg",
    )
    blocked = client.post(
        f"/api/v1/registered-actions/{session['person']['id']}/approve",
        headers=headers(session),
        json=blocked_payload,
    )
    assert blocked.status_code == 422, blocked.text
    assert "Direct medication changes cannot be registered" in blocked.text

    conditional_payload = approval_payload(
        evidence["id"],
        idempotency_key="conditional-follow-up-key-006",
        suggestion_id="conditional-follow-up-suggestion-006",
        title="Call the clinic if symptoms worsen",
    )
    conditional = client.post(
        f"/api/v1/registered-actions/{session['person']['id']}/approve",
        headers=headers(session),
        json=conditional_payload,
    )
    assert conditional.status_code == 422, conditional.text
    assert "Conditional follow-ups cannot be registered" in conditional.text

    clinical_payload = approval_payload(
        evidence["id"],
        idempotency_key="clinical-instruction-block-key-007",
        suggestion_id="clinical-instruction-block-suggestion-007",
        title="Prescribe an antibiotic",
    )
    clinical = client.post(
        f"/api/v1/registered-actions/{session['person']['id']}/approve",
        headers=headers(session),
        json=clinical_payload,
    )
    assert clinical.status_code == 422, clinical.text
    assert "Clinical diagnosis, treatment" in clinical.text

    allowed_payload = approval_payload(
        evidence["id"],
        idempotency_key="clinician-call-approval-key-005",
        suggestion_id="clinician-call-suggestion-005",
        title="Call the prescribing clinician to discuss the medication concern",
    )
    allowed = client.post(
        f"/api/v1/registered-actions/{session['person']['id']}/approve",
        headers=headers(session),
        json=allowed_payload,
    )
    assert allowed.status_code == 201, allowed.text
    assert allowed.json()["status"] == "approved"

    listed = client.get(
        f"/api/v1/registered-actions/{session['person']['id']}",
        headers=headers(session),
    )
    assert len(listed.json()) == 1



def test_only_responsible_caregiver_can_change_registered_action():
    import hashlib
    from datetime import datetime, timedelta, timezone
    from app.models.anonymous_session import AnonymousSession
    from app.models.care import Caregiver
    from app.models.caregiver_access import CaregiverAccessGrant

    client = TestClient(app)
    owner = create_session(client, "Shared care recipient")
    evidence = create_evidence(client, owner)
    created = client.post(
        f"/api/v1/registered-actions/{owner['person']['id']}/approve",
        headers=headers(owner),
        json=approval_payload(evidence["id"]),
    )
    assert created.status_code == 201, created.text

    token = "second-linked-caregiver-session-token"
    db = TestSessionLocal()
    try:
        second_caregiver = Caregiver(
            name="Second caregiver",
            relationship="family",
            person_id=owner["person"]["id"],
        )
        db.add(second_caregiver)
        db.flush()
        from app.models.caregiver_access import CaregiverAccessGrant
        db.add(AnonymousSession(
            person_id=owner["person"]["id"],
            caregiver_id=second_caregiver.id,
            token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        ))
        db.add(CaregiverAccessGrant(
            person_id=owner["person"]["id"],
            caregiver_id=second_caregiver.id,
            role="family",
            access_scope="full_record",
            status="active",
            can_manage_members=False,
        ))
        db.commit()
    finally:
        db.close()

    denied = client.patch(
        f"/api/v1/registered-actions/{created.json()['id']}/status",
        headers={"Authorization": f"Bearer {token}"},
        json={"status": "in_progress", "expected_version": created.json()["version"]},
    )
    assert denied.status_code == 403, denied.text

    visible = client.get(
        f"/api/v1/registered-actions/{owner['person']['id']}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert visible.status_code == 200, visible.text
    assert len(visible.json()) == 1


def test_explicit_action_clarification_creates_and_resolves_one_source_grounded_question():
    from app.models.uncertainty import OpenQuestion
    from app.models.care_continuity import CareStateRevision

    client = TestClient(app)
    session = create_session(client, "Medication follow-up recipient")
    evidence = create_evidence(
        client, session,
        "Caregiver report: the discharge papers list a medication, but the current instruction needs confirmation from the prescriber.",
    )
    created = client.post(
        f"/api/v1/registered-actions/{session['person']['id']}/approve",
        headers=headers(session),
        json=approval_payload(
            evidence["id"],
            idempotency_key="registered-action-necessity-001",
            suggestion_id="registered-action-necessity-001",
            title="Call the prescribing clinician to confirm the medication instruction",
        ),
    )
    assert created.status_code == 201, created.text
    action_id = created.json()["id"]

    blocked = client.patch(
        f"/api/v1/registered-actions/{action_id}/status",
        headers=headers(session),
        json={
            "status": "needs_clarification",
            "expected_version": created.json()["version"],
            "reason": "The current instruction is not established by the saved source.",
        },
    )
    assert blocked.status_code == 200, blocked.text
    assert blocked.json()["requires_confirmation"] is True

    db = TestSessionLocal()
    try:
        questions = db.query(OpenQuestion).filter(
            OpenQuestion.person_id == session["person"]["id"],
            OpenQuestion.status == "open",
            OpenQuestion.necessity == "necessary",
        ).all()
        linked = [
            q for q in questions
            if any(
                isinstance(ctx, dict)
                and ctx.get("source_kind") == "registered_action"
                and str(ctx.get("source_id")) == action_id
                for ctx in (q.context or [])
            )
        ]
        assert len(linked) == 1
        question = linked[0]
        assert question.evidence_ids == [evidence["id"]]
        assert question.intended_answerer_role == "professional"
        assert "prescribing clinician" in question.question
        assert question.created_by_caregiver_id is None
        revisions_before = db.query(CareStateRevision).filter(
            CareStateRevision.person_id == session["person"]["id"],
            CareStateRevision.target_type == "open_questions",
            CareStateRevision.target_id == question.id,
        ).count()
        assert revisions_before >= 1
    finally:
        db.close()

    resumed = client.patch(
        f"/api/v1/registered-actions/{action_id}/status",
        headers=headers(session),
        json={
            "status": "approved",
            "expected_version": blocked.json()["version"],
        },
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["requires_confirmation"] is False

    db = TestSessionLocal()
    try:
        question = db.query(OpenQuestion).filter(OpenQuestion.id == linked[0].id).one()
        assert question.status == "closed"
        assert question.answered_at is None
        assert question.closed_reason.startswith("automatically_superseded")
        assert db.query(CareStateRevision).filter(
            CareStateRevision.person_id == session["person"]["id"],
            CareStateRevision.target_type == "open_questions",
            CareStateRevision.target_id == question.id,
        ).count() > revisions_before
    finally:
        db.close()


def test_approved_action_and_linked_reminder_can_be_assigned_to_active_invited_caregiver():
    from app.models.action import Action
    from app.models.privacy_delivery import AuditLogEvent
    from app.models.reminder import CareReminder

    client = TestClient(app)
    primary = create_session(client, "Action creator")
    invite = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=headers(primary),
        json={"email": "action-owner@example.test"},
    )
    assert invite.status_code == 201, invite.text
    accepted = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invite.json()["invitation_token"],
            "email": "action-owner@example.test",
            "password": "action-owner-password-456",
            "name": "Action owner",
        },
    )
    assert accepted.status_code == 201, accepted.text
    responsible_id = accepted.json()["caregiver_id"]

    evidence = create_evidence(client, primary)
    payload = approval_payload(
        evidence["id"],
        idempotency_key="shared-action-assignment-key",
        suggestion_id="open-loop:shared-action-assignment",
        responsible_caregiver_id=responsible_id,
        create_reminder=True,
        reminder_due_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
    )
    approved = client.post(
        f"/api/v1/registered-actions/{primary['person']['id']}/approve",
        headers=headers(primary),
        json=payload,
    )
    assert approved.status_code == 201, approved.text
    assert approved.json()["created_by_caregiver_id"] == primary["caregiver"]["id"]
    assert approved.json()["responsible_caregiver_id"] == primary["caregiver"]["id"]
    assert approved.json()["pending_assignment_transfer_id"]

    db = TestSessionLocal()
    try:
        action = db.query(Action).filter_by(id=approved.json()["id"]).one()
        reminder = db.query(CareReminder).filter_by(action_id=action.id).one()
        assert action.created_by_caregiver_id == primary["caregiver"]["id"]
        assert action.responsible_caregiver_id == primary["caregiver"]["id"]
        assert reminder.created_by_caregiver_id == primary["caregiver"]["id"]
        assert reminder.assigned_to_caregiver_id == primary["caregiver"]["id"]
        audit = db.query(AuditLogEvent).filter_by(
            action="care.action.responsibility_assigned",
            target_type="registered_action",
            target_id=action.id,
        ).one()
        assert audit.actor_id == primary["caregiver"]["id"]
        assert audit.record_metadata["responsible_caregiver_id"] == primary["caregiver"]["id"]
        assert audit.record_metadata["proposed_responsible_caregiver_id"] == responsible_id
    finally:
        db.close()

    accepted_transfer = client.post(
        f"/api/v1/caregiver-access/responsibility-transfers/{approved.json()['pending_assignment_transfer_id']}/accept",
        headers=headers(accepted),
        json={},
    )
    assert accepted_transfer.status_code == 200, accepted_transfer.text
    db = TestSessionLocal()
    try:
        action = db.query(Action).filter_by(id=approved.json()["id"]).one()
        reminder = db.query(CareReminder).filter_by(action_id=action.id).one()
        assert action.responsible_caregiver_id == responsible_id
        assert reminder.assigned_to_caregiver_id == responsible_id
    finally:
        db.close()


def test_registered_action_cannot_be_assigned_to_foreign_caregiver():
    client = TestClient(app)
    primary = create_session(client, "Action owner")
    foreign = create_session(client, "Foreign caregiver")
    evidence = create_evidence(client, primary)
    rejected = client.post(
        f"/api/v1/registered-actions/{primary['person']['id']}/approve",
        headers=headers(primary),
        json=approval_payload(
            evidence["id"],
            idempotency_key="foreign-action-assignment-key",
            suggestion_id="open-loop:foreign-action-assignment",
            responsible_caregiver_id=foreign["caregiver"]["id"],
        ),
    )
    assert rejected.status_code == 403, rejected.text

def test_registered_action_status_reconciliation_uses_persisted_action_source(monkeypatch):
    from app.api import registered_actions as registered_actions_module

    calls = []
    monkeypatch.setattr(
        registered_actions_module,
        "execute_care_continuity_reconciliation",
        lambda db, person_id, **kwargs: calls.append({
            "person_id": person_id,
            **kwargs,
        }) or {"workflow": kwargs["workflow"], "stages": {"reconciliation": "staged_in_caller_transaction"}},
    )

    client = TestClient(app)
    session = create_session(client, "Action reconciliation recipient")
    evidence = create_evidence(client, session)
    approved = client.post(
        f"/api/v1/registered-actions/{session['person']['id']}/approve",
        headers=headers(session),
        json=approval_payload(
            evidence["id"],
            idempotency_key="action-reconciliation-source-key",
            suggestion_id="action-reconciliation-source-suggestion",
        ),
    )
    assert approved.status_code == 201, approved.text
    assert calls == []

    updated = client.patch(
        f"/api/v1/registered-actions/{approved.json()['id']}/status",
        headers=headers(session),
        json={
            "status": "in_progress",
            "expected_version": approved.json()["version"],
            "reason": "Caregiver started the follow-up.",
        },
    )
    assert updated.status_code == 200, updated.text
    assert calls == [{
        "person_id": session["person"]["id"],
        "workflow": "registered_action_status_changed",
        "source_action_id": approved.json()["id"],
    }]



def test_registered_action_assignment_requires_manage_responsibilities_permission():
    from app.models.caregiver_access import CaregiverAccessGrant

    client = TestClient(app)
    session = create_session(client, "Restricted action assigner")
    evidence = create_evidence(client, session)
    db = TestSessionLocal()
    try:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=session["person"]["id"],
            caregiver_id=session["caregiver"]["id"],
        ).one()
        grant.role = "family"
        grant.can_manage_members = False
        grant.permissions = ["add_evidence"]
        db.commit()
    finally:
        db.close()

    response = client.post(
        f"/api/v1/registered-actions/{session['person']['id']}/approve",
        headers=headers(session),
        json=approval_payload(
            evidence["id"],
            responsible_caregiver_id="another-caregiver-id",
        ),
    )
    assert response.status_code == 403, response.text


def test_correction_invalidated_registered_action_requires_explicit_review_before_transition():
    client = TestClient(app)
    session = create_session(client, "Action dependency review")
    evidence = create_evidence(client, session)
    approved = client.post(
        f"/api/v1/registered-actions/{session['person']['id']}/approve",
        headers=headers(session),
        json=approval_payload(evidence["id"], idempotency_key="care-action-review-key-001"),
    )
    assert approved.status_code == 201, approved.text
    action = approved.json()

    db = TestSessionLocal()
    try:
        correction = Correction(
            id="correction-action-review",
            person_id=session["person"]["id"],
            target_type="care_event",
            target_id="event-action-review",
            original_text="Original source",
            corrected_text="Corrected source",
            reason="Caregiver correction",
            caregiver_id=session["caregiver"]["id"],
            processing_status="completed",
            processing_attempts=1,
        )
        db.add(correction)
        db.flush()
        db.add_all([
            CareStateRevision(
                person_id=session["person"]["id"],
                target_type="care_events",
                target_id="event-action-review",
                revision_number=1,
                change_kind="created",
            ),
            CareStateRevision(
                person_id=session["person"]["id"],
                target_type="care_events",
                target_id="event-action-review",
                revision_number=2,
                change_kind="corrected",
            ),
        ])
        db.add(CareDependencyReassessment(
            id="reassessment-action-review",
            person_id=session["person"]["id"],
            correction_id=correction.id,
            changed_record_type="care_event",
            changed_record_id="event-action-review",
            dependent_type="action",
            dependent_id=action["id"],
            consumer_kind="action",
            dependency_path=[
                {"record_type": "care_event", "record_id": "event-action-review"},
                {"record_type": "action", "record_id": action["id"]},
            ],
            prerequisite_revision_vector=[{
                "record_type": "care_event",
                "record_id": "event-action-review",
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

    blocked = client.patch(
        f"/api/v1/registered-actions/{action['id']}/status",
        headers=headers(session),
        json={"status": "in_progress", "expected_version": action["version"]},
    )
    assert blocked.status_code == 409, blocked.text
    assert "care information that changed" in blocked.json()["detail"]

    reviewed = client.post(
        f"/api/v1/registered-actions/{action['id']}/review-dependency",
        headers=headers(session),
        json={
            "outcome": "still_valid",
            "reason": "I reviewed the corrected care information and this action remains appropriate.",
            "expected_version": action["version"],
        },
    )
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["dependency_reassessment_status"] == "no_pending_reassessment"
    db = TestSessionLocal()
    try:
        review = db.query(CareDependencyReassessment).filter_by(
            person_id=session["person"]["id"],
            dependent_type="action",
            dependent_id=action["id"],
            outcome_status="reviewed_current",
        ).one()
        assert review.prerequisite_revision_vector == [{
            "record_type": "care_event",
            "record_id": "event-action-review",
            "revision_table": "care_events",
            "revision_number": 2,
            "revision_status": "known",
        }]
    finally:
        db.close()

    transitioned = client.patch(
        f"/api/v1/registered-actions/{action['id']}/status",
        headers=headers(session),
        json={"status": "in_progress", "expected_version": reviewed.json()["version"]},
    )
    assert transitioned.status_code == 200, transitioned.text
    assert transitioned.json()["status"] == "in_progress"
