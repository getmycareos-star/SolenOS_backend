import asyncio
import hashlib
import json
import time
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base, get_db
from app.main import app
from app.models.anonymous_session import AnonymousSession
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.capture_analysis import CaptureAnalysis
from app.models.care_continuity import CareAssertion, CareContinuityExecutionReceipt, CareDeltaRun, EvidenceObservation
from app.models.care import CareEvent, Caregiver, Correction, Evidence, Insight, Person
from app.models.care_continuity import CareRecordRelationship
from app.models.memory import ReasoningMemory
from app.models.open_loop import OpenLoopRecord, OpenLoopEvent
from app.models.uncertainty import OpenQuestion
from app.models.qwen_background_job import QwenBackgroundJob, QwenJobEvent
from app.services.learning import LearningEngine

engine = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def process_daily_capture_job(job_id, monkeypatch, extractor, *, expected_status="completed", delta_reconciler=None):
    from app.services import qwen_background_worker, delta_engine

    # Queue delays are intentional in production. Tests advance the persisted job
    # clock explicitly so the worker executes deterministically without sleeping.
    make_daily_capture_job_runnable(job_id)
    monkeypatch.setattr(qwen_background_worker, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(qwen_background_worker, "extract_review_candidates", extractor)
    if delta_reconciler is not None:
        monkeypatch.setattr(delta_engine, "reconcile_event", delta_reconciler)
    processed = asyncio.run(qwen_backgr
…[1 chars truncated — re-run with head/grep/tail for full output]…
y:
        teardown_db()


def test_treatment_change_question_links_to_latest_non_active_medication_status():
    from app.models.care_continuity import CareAssertion

    setup_db()
    try:
        seed_person_and_caregiver()
        client = TestClient(app)
        headers = session_headers("person-daily-test", "caregiver-daily-test")
        created = client.post(
            "/api/v1/care-continuity/medications",
            headers=headers,
            json={"name": "Example medicine"},
        )
        assert created.status_code == 201, created.text
        medication_id = created.json()["medication_id"]
        reviewed = client.post(
            f"/api/v1/care-continuity/medications/{medication_id}/review",
            headers=headers,
            json={},
        )
        assert reviewed.status_code == 200, reviewed.text

        db = TestingSessionLocal()
        try:
            paused_claim = CareAssertion(
                person_id="person-daily-test",
                subject_type="medication",
                subject_id=medication_id,
                field="medication_status",
                assertion_kind="current_state",
                asserted_value="paused",
                source_label="Caregiver-reviewed status",
                source_text="Caregiver reviewed the medication as paused.",
                evidence_ids=[],
                assertion_status="accepted",
                epistemic_state="reported",
                created_by_caregiver_id="caregiver-daily-test",
                updated_by_caregiver_id="caregiver-daily-test",
            )
            db.add(paused_claim)
            db.commit()
            paused_claim_id = str(paused_claim.id)
        finally:
            db.close()

        saved = client.post(
            "/api/v1/daily/log",
            headers=headers,
            json={
                "person_id": "person-daily-test",
                "caregiver_id": "caregiver-daily-test",
                "capture_kind": "medicine",
                "capture_idempotency_key": "medication-change-from-paused-001",
                "medications": [{
                    "medication_name": "Example medicine",
                    "medication_id": medication_id,
                    "status": "discontinued",
                    "note": "The prescriber reportedly confirmed that this medicine should be stopped.",
                }],
                "vitals": [],
                "scales": [],
                "notes": "",
            },
        )
        assert saved.status_code == 200, saved.text
        db = TestingSessionLocal()
        try:
            question = db.query(OpenQuestion).filter_by(
                person_id="person-daily-test",
                subject_type="medication",
                subject_id=medication_id,
                status="open",
            ).one()
            assert question.claim_id == paused_claim_id
        finally:
            db.close()
    finally:
        teardown_db()


def test_unmatched_medication_report_can_be_explicitly_linked_to_an_exact_name_record():
    setup_db()
    try:
        seed_person_and_caregiver()
        client = TestClient(app)
        headers = session_headers("person-daily-test", "caregiver-daily-test")
        saved = client.post(
            "/api/v1/daily/log",
            headers=headers,
            json={
                "person_id": "person-daily-test",
                "caregiver_id": "caregiver-daily-test",
                "capture_kind": "medicine",
                "capture_idempotency_key": "unmatched-medication-report-link-001",
                "medications": [{
                    "medication_name": "Example medicine",
                    "status": "discontinued",
                    "note": "The hospital paperwork reportedly says this medicine was discontinued.",
                }],
                "vitals": [],
                "scales": [],
                "notes": "",
            },
        )
        assert saved.status_code == 200, saved.text
        db = TestingSessionLocal()
        try:
            question = db.query(OpenQuestion).filter_by(
                person_id="person-daily-test",
                subject_type="medication_report",
                status="open",
            ).one()
            question_id = str(question.id)
            assert question.context[0]["reported_medication_name"] == "Example medicine"
            assert question.evidence_ids
        finally:
            db.close()

        created = client.post(
            "/api/v1/care-continuity/medications",
            headers=headers,
            json={"name": "Example medicine"},
        )
        assert created.status_code == 201, created.text
        medication_id = created.json()["medication_id"]

        linked = client.post(
            f"/api/v1/care-continuity/medication-reports/{question_id}/link",
            headers=headers,
            json={"medication_id": medication_id},
        )
        assert linked.status_code == 200, linked.text
        assert linked.json()["status"] == "linked_pending_professional_confirmation"
        replay = client.post(
            f"/api/v1/care-continuity/medication-reports/{question_id}/link",
            headers=headers,
            json={"medication_id": medication_id},
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["idempotent_replay"] is True

        reviewed = client.post(
            f"/api/v1/care-continuity/medications/{medication_id}/change-questions/{question_id}/review",
            headers=headers,
            json={
                "confirmed_status": "discontinued",
                "confirmation_source": "prescriber",
                "confirmation_details": "The prescriber confirmed discontinuation in the discharge plan.",
            },
        )
        assert reviewed.status_code == 200, reviewed.text
        assert reviewed.json()["clinical_verification"] == "not_independently_verified"
        review_replay = client.post(
            f"/api/v1/care-continuity/medications/{medication_id}/change-questions/{question_id}/review",
            headers=headers,
            json={
                "confirmed_status": "discontinued",
                "confirmation_source": "prescriber",
                "confirmation_details": "The prescriber confirmed discontinuation in the discharge plan.",
            },
        )
        assert review_replay.status_code == 200, review_replay.text
        assert review_replay.json()["idempotent_replay"] is True
        assert review_replay.json()["assertion_id"] == reviewed.json()["assertion_id"]

        db = TestingSessionLocal()
        try:
            question = db.query(OpenQuestion).filter_by(id=question_id, person_id="person-daily-test").one()
            assert question.subject_type == "medication"
            assert question.subject_id == medication_id
            assert question.claim_id
            assert any(
                item.get("source_kind") == "caregiver_explicit_medication_record_link"
                and item.get("linked_medication_id") == medication_id
                for item in question.context
            )
            assert question.status == "answered"
            status_claims = db.query(CareAssertion).filter_by(
                person_id="person-daily-test",
                subject_type="medication",
                subject_id=medication_id,
                field="medication_status",
                assertion_kind="current_state",
            ).all()
            assert any(row.asserted_value == "active" and row.assertion_status == "reported" for row in status_claims)
            assert any(row.asserted_value == "discontinued" and row.assertion_status == "accepted" for row in status_claims)
        finally:
            db.close()
    finally:
        teardown_db()


def test_unmatched_medication_report_cannot_link_to_a_different_name():
    setup_db()
    try:
        seed_person_and_caregiver()
        client = TestClient(app)
        headers = session_headers("person-daily-test", "caregiver-daily-test")
        saved = client.post(
            "/api/v1/daily/log",
            headers=headers,
            json={
                "person_id": "person-daily-test",
                "caregiver_id": "caregiver-daily-test",
                "capture_kind": "medicine",
                "capture_idempotency_key": "unmatched-medication-report-wrong-link-001",
                "medications": [{
                    "medication_name": "Example medicine",
                    "status": "discontinued",
                    "note": "A medicine change was reported.",
                }],
                "vitals": [],
                "scales": [],
                "notes": "",
            },
        )
        assert saved.status_code == 200, saved.text
        db = TestingSessionLocal()
        try:
            question = db.query(OpenQuestion).filter_by(
                person_id="person-daily-test",
                subject_type="medication_report",
                status="open",
            ).one()
            question_id = str(question.id)
        finally:
            db.close()
        created = client.post(
            "/api/v1/care-continuity/medications",
            headers=headers,
            json={"name": "Different medicine"},
        )
        assert created.status_code == 201, created.text
        linked = client.post(
            f"/api/v1/care-continuity/medication-reports/{question_id}/link",
            headers=headers,
            json={"medication_id": created.json()["medication_id"]},
        )
        assert linked.status_code == 422
        db = TestingSessionLocal()
        try:
            question = db.query(OpenQuestion).filter_by(id=question_id).one()
            assert question.subject_type == "medication_report"
            assert question.status == "open"
        finally:
            db.close()
    finally:
        teardown_db()


def test_multiple_open_medication_questions_rebase_and_remain_independently_reviewable():
    setup_db()
    try:
        seed_person_and_caregiver()
        client = TestClient(app)
        headers = session_headers("person-daily-test", "caregiver-daily-test")
        created = client.post(
            "/api/v1/care-continuity/medications",
            headers=headers,
            json={"name": "Example medicine"},
        )
        assert created.status_code == 201, created.text
        medication_id = created.json()["medication_id"]
        reviewed = client.post(
            f"/api/v1/care-continuity/medications/{medication_id}/review",
            headers=headers,
            json={},
        )
        assert reviewed.status_code == 200, reviewed.text

        saved = client.post(
            "/api/v1/daily/log",
            headers=headers,
            json={
                "person_id": "person-daily-test",
                "caregiver_id": "caregiver-daily-test",
                "capture_kind": "medicine",
                "capture_idempotency_key": "multiple-medication-questions-001",
                "medications": [{
                    "medication_name": "Example medicine",
                    "medication_id": medication_id,
                    "status": "dose_changed",
                    "note": "A caregiver reports that the prescriber changed the dose.",
                }],
                "vitals": [],
                "scales": [],
                "notes": "",
            },
        )
        assert saved.status_code == 200, saved.text

        db = TestingSessionLocal()
        try:
            first = db.query(OpenQuestion).filter_by(
                person_id="person-daily-test",
                subject_type="medication",
                subject_id=medication_id,
                status="open",
            ).one()
            assert first.claim_id
            sibling = OpenQuestion(
                person_id=first.person_id,
                question="A second source reports another medication instruction that needs confirmation.",
                subject_type="medication",
                subject_id=medication_id,
                claim_id=first.claim_id,
                intended_answerer_role="professional",
                intended_answerer_label="Prescribing professional or pharmacist",
                necessity=first.necessity,
                necessity_rationale=first.necessity_rationale,
                status="open",
                priority=first.priority,
                evidence_ids=list(first.evidence_ids or []),
                context=[{
                    "reported_change_kind": "discontinued",
                    "source_kind": "separate_caregiver_report",
                }],
                created_by_caregiver_id="caregiver-daily-test",
            )
            db.add(sibling)
            db.commit()
            first_question_id = str(first.id)
            sibling_id = str(sibling.id)
            original_claim_id = str(first.claim_id)
        finally:
            db.close()

        first_review = client.post(
            f"/api/v1/care-continuity/medications/{medication_id}/change-questions/{first_question_id}/review",
            headers=headers,
            json={
                "confirmed_status": "held",
                "confirmation_source": "prescriber",
                "confirmation_details": "The prescriber confirmed that the medicine should be held for now.",
            },
        )
        assert first_review.status_code == 200, first_review.text
        assert sibling_id in first_review.json()["rebased_open_question_ids"]
        assert first_review.json()["assertion_id"] != original_claim_id

        db = TestingSessionLocal()
        try:
            rebased = db.query(OpenQuestion).filter_by(id=sibling_id).one()
            assert rebased.status == "open"
            assert rebased.claim_id == first_review.json()["assertion_id"]
            assert any(
                item.get("source_kind") == "related_medication_review_rebase"
                for item in rebased.context
            )
        finally:
            db.close()

        second_review = client.post(
            f"/api/v1/care-continuity/medications/{medication_id}/change-questions/{sibling_id}/review",
            headers=headers,
            json={
                "confirmed_status": "paused",
                "confirmation_source": "pharmacist",
                "confirmation_details": "The pharmacist confirmed that the medicine remains paused.",
            },
        )
        assert second_review.status_code == 200, second_review.text
        assert second_review.json()["clinical_verification"] == "not_independently_verified"
        db = TestingSessionLocal()
        try:
            assert db.query(OpenQuestion).filter_by(id=sibling_id).one().status == "answered"
            assert db.query(OpenQuestion).filter_by(id=first_question_id).one().status == "answered"
        finally:
            db.close()
    finally:
        teardown_db()


def test_unmatched_medication_report_cannot_link_to_a_record_with_conflicting_name_assertions():
    setup_db()
    try:
        seed_person_and_caregiver()
        client = TestClient(app)
        headers = session_headers("person-daily-test", "caregiver-daily-test")
        saved = client.post(
            "/api/v1/daily/log",
            headers=headers,
            json={
                "person_id": "person-daily-test",
                "caregiver_id": "caregiver-daily-test",
                "capture_kind": "medicine",
                "capture_idempotency_key": "unmatched-medication-report-conflicting-name-001",
                "medications": [{
                    "medication_name": "Example medicine",
                    "status": "discontinued",
                    "note": "The hospital paperwork reportedly says this medicine was discontinued.",
                }],
                "vitals": [],
                "scales": [],
                "notes": "",
            },
        )
        assert saved.status_code == 200, saved.text
        db = TestingSessionLocal()
        try:
            question = db.query(OpenQuestion).filter_by(
                person_id="person-daily-test",
                subject_type="medication_report",
                status="open",
            ).one()
            question_id = str(question.id)
        finally:
            db.close()
        created = client.post(
            "/api/v1/care-continuity/medications",
            headers=headers,
            json={"name": "Example medicine"},
        )
        assert created.status_code == 201, created.text
        medication_id = created.json()["medication_id"]
        db = TestingSessionLocal()
        try:
            db.add(CareAssertion(
                person_id="person-daily-test",
                subject_type="medication",
                subject_id=medication_id,
                field="medication_name",
                assertion_kind="current_state",
                asserted_value="Another medicine",
                source_label="Conflicting caregiver report",
                source_text="A different medicine name was reported.",
                evidence_ids=[],
                assertion_status="reported",
                epistemic_state="reported",
                created_by_caregiver_id="caregiver-daily-test",
            ))
            db.commit()
        finally:
            db.close()
        linked = client.post(
            f"/api/v1/care-continuity/medication-reports/{question_id}/link",
            headers=headers,
            json={"medication_id": medication_id},
        )
        assert linked.status_code == 422, linked.text
        db = TestingSessionLocal()
        try:
            question = db.query(OpenQuestion).filter_by(id=question_id).one()
            assert question.subject_type == "medication_report"
            assert question.status == "open"
        finally:
            db.close()
    finally:
        teardown_db()
