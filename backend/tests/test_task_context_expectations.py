from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.core.database import Base, get_db, SessionLocal as DefaultSessionLocal
from app.main import app
from app.models.care import Evidence, CareEvent, Caregiver
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.care_continuity import EvidenceReviewRecord, CareActionOutcome, CareRecordRelationship, CareStateRevision
from app.models.uncertainty import OpenQuestion, Contradiction
from app.models.privacy_delivery import HandoffDraft
from app.models.open_loop import OpenLoopRecord
from app.models.open_loop_intelligence import OpenLoopIntelligence, OpenLoopIntelligenceRevision
from app.services.task_context_engine import seed_task_context_contract
from app.services.lcr_context import build_lcr_context

engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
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


def _session(client, name):
    response = client.post("/api/v1/sessions/anonymous", json={"name": name, "caregiver_name": "Caregiver"})
    assert response.status_code == 201, response.text
    body = response.json()
    return body, {"Authorization": f"Bearer {body['access_token']}"} 


def _loop(client, headers, **overrides):
    payload = {
        "loop_type": "follow_up",
        "title": "Confirm the follow-up appointment",
        "description": "A follow-up was recommended; appointment status is not known.",
        "evidence": [{"kind": "caregiver_report", "text": "Follow-up was recommended."}],
    }
    payload.update(overrides)
    response = client.post("/api/v1/open-loops", headers=headers, json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def _evidence(person_id, caregiver_id):
    db = TestSessionLocal()
    try:
        row = Evidence(
            person_id=person_id,
            type="documented_record",
            source_text="Persisted appointment confirmation",
            uploaded_by_caregiver_id=caregiver_id,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.id
    finally:
        db.close()


def test_task_context_expectations_are_person_scoped_versioned_and_gate_closure():
    client = TestClient(app)
    identity, headers = _session(client, "Care recipient")
    other_identity, other_headers = _session(client, "Different care recipient")
    loop = _loop(client, headers)
    source_id = _evidence(identity["person"]["id"], identity["caregiver"]["id"])
    db = TestSessionLocal()
    try:
        event = CareEvent(
            person_id=identity["person"]["id"],
            event_type="appointment_recommendation",
            title="Follow-up recommended",
            description="A follow-up was recommended.",
            created_by_caregiver_id=identity["caregiver"]["id"],
        )
        db.add(event)
        db.commit()
        db.refresh(event)
        event_id = event.id
    finally:
        db.close()

    payload = {
        "task_statement": "Confirm whether the recommended follow-up appointment has been scheduled.",
        "context_note": "The recommendation is recorded. Scheduling has not been confirmed.",
        "context_refs": [
            {"type": "evidence", "id": source_id},
            {"type": "care_event", "id": event_id},
        ],
        "expectations": [{
            "id": "appointment-confirmed",
            "outcome": "The appointment is scheduled and its details are recorded.",
            "acceptance_criteria": ["A date is recorded", "The provider is identified"],
            "status": "pending",
            "evidence_ids": [],
        }],
        "owner_caregiver_id": identity["caregiver"]["id"],
        "due_at": "2026-12-15T12:00:00+00:00",
        "expected_revision": 1,
        "change_reason": "Initial caregiver review",
    }
    saved = client.put(f"/api/v1/open-loops/{loop['id']}/intelligence", headers=headers, json=payload)
    assert saved.status_code == 200, saved.text
    assert saved.json()["revision"] == 2
    assert saved.json()["owner_caregiver_id"] == identity["caregiver"]["id"]
    assert saved.json()["due_at"] == "2026-12-15T12:00:00+00:00"
    assert saved.json()["evaluation"]["completion_is_proven"] is False
    assert {item["type"] for item in saved.json()["context_sources"]} == {"evidence", "care_event"}
    event_source = next(item for item in saved.json()["context_sources"] if item["type"] == "care_event")
    assert event_source["label"] == "Follow-up recommended"

    board = client.get("/api/v1/open-loops/intelligence/board", headers=headers)
    assert board.status_code == 200, board.text
    assert board.json()["total"] == 1
    assert board.json()["items"][0]["plan"]["task_statement"] == payload["task_statement"]
    assert board.json()["items"][0]["responsibility"]["owner_assignment_active"] is True
    options = client.get(f"/api/v1/open-loops/{loop['id']}/intelligence/evidence-options", headers=headers)
    assert options.status_code == 200, options.text
    assert any(item["id"] == source_id for item in options.json()["items"])

    hidden = client.get(f"/api/v1/open-loops/{loop['id']}/intelligence", headers=other_headers)
    assert hidden.status_code == 404

    close_payload = {
        "text": "Attempted closure without outcome evidence",
        "evidence": [{"evidence_id": source_id}],
        "expected_version": loop["version"],
    }
    blocked = client.post(f"/api/v1/open-loops/{loop['id']}/close", headers=headers, json=close_payload)
    assert blocked.status_code == 409
    assert "intended outcome" in blocked.json()["detail"]

    revised_payload = {
        **payload,
        "expected_revision": 2,
        "expectations": [{
            **payload["expectations"][0],
            "status": "satisfied",
            "evidence_ids": [source_id],
        }],
        "change_reason": "Caregiver linked the persisted appointment evidence",
    }
    revised = client.put(f"/api/v1/open-loops/{loop['id']}/intelligence", headers=headers, json=revised_payload)
    assert revised.status_code == 200, revised.text
    assert revised.json()["revision"] == 3
    assert revised.json()["evaluation"]["completion_is_proven"] is True

    db = TestSessionLocal()
    try:
        db.add(EvidenceReviewRecord(
            evidence_id=source_id,
            person_id=identity["person"]["id"],
            review_type="quality",
            outcome="insufficient",
            rationale="The source does not establish the claimed appointment details.",
            criteria=["source_support"],
            policy_version="test-policy-v1",
            source_attribution_snapshot="caregiver-uploaded record",
            reviewed_by_caregiver_id=identity["caregiver"]["id"],
        ))
        db.commit()
    finally:
        db.close()
    refreshed = client.get(f"/api/v1/open-loops/{loop['id']}/intelligence", headers=headers)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["evaluation"]["completion_is_proven"] is False
    assert refreshed.json()["supporting_sources"][0]["availability"] == "review_blocked"
    linked_context_evidence = next(
        item for item in refreshed.json()["context_sources"]
        if item["type"] == "evidence" and item["id"] == source_id
    )
    assert linked_context_evidence["availability"] == "review_blocked"
    blocked_options = client.get(f"/api/v1/open-loops/{loop['id']}/intelligence/evidence-options", headers=headers)
    blocked_source = next(item for item in blocked_options.json()["items"] if item["id"] == source_id)
    assert blocked_source["availability"] == "review_blocked"

    db = TestSessionLocal()
    try:
        tracked_loop = db.query(OpenLoopRecord).filter_by(id=loop["id"]).one()
        tracked_loop.outcome_status = "outcome_verified"
        db.commit()
    finally:
        db.close()
    adverse_review_close = client.post(
        f"/api/v1/open-loops/{loop['id']}/close",
        headers=headers,
        json={
            "text": "Attempt closure using source that has since been contested",
            "evidence": [{"evidence_id": source_id}],
            "expected_version": loop["version"],
        },
    )
    assert adverse_review_close.status_code == 409
    assert "adverse latest review" in adverse_review_close.json()["detail"]

    history = client.get(f"/api/v1/open-loops/{loop['id']}/intelligence/history", headers=headers)
    assert history.status_code == 200, history.text
    assert [item["revision"] for item in history.json()] == [3, 2, 1]

    stale = client.put(f"/api/v1/open-loops/{loop['id']}/intelligence", headers=headers, json=payload | {"expected_revision": 2})
    assert stale.status_code == 409


def test_satisfied_expectation_requires_person_scoped_persisted_evidence():
    client = TestClient(app)
    identity, headers = _session(client, "Care recipient")
    loop = _loop(client, headers)
    payload = {
        "task_statement": "Confirm the next care step.",
        "expectations": [{
            "id": "confirmed",
            "outcome": "The next step is confirmed.",
            "acceptance_criteria": ["A source is recorded"],
            "status": "satisfied",
            "evidence_ids": ["not-a-real-evidence-id"],
        }],
        "expected_revision": 1,
        "change_reason": "Caregiver attempted to link outcome evidence",
    }
    response = client.put(f"/api/v1/open-loops/{loop['id']}/intelligence", headers=headers, json=payload)
    assert response.status_code == 404



def test_source_revision_inheritance_appends_context_without_overwriting_caregiver_expectations():
    client = TestClient(app)
    identity, headers = _session(client, "Care recipient")
    loop_payload = _loop(client, headers)
    evidence_id = _evidence(identity["person"]["id"], identity["caregiver"]["id"])
    db = TestSessionLocal()
    try:
        loop = db.query(OpenLoopRecord).filter_by(
            id=loop_payload["id"], person_id=identity["person"]["id"]
        ).one()
        event = CareEvent(
            person_id=identity["person"]["id"],
            event_type="follow_up_recommendation",
            title="Follow-up recommended",
            description="A follow-up was recommended.",
            created_by_caregiver_id=identity["caregiver"]["id"],
        )
        db.add(event)
        db.flush()
        event_id = event.id
        db.commit()
    finally:
        db.close()

    caregiver_plan = client.put(
        f"/api/v1/open-loops/{loop_payload['id']}/intelligence",
        headers=headers,
        json={
            "task_statement": "Follow up on the caregiver-reported concern.",
            "context_note": "Original source context.",
            "context_refs": [],
            "expectations": [{
                "id": "caregiver-defined-outcome",
                "outcome": "The caregiver-defined follow-up is addressed.",
                "acceptance_criteria": ["The outcome is recorded."],
                "status": "pending",
                "evidence_ids": [],
            }],
            "expected_revision": 1,
            "change_reason": "Caregiver defined the intended outcome.",
        },
    )
    assert caregiver_plan.status_code == 200, caregiver_plan.text

    db = TestSessionLocal()
    try:
        loop = db.query(OpenLoopRecord).filter_by(
            id=loop_payload["id"], person_id=identity["person"]["id"]
        ).one()
        seed_task_context_contract(
            db, loop=loop, caregiver_id=identity["caregiver"]["id"],
            context_refs=[
                {"type": "evidence", "id": evidence_id},
                {"type": "care_event", "id": event_id},
            ],
            context_note="This later source note must not replace the caregiver's context.",
            expectations=[{
                "id": "source-generated-outcome",
                "outcome": "Do not overwrite the caregiver's intended outcome.",
                "acceptance_criteria": ["Do not overwrite criteria."],
            }],
            change_reason="Later source revision.",
        )
        db.commit()
        plan = db.query(OpenLoopIntelligence).filter_by(loop_id=loop_payload["id"]).one()
        revisions = db.query(OpenLoopIntelligenceRevision).filter_by(
            loop_id=loop_payload["id"]
        ).order_by(OpenLoopIntelligenceRevision.revision.asc()).all()
        assert plan.revision == 3
        assert {tuple((ref["type"], ref["id"])) for ref in plan.context_refs} == {
            ("evidence", evidence_id), ("care_event", event_id),
        }
        assert plan.context_note == "Original source context."
        assert plan.expectations[0]["id"] == "caregiver-defined-outcome"
        assert [row.revision for row in revisions] == [1, 2, 3]
    finally:
        db.close()



def test_new_responsibility_gets_default_contract_and_inherits_its_person_scoped_lcr_origin_context():
    client = TestClient(app)
    identity, headers = _session(client, "Care recipient")
    db = TestSessionLocal()
    try:
        event = CareEvent(
            person_id=identity["person"]["id"],
            event_type="daily_care_observation",
            title="Caregiver recorded a change",
            description="A change was recorded during Daily Care.",
            created_by_caregiver_id=identity["caregiver"]["id"],
        )
        db.add(event)
        db.commit()
        db.refresh(event)
        event_id = event.id
    finally:
        db.close()
    loop = _loop(client, headers, source_type="daily_care_entry", source_id=event_id)
    response = client.get(f"/api/v1/open-loops/{loop['id']}/intelligence", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["configured"] is True
    assert {"type": "care_event", "id": event_id} in response.json()["context_refs"]
    assert response.json()["expectations"][0]["id"] == "caregiver-follow-through"
    assert "system_default" not in response.json()["expectations"][0]
    assert response.json()["context_sources"][0]["availability"] == "available"
    prerequisite = _loop(client, headers, title="Clinic response is recorded")
    dependent = _loop(client, headers, title="Arrange the next appointment")
    dependency = client.post(
        f"/api/v1/open-loops/{dependent['id']}/dependencies",
        headers=headers,
        json={"prerequisite_id": prerequisite["id"], "mandatory": True},
    )
    assert dependency.status_code == 200, dependency.text

    db = TestSessionLocal()
    try:
        shared_context = build_lcr_context(
            db,
            identity["person"]["id"],
            caregiver_id=identity["caregiver"]["id"],
            only_sources={"open_loop_records", "open_loop_intelligence", "open_loop_dependencies"},
        )
        projected_plan = next(
            item for item in shared_context["sources"]["open_loop_intelligence"]["items"]
            if item["loop_id"] == loop["id"]
        )
        assert projected_plan["expectations"][0]["id"] == "caregiver-follow-through"
        assert "system_default" not in projected_plan["expectations"][0]
        assert "not independent clinical verification" in projected_plan["interpretation_limit"]
        assert "owner_caregiver_id" not in projected_plan
        projected_loop = next(
            item for item in shared_context["sources"]["open_loop_records"]["items"]
            if item["id"] == loop["id"]
        )
        assert projected_loop["status"] == "open"
        assert "assigned_caregiver_id" not in projected_loop
        dependency_item = shared_context["sources"]["open_loop_dependencies"]["items"][0]
        assert dependency_item["prerequisite_title"] == "Clinic response is recorded"
        assert dependency_item["dependent_title"] == "Arrange the next appointment"
        assert dependency_item["is_active"] is True
        assert "workflow prerequisite" in dependency_item["interpretation_limit"]
    finally:
        db.close()
    history = client.get(
        f"/api/v1/open-loops/{loop['id']}/intelligence/history",
        headers=headers,
    )
    assert history.status_code == 200, history.text
    assert "system_default" not in history.json()[0]["snapshot"]["expectations"][0]

    db = TestSessionLocal()
    try:
        tracked = db.query(OpenLoopRecord).filter_by(id=loop["id"]).one()
        seed_task_context_contract(
            db, loop=tracked, caregiver_id=identity["caregiver"]["id"],
            context_refs=[{"type": "care_event", "id": event_id}],
            context_note="The caregiver-approved Daily Care follow-up is the active context.",
            expectations=[{
                "id": "daily-care-follow-up",
                "outcome": "The caregiver-approved next step is addressed and its outcome is recorded.",
                "acceptance_criteria": ["The action and outcome are recorded with their source."],
            }],
            change_reason="Daily Care accepted a specific follow-up responsibility.",
            replace_system_default_expectations=True,
        )
        db.commit()
        plan = db.query(OpenLoopIntelligence).filter_by(loop_id=loop["id"]).one()
        assert plan.revision == 2
        assert plan.context_note == "The caregiver-approved Daily Care follow-up is the active context."
        assert plan.expectations[0]["id"] == "daily-care-follow-up"
        revisions = db.query(OpenLoopIntelligenceRevision).filter_by(loop_id=loop["id"]).order_by(
            OpenLoopIntelligenceRevision.revision.asc()
        ).all()
        assert [row.revision for row in revisions] == [1, 2]
    finally:
        db.close()



def test_task_context_resolves_questions_conflicts_relationships_and_action_outcomes():
    client = TestClient(app)
    identity, headers = _session(client, "Care recipient")
    db = TestSessionLocal()
    try:
        person_id = identity["person"]["id"]
        question = OpenQuestion(
            person_id=person_id,
            question="Has the specialist confirmed the follow-up date?",
            subject_type="appointment",
            subject_id="appointment-not-yet-booked",
            created_by_caregiver_id=identity["caregiver"]["id"],
        )
        contradiction = Contradiction(
            person_id=person_id,
            subject_type="care_assertion",
            subject_id="assertion-medication",
            field="medication_status",
            description="The caregiver report and the written record disagree.",
            resolution_status="unresolved",
        )
        event = CareEvent(
            person_id=person_id,
            event_type="medication_review",
            title="Medication review recorded",
            description="The caregiver recorded a medication review.",
            created_by_caregiver_id=identity["caregiver"]["id"],
        )
        evidence = Evidence(
            person_id=person_id,
            type="caregiver_note",
            source_text="The pharmacy confirmed the medication list was reviewed.",
            uploaded_by_caregiver_id=identity["caregiver"]["id"],
        )
        db.add_all([event, evidence])
        db.flush()
        relationship = CareRecordRelationship(
            person_id=person_id,
            source_type="care_event",
            source_id=event.id,
            relationship_type="supported_by",
            target_type="evidence",
            target_id=evidence.id,
            relationship_version=1,
            created_by_caregiver_id=identity["caregiver"]["id"],
        )
        latest_relationship = CareRecordRelationship(
            person_id=person_id,
            source_type="care_event",
            source_id=event.id,
            relationship_type="supported_by_current",
            target_type="evidence",
            target_id=evidence.id,
            relationship_version=2,
            created_by_caregiver_id=identity["caregiver"]["id"],
        )
        outcome = CareActionOutcome(
            person_id=person_id,
            action_id="registered-action-medication-review",
            action_type="registered_action",
            outcome_status="reported",
            notes="The caregiver recorded the response; independent confirmation is still outstanding.",
            created_by_caregiver_id=identity["caregiver"]["id"],
        )
        state_revision = CareStateRevision(
            person_id=person_id,
            target_type="care_event",
            target_id=event.id,
            revision_number=2,
            change_kind="updated",
            before_state="{}",
            after_state="{}",
            evidence_ids=[evidence.id],
            changed_by_caregiver_id=identity["caregiver"]["id"],
        )
        handoff = HandoffDraft(
            person_id=person_id,
            caregiver_id=identity["caregiver"]["id"],
            request_id="task-context-handoff",
            request_fingerprint="a" * 64,
            purpose="next_caregiver_handoff",
            audience="family",
            window_days=7,
            structured_content={},
            source_snapshot={},
            generation_metadata={},
            generation_status="generated",
            validation_status="passed",
            review_status="pending_review",
        )
        db.add_all([question, contradiction, relationship, latest_relationship, outcome, state_revision, handoff])
        db.commit()
        question_id, contradiction_id = question.id, contradiction.id
        event_id, evidence_id = event.id, evidence.id
        relationship_id, old_relationship_id = latest_relationship.id, relationship.id
        outcome_id, handoff_id = outcome.id, handoff.id
        state_revision_id = state_revision.id
    finally:
        db.close()

    loop = _loop(
        client,
        headers,
        source_type="care_event",
        source_id=event_id,
        evidence=[
            {"open_question_id": question_id},
            {"contradiction_id": contradiction_id},
            {"care_record_relationship_id": old_relationship_id},
            {"care_action_outcome_id": outcome_id},
            {"care_state_revision_id": state_revision_id},
            {"handoff_draft_id": handoff_id},
        ],
    )
    response = client.get(
        f"/api/v1/open-loops/{loop['id']}/intelligence",
        headers=headers,
    )
    assert response.status_code == 200, response.text
    sources = {
        item["type"]: item
        for item in response.json()["context_sources"]
    }
    assert sources["open_question"]["status"] == "open"
    assert "specialist" in sources["open_question"]["label"]
    assert sources["contradiction"]["status"] == "unresolved"
    latest_relation_source = next(
        item for item in response.json()["context_sources"]
        if item["type"] == "care_record_relationship" and item["id"] == relationship_id
    )
    old_relation_source = next(
        item for item in response.json()["context_sources"]
        if item["type"] == "care_record_relationship" and item["id"] == old_relationship_id
    )
    assert latest_relation_source["status"] == "supported_by_current"
    assert latest_relation_source["availability"] == "available"
    assert old_relation_source["availability"] == "historical"
    assert sources["evidence"]["id"] == evidence_id
    assert sources["care_action_outcome"]["status"] == "reported"
    assert "independent confirmation" in sources["care_action_outcome"]["label"]
    assert sources["care_state_revision"]["status"] == "updated"
    assert sources["care_state_revision"]["revision"] == 2
    assert sources["handoff_draft"]["status"] == "pending_review"
    assert sources["handoff_draft"]["validation_status"] == "passed"

    context_options = client.get(
        f"/api/v1/open-loops/{loop['id']}/intelligence/context-options",
        headers=headers,
    )
    assert context_options.status_code == 200, context_options.text
    option_keys = {
        (item["type"], item["id"])
        for item in context_options.json()["items"]
    }
    assert ("open_question", question_id) in option_keys
    assert ("contradiction", contradiction_id) in option_keys
    assert ("care_record_relationship", relationship_id) in option_keys
    assert ("care_action_outcome", outcome_id) in option_keys
    assert ("care_state_revision", state_revision_id) in option_keys
    assert ("handoff_draft", handoff_id) in option_keys

    board = client.get("/api/v1/open-loops/intelligence/board", headers=headers)
    assert board.status_code == 200, board.text
    board_item = next(
        item for item in board.json()["items"]
        if item["responsibility"]["id"] == loop["id"]
    )
    assert any(
        item["type"] == "care_record_relationship" and item["id"] == relationship_id
        and item["availability"] == "available"
        for item in board_item["context_sources"]
    )
    assert any(
        item["type"] == "care_record_relationship" and item["id"] == old_relationship_id
        and item["availability"] == "historical"
        for item in board_item["context_sources"]
    )
    assert any(
        item["type"] == "evidence" and item["id"] == evidence_id
        for item in board_item["context_sources"]
    )

    db = TestSessionLocal()
    try:
        changed_question = db.query(OpenQuestion).filter_by(id=question_id).one()
        changed_question.updated_at = datetime.now(timezone.utc) + timedelta(days=1)
        db.commit()
    finally:
        db.close()

    refreshed = client.get(
        f"/api/v1/open-loops/{loop['id']}/intelligence",
        headers=headers,
    )
    assert refreshed.status_code == 200, refreshed.text
    changed_source = next(
        item for item in refreshed.json()["context_sources"]
        if item["type"] == "open_question"
    )
    assert changed_source["availability"] == "changed_since_review"

    refreshed_board = client.get("/api/v1/open-loops/intelligence/board", headers=headers)
    refreshed_item = next(
        item for item in refreshed_board.json()["items"]
        if item["responsibility"]["id"] == loop["id"]
    )
    assert any(
        item["kind"] == "context_source_changed"
        for item in refreshed_item["deviations"]
    )


def test_responsibility_board_exposes_live_prerequisite_state():
    client = TestClient(app)
    _, headers = _session(client, "Care recipient")
    prerequisite = _loop(client, headers, title="Confirm the clinic has the referral")
    dependent = _loop(client, headers, title="Arrange the specialist visit")
    linked = client.post(
        f"/api/v1/open-loops/{dependent['id']}/dependencies",
        headers=headers,
        json={"prerequisite_id": prerequisite["id"], "mandatory": True},
    )
    assert linked.status_code == 200, linked.text
    board = client.get("/api/v1/open-loops/intelligence/board", headers=headers)
    assert board.status_code == 200, board.text
    item = next(
        value for value in board.json()["items"]
        if value["responsibility"]["id"] == dependent["id"]
    )
    assert item["responsibility"]["dependency_blocked"] is True
    assert linked.json()["blocked"] is True
    assert len(item["responsibility"]["dependencies"]) == 1
    assert item["responsibility"]["dependencies"][0]["prerequisite_id"] == prerequisite["id"]
    assert item["responsibility"]["dependencies"][0]["title"] == "Confirm the clinic has the referral"
    assert item["responsibility"]["dependencies"][0]["status"] == "open"
    assert item["responsibility"]["dependencies"][0]["mandatory"] is True



def test_responsibility_board_orders_by_effective_plan_due_time():
    client = TestClient(app)
    _, headers = _session(client, "Care recipient")
    later = _loop(client, headers, title="Later care follow-up")
    sooner = _loop(client, headers, title="Earlier care follow-up")

    def set_due(loop, due_at):
        saved = client.put(
            f"/api/v1/open-loops/{loop['id']}/intelligence",
            headers=headers,
            json={
                "task_statement": loop["title"],
                "context_note": "The due time was explicitly chosen by the caregiver.",
                "context_refs": [],
                "expectations": [{
                    "id": "caregiver-follow-through",
                    "outcome": "The caregiver's chosen next step or reason for not proceeding is recorded.",
                    "acceptance_criteria": ["The action or reason is saved with its source."],
                    "status": "pending",
                    "evidence_ids": [],
                }],
                "due_at": due_at,
                "expected_revision": 1,
                "change_reason": "Caregiver set the responsibility due time.",
            },
        )
        assert saved.status_code == 200, saved.text

    set_due(later, "2026-12-18T12:00:00+00:00")
    set_due(sooner, "2026-12-13T12:00:00+00:00")
    board = client.get("/api/v1/open-loops/intelligence/board", headers=headers)
    assert board.status_code == 200, board.text
    assert [item["responsibility"]["id"] for item in board.json()["items"]] == [
        sooner["id"], later["id"],
    ]



def test_missing_origin_source_remains_visible_in_task_context():
    client = TestClient(app)
    _, headers = _session(client, "Care recipient")
    loop = _loop(
        client, headers,
        source_type="care_event",
        source_id="source-event-no-longer-present",
    )
    response = client.get(
        f"/api/v1/open-loops/{loop['id']}/intelligence",
        headers=headers,
    )
    assert response.status_code == 200, response.text
    missing = next(
        item for item in response.json()["context_sources"]
        if item["type"] == "care_event"
    )
    assert missing["id"] == "source-event-no-longer-present"
    assert missing["availability"] == "missing"

    preserved = client.put(
        f"/api/v1/open-loops/{loop['id']}/intelligence",
        headers=headers,
        json={
            "task_statement": "Review the original care concern.",
            "context_note": "The original source is no longer available and must remain visible.",
            "context_refs": response.json()["context_refs"],
            "expectations": [{
                "id": "caregiver-follow-through",
                "outcome": "The caregiver's next step or reason for not proceeding is recorded.",
                "acceptance_criteria": ["The action or reason is saved with its source."],
                "status": "pending",
                "evidence_ids": [],
            }],
            "expected_revision": 1,
            "change_reason": "Caregiver reviewed the missing original source.",
        },
    )
    assert preserved.status_code == 200, preserved.text
    assert next(
        item for item in preserved.json()["context_sources"]
        if item["type"] == "care_event"
    )["availability"] == "missing"

    injected = client.put(
        f"/api/v1/open-loops/{loop['id']}/intelligence",
        headers=headers,
        json={
            "task_statement": "Review the original care concern.",
            "context_note": "Attempt to add an unrelated missing source.",
            "context_refs": [
                *response.json()["context_refs"],
                {"type": "care_event", "id": "another-unrelated-missing-source"},
            ],
            "expectations": [{
                "id": "caregiver-follow-through",
                "outcome": "The caregiver's next step or reason for not proceeding is recorded.",
                "acceptance_criteria": ["The action or reason is saved with its source."],
                "status": "pending",
                "evidence_ids": [],
            }],
            "expected_revision": 2,
            "change_reason": "Attempted to add an unverified context source.",
        },
    )
    assert injected.status_code == 404, injected.text



def test_responsibility_owner_can_be_another_active_caregiver_and_revocation_is_detected():
    client = TestClient(app)
    identity, headers = _session(client, "Shared care recipient")
    loop = _loop(client, headers)
    db = TestSessionLocal()
    try:
        secondary = Caregiver(
            name="Second caregiver",
            relationship="family",
            person_id=identity["person"]["id"],
        )
        db.add(secondary)
        db.flush()
        grant = CaregiverAccessGrant(
            person_id=identity["person"]["id"],
            caregiver_id=secondary.id,
            role="family",
            access_scope="full_record",
            status="active",
            permissions=[
                "view_lcr",
                "add_evidence",
                "manage_responsibilities",
                "manage_reminders",
                "manage_handoffs",
            ],
            granted_by_caregiver_id=identity["caregiver"]["id"],
        )
        db.add(grant)
        db.commit()
        secondary_id = secondary.id
    finally:
        db.close()

    assigned = client.put(
        f"/api/v1/open-loops/{loop['id']}/intelligence",
        headers=headers,
        json={
            "task_statement": "Confirm the next agreed care step.",
            "context_note": "The second caregiver accepted responsibility.",
            "context_refs": [],
            "expectations": [{
                "id": "caregiver-follow-through",
                "outcome": "The accepted next step or reason for not proceeding is recorded.",
                "acceptance_criteria": ["The action and outcome are saved with their source."],
                "status": "pending",
                "evidence_ids": [],
            }],
            "owner_caregiver_id": secondary_id,
            "expected_revision": 1,
            "change_reason": "Responsibility assigned to the second active caregiver.",
        },
    )
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["owner_caregiver_id"] == secondary_id

    board = client.get("/api/v1/open-loops/intelligence/board", headers=headers)
    item = next(value for value in board.json()["items"] if value["responsibility"]["id"] == loop["id"])
    assert item["responsibility"]["owner_name"] == "Second caregiver"
    assert item["responsibility"]["owner_assignment_active"] is True

    db = TestSessionLocal()
    try:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=identity["person"]["id"], caregiver_id=secondary_id,
        ).one()
        grant.status = "revoked"
        grant.revoked_at = datetime.now(timezone.utc)
        db.commit()
    finally:
        db.close()

    refreshed = client.get("/api/v1/open-loops/intelligence/board", headers=headers)
    item = next(value for value in refreshed.json()["items"] if value["responsibility"]["id"] == loop["id"])
    assert item["responsibility"]["owner_assignment_active"] is False
    assert any(value["kind"] == "owner_access_changed" for value in item["deviations"])
