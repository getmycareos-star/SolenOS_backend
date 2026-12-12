"""PostgreSQL integration coverage for explicit medication change/discontinuation review."""
import hashlib
import os
import uuid
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import get_db
from app.main import app
import app.main as main_module
import app.api.care_continuity as care_continuity_module
from app.models.anonymous_session import AnonymousSession
from app.models.care import Evidence, CareEvent
from app.models.care_continuity import CareAssertion
from app.models.uncertainty import OpenQuestion, OpenQuestionAnswerEvent, OpenQuestionReviewEvent
from app.core.uncertainty_enums import Priority

DATABASE_URL = os.environ.get("DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL.startswith(("postgresql://", "postgresql+psycopg2://", "postgresql+psycopg://")),
    reason="requires the disposable PostgreSQL integration database",
)


def test_postgres_professional_confirmation_supersedes_old_medication_status_with_audit(monkeypatch):
    database_url = DATABASE_URL.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    engine = create_engine(database_url, pool_pre_ping=True)
    test_session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_db():
        db = test_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(main_module, "SessionLocal", test_session_local)
    suffix = uuid.uuid4().hex[:8]

    try:
        with TestClient(app) as client:
            created = client.post(
                "/api/v1/sessions/anonymous",
                json={"caregiver_name": "Synthetic medication change reviewer"},
            )
            assert created.status_code == 201, created.text
            token = created.json()["access_token"]
            person_id = created.json()["person"]["id"]
            caregiver_id = created.json()["caregiver"]["id"]
            headers = {"Authorization": "Bearer " + token}
            medication_id = "medication-" + suffix
            now = datetime.now(timezone.utc)

            db = test_session_local()
            try:
                evidence = Evidence(
                    person_id=person_id,
                    type="note",
                    evidence_kind="caregiver_report",
                    epistemic_status="caregiver_reported",
                    source_text="Synthetic source evidence for medication change review.",
                    uploaded_by_caregiver_id=caregiver_id,
                    reported_by_caregiver_id=caregiver_id,
                    collected_by_caregiver_id=caregiver_id,
                    reported_by_label="Caregiver",
                    source_type="medication_change_review_test",
                    origin_channel="integration_test",
                    collection_method="synthetic_fixture",
                    ingestion_key="medication-change-review-evidence-" + suffix,
                    ingestion_request_sha256=hashlib.sha256(suffix.encode()).hexdigest(),
                )
                db.add(evidence)
                db.flush()
                name_claim = CareAssertion(
                    person_id=person_id,
                    subject_type="medication",
                    subject_id=medication_id,
                    field="medication_name",
                    assertion_kind="current_state",
                    asserted_value="Synthetic medicine " + suffix,
                    source_label="Synthetic caregiver report",
                    source_text="Synthetic medicine name fixture",
                    evidence_ids=[evidence.id],
                    review_after_days=30,
                    epistemic_state="reported",
                    assertion_status="accepted",
                    recorded_at=now,
                    created_by_caregiver_id=caregiver_id,
                    updated_by_caregiver_id=caregiver_id,
                )
                dose_claim = CareAssertion(
                    person_id=person_id,
                    subject_type="medication",
                    subject_id=medication_id,
                    field="dose",
                    asserted_value="5 mg once daily",
                    source_label="Synthetic caregiver report",
                    source_text="Synthetic existing dose fixture",
                    evidence_ids=[evidence.id],
                    review_after_days=30,
                    epistemic_state="reported",
                    assertion_status="accepted",
                    recorded_at=now,
                    created_by_caregiver_id=caregiver_id,
                    updated_by_caregiver_id=caregiver_id,
                )
                status_claim = CareAssertion(
                    person_id=person_id,
                    subject_type="medication",
                    subject_id=medication_id,
                    field="medication_status",
                    assertion_kind="current_state",
                    asserted_value="active",
                    source_label="Synthetic caregiver report",
                    source_text="Synthetic active medication status fixture",
                    evidence_ids=[evidence.id],
                    review_after_days=30,
                    epistemic_state="reported",
                    assertion_status="accepted",
                    recorded_at=now,
                    created_by_caregiver_id=caregiver_id,
                    updated_by_caregiver_id=caregiver_id,
                )
                db.add_all([name_claim, status_claim, dose_claim])
                db.flush()
                question = OpenQuestion(
                    person_id=person_id,
                    question="Confirm the current instructions for this medicine with the prescriber or pharmacist.",
                    subject_type="medication",
                    subject_id=medication_id,
                    claim_id=status_claim.id,
                    intended_answerer_role="professional",
                    intended_answerer_label="Prescribing professional or pharmacist",
                    necessity="necessary",
                    necessity_rationale="Synthetic integration fixture",
                    status="open",
                    priority=Priority.HIGH,
                    evidence_ids=[evidence.id],
                    context=[{"source_kind": "synthetic_integration_fixture"}],
                    created_by_caregiver_id=caregiver_id,
                )
                db.add(question)
                db.commit()
                question_id = question.id
                old_status_assertion_id = status_claim.id
                name_assertion_id = name_claim.id
                dose_assertion_id = dose_claim.id
                evidence_id = evidence.id
            finally:
                db.close()

            status_without_value = client.post(
                f"/api/v1/care-continuity/medications/{medication_id}/status-questions/{question_id}/review",
                headers=headers,
                json={
                    "confirmation_source": "prescriber",
                    "confirmation_details": "The prescriber discussed the medicine.",
                },
            )
            assert status_without_value.status_code == 422, status_without_value.text
            status_with_instruction = client.post(
                f"/api/v1/care-continuity/medications/{medication_id}/status-questions/{question_id}/review",
                headers=headers,
                json={
                    "confirmed_status": "discontinued",
                    "confirmation_source": "prescriber",
                    "confirmation_details": "The prescriber confirmed this medicine was discontinued.",
                    "confirmed_instructions": {"dose": "10 mg"},
                },
            )
            assert status_with_instruction.status_code == 422, status_with_instruction.text

            original_reconcile = care_continuity_module.execute_care_continuity_reconciliation
            def fail_reconciliation(*args, **kwargs):
                raise RuntimeError("synthetic reconciliation failure after review writes")
            monkeypatch.setattr(care_continuity_module, "execute_care_continuity_reconciliation", fail_reconciliation)
            failed_review = client.post(
                f"/api/v1/care-continuity/medications/{medication_id}/status-questions/{question_id}/review",
                headers=headers,
                json={
                    "confirmed_status": "discontinued",
                    "confirmation_source": "prescriber",
                    "confirmation_details": "The prescriber confirmed this medicine was discontinued.",
                    "review_after_days": 30,
                },
            )
            assert failed_review.status_code == 503, failed_review.text
            rollback_db = test_session_local()
            try:
                unchanged_claim = rollback_db.query(CareAssertion).filter_by(id=old_status_assertion_id, person_id=person_id).one()
                unchanged_question = rollback_db.query(OpenQuestion).filter_by(id=question_id, person_id=person_id).one()
                assert unchanged_claim.assertion_status == "accepted"
                assert unchanged_question.status == "open"
                assert rollback_db.query(OpenQuestionAnswerEvent).filter_by(question_id=question_id, person_id=person_id).count() == 0
                assert rollback_db.query(OpenQuestionReviewEvent).filter_by(question_id=question_id, person_id=person_id).count() == 0
                assert rollback_db.query(CareEvent).filter(CareEvent.person_id == person_id, CareEvent.event_type == "medication_status_review").count() == 0
            finally:
                rollback_db.close()
            monkeypatch.setattr(care_continuity_module, "execute_care_continuity_reconciliation", original_reconcile)

            response = client.post(
                f"/api/v1/care-continuity/medications/{medication_id}/status-questions/{question_id}/review",
                headers=headers,
                json={
                    "confirmed_status": "discontinued",
                    "confirmation_source": "prescriber",
                    "confirmation_details": "The prescriber confirmed this medicine was discontinued.",
                    "review_after_days": 30,
                },
            )
            assert response.status_code == 200, response.text
            result = response.json()
            assert result["confirmed_status"] == "discontinued"
            assert result["review_workflow"] == "medication_status_review"
            assert result["clinical_verification"] == "not_independently_verified"
            assert old_status_assertion_id in result["superseded_assertion_ids"]

            verify_db = test_session_local()
            try:
                old_claim = verify_db.query(CareAssertion).filter_by(id=old_status_assertion_id, person_id=person_id).one()
                new_claim = verify_db.query(CareAssertion).filter_by(id=result["assertion_id"], person_id=person_id).one()
                saved_question = verify_db.query(OpenQuestion).filter_by(id=question_id, person_id=person_id).one()
                answer_event = verify_db.query(OpenQuestionAnswerEvent).filter_by(id=result["answer_event_id"], person_id=person_id).one()
                review_event = verify_db.query(OpenQuestionReviewEvent).filter_by(id=result["review_event_id"], person_id=person_id).one()
                assert old_claim.assertion_status == "superseded"
                assert new_claim.assertion_status == "accepted"
                assert new_claim.asserted_value == "discontinued"
                assert new_claim.epistemic_state == "reported"
                assert new_claim.source_event_id is not None
                assert saved_question.status == "answered"
                assert answer_event.answer == "Medication status: discontinued."
                assert review_event.decision == "accepted"
                assert review_event.resulting_claim_id == new_claim.id
                assert verify_db.query(CareEvent).filter(
                    CareEvent.person_id == person_id,
                    CareEvent.event_type == "medication_status_review",
                ).count() == 1
            finally:
                verify_db.close()

            intelligence = client.get(
                "/api/v1/care-continuity/medications/intelligence",
                headers=headers,
            )
            assert intelligence.status_code == 200, intelligence.text
            body = intelligence.json()
            medication = next(item for item in body["medications"] if item["medication_id"] == medication_id)
            assert medication["reported_status"] == "discontinued"
            assert medication["conflict_count"] == 0
            assert body["counts"]["unresolved_treatment_questions"] == 0

            exact_retry = client.post(
                f"/api/v1/care-continuity/medications/{medication_id}/status-questions/{question_id}/review",
                headers=headers,
                json={
                    "confirmed_status": "discontinued",
                    "confirmation_source": "prescriber",
                    "confirmation_details": "The prescriber confirmed this medicine was discontinued.",
                    "review_after_days": 30,
                },
            )
            assert exact_retry.status_code == 200, exact_retry.text
            assert exact_retry.json()["idempotent_replay"] is True
            assert exact_retry.json()["assertion_id"] == result["assertion_id"]

            # A second open question is anchored to the old dose assertion.
            # Reviewing one dose question must rebase, not strand, the sibling.
            sibling_question_db = test_session_local()
            try:
                sibling_question = OpenQuestion(
                    person_id=person_id,
                    question="Confirm the current dose with the prescriber or pharmacist.",
                    subject_type="medication",
                    subject_id=medication_id,
                    claim_id=dose_assertion_id,
                    intended_answerer_role="professional",
                    intended_answerer_label="Prescribing professional or pharmacist",
                    necessity="necessary",
                    necessity_rationale="Synthetic sibling instruction question fixture",
                    status="open",
                    priority=Priority.HIGH,
                    evidence_ids=[evidence_id],
                    context=[{"reported_change_fields": ["dose"]}],
                    created_by_caregiver_id=caregiver_id,
                )
                sibling_question_db.add(sibling_question)
                sibling_question_db.commit()
                sibling_question_id = sibling_question.id
            finally:
                sibling_question_db.close()

            # Instruction-only confirmation is a separate review lifecycle:
            # it must not require or change medication status.
            instruction_question_db = test_session_local()
            try:
                instruction_question = OpenQuestion(
                    person_id=person_id,
                    question="Confirm the exact dose with the prescriber or pharmacist.",
                    subject_type="medication",
                    subject_id=medication_id,
                    # The instruction question is linked to the medicine identity,
                    # not a status assertion. This proves its review is independent.
                    claim_id=name_assertion_id,
                    intended_answerer_role="professional",
                    intended_answerer_label="Prescribing professional or pharmacist",
                    necessity="necessary",
                    necessity_rationale="Synthetic instruction-only integration fixture",
                    status="open",
                    priority=Priority.HIGH,
                    evidence_ids=[evidence_id],
                    context=[{"reported_change_fields": ["dose"]}],
                    created_by_caregiver_id=caregiver_id,
                )
                instruction_question_db.add(instruction_question)
                instruction_question_db.commit()
                instruction_question_id = instruction_question.id
            finally:
                instruction_question_db.close()

            empty_instruction_review = client.post(
                f"/api/v1/care-continuity/medications/{medication_id}/instruction-questions/{instruction_question_id}/review",
                headers=headers,
                json={
                    "confirmation_source": "prescriber",
                    "confirmation_details": "The prescriber was contacted about the medicine.",
                },
            )
            assert empty_instruction_review.status_code == 422, empty_instruction_review.text
            still_open_db = test_session_local()
            try:
                still_open = still_open_db.query(OpenQuestion).filter_by(
                    id=instruction_question_id, person_id=person_id
                ).one()
                assert still_open.status == "open"
            finally:
                still_open_db.close()

            instruction_only = client.post(
                f"/api/v1/care-continuity/medications/{medication_id}/instruction-questions/{instruction_question_id}/review",
                headers=headers,
                json={
                    "confirmation_source": "prescriber",
                    "confirmation_details": "The prescriber confirmed the updated daily dose.",
                    "confirmed_instructions": {"dose": "10 mg"},
                },
            )
            assert instruction_only.status_code == 200, instruction_only.text
            instruction_result = instruction_only.json()
            assert instruction_result["confirmed_status"] is None
            assert instruction_result["review_workflow"] == "medication_instruction_review"
            forbidden_status_change = client.post(
                f"/api/v1/care-continuity/medications/{medication_id}/instruction-questions/{instruction_question_id}/review",
                headers=headers,
                json={
                    "confirmed_status": "active",
                    "confirmation_source": "prescriber",
                    "confirmation_details": "The prescriber confirmed the updated daily dose.",
                    "confirmed_instructions": {"dose": "10 mg"},
                },
            )
            assert forbidden_status_change.status_code == 422, forbidden_status_change.text
            assert instruction_result["confirmed_instructions"] == {"dose": "10 mg"}
            assert instruction_result["clinical_verification"] == "not_independently_verified"
            instruction_verify_db = test_session_local()
            try:
                unchanged_status = instruction_verify_db.query(CareAssertion).filter_by(
                    id=result["assertion_id"], person_id=person_id
                ).one()
                saved_dose = instruction_verify_db.query(CareAssertion).filter_by(
                    id=instruction_result["assertion_id"], person_id=person_id
                ).one()
                saved_instruction_question = instruction_verify_db.query(OpenQuestion).filter_by(
                    id=instruction_question_id, person_id=person_id
                ).one()
                assert unchanged_status.field == "medication_status"
                assert unchanged_status.asserted_value == "discontinued"
                assert unchanged_status.assertion_status == "accepted"
                assert saved_dose.field == "dose"
                assert saved_dose.asserted_value == "10 mg"
                assert saved_dose.assertion_status == "accepted"
                assert saved_instruction_question.status == "answered"
                old_dose_claim = instruction_verify_db.query(CareAssertion).filter_by(
                    id=dose_assertion_id, person_id=person_id
                ).one()
                saved_sibling_question = instruction_verify_db.query(OpenQuestion).filter_by(
                    id=sibling_question_id, person_id=person_id
                ).one()
                assert old_dose_claim.assertion_status == "superseded"
                assert saved_sibling_question.status == "open"
                assert saved_sibling_question.claim_id == instruction_result["assertion_id"]
                assert instruction_verify_db.query(CareEvent).filter(
                    CareEvent.person_id == person_id,
                    CareEvent.event_type == "medication_instruction_review",
                ).count() == 1
            finally:
                instruction_verify_db.close()

            instruction_retry = client.post(
                f"/api/v1/care-continuity/medications/{medication_id}/instruction-questions/{instruction_question_id}/review",
                headers=headers,
                json={
                    "confirmation_source": "prescriber",
                    "confirmation_details": "The prescriber confirmed the updated daily dose.",
                    "confirmed_instructions": {"dose": "10 mg"},
                },
            )
            assert instruction_retry.status_code == 200, instruction_retry.text
            assert instruction_retry.json()["idempotent_replay"] is True
            assert instruction_retry.json()["assertion_id"] == instruction_result["assertion_id"]
            concurrent_question_db = test_session_local()
            try:
                concurrent_question = OpenQuestion(
                    person_id=person_id,
                    question="Confirm the exact dose with the prescriber or pharmacist.",
                    subject_type="medication",
                    subject_id=medication_id,
                    claim_id=name_assertion_id,
                    intended_answerer_role="professional",
                    intended_answerer_label="Prescribing professional or pharmacist",
                    necessity="necessary",
                    necessity_rationale="Synthetic concurrent review fixture",
                    status="open",
                    priority=Priority.HIGH,
                    evidence_ids=[evidence_id],
                    context=[{"reported_change_fields": ["dose"]}],
                    created_by_caregiver_id=caregiver_id,
                )
                concurrent_question_db.add(concurrent_question)
                concurrent_question_db.commit()
                concurrent_question_id = concurrent_question.id
            finally:
                concurrent_question_db.close()

            concurrent_barrier = Barrier(2)
            concurrent_payload = {
                "confirmation_source": "prescriber",
                "confirmation_details": "The prescriber confirmed the updated daily dose.",
                "confirmed_instructions": {"dose": "20 mg"},
            }
            def submit_concurrent_instruction_review(_):
                concurrent_barrier.wait(timeout=15)
                with TestClient(app) as concurrent_client:
                    concurrent_response = concurrent_client.post(
                        f"/api/v1/care-continuity/medications/{medication_id}/instruction-questions/{concurrent_question_id}/review",
                        headers=headers,
                        json=concurrent_payload,
                    )
                    return concurrent_response.status_code, concurrent_response.json()

            with ThreadPoolExecutor(max_workers=2) as pool:
                concurrent_results = list(pool.map(submit_concurrent_instruction_review, range(2)))
            assert [status for status, _ in concurrent_results] == [200, 200], concurrent_results
            concurrent_bodies = [body for _, body in concurrent_results]
            assert sorted(body["idempotent_replay"] for body in concurrent_bodies) == [False, True]
            assert len({body["assertion_id"] for body in concurrent_bodies}) == 1
            concurrent_verify_db = test_session_local()
            try:
                assert concurrent_verify_db.query(CareAssertion).filter_by(
                    person_id=person_id,
                    subject_id=medication_id,
                    field="dose",
                    asserted_value="20 mg",
                    assertion_status="accepted",
                ).count() == 1
                assert concurrent_verify_db.query(OpenQuestionAnswerEvent).filter_by(
                    question_id=concurrent_question_id, person_id=person_id
                ).count() == 1
                assert concurrent_verify_db.query(OpenQuestionReviewEvent).filter_by(
                    question_id=concurrent_question_id, person_id=person_id
                ).count() == 1
            finally:
                concurrent_verify_db.close()

            changed_instruction_retry = client.post(
                f"/api/v1/care-continuity/medications/{medication_id}/instruction-questions/{instruction_question_id}/review",
                headers=headers,
                json={
                    "confirmation_source": "prescriber",
                    "confirmation_details": "A different dose was reported after the first review.",
                    "confirmed_instructions": {"dose": "15 mg"},
                },
            )
            assert changed_instruction_retry.status_code == 409, changed_instruction_retry.text

            sibling_review = client.post(
                f"/api/v1/care-continuity/medications/{medication_id}/instruction-questions/{sibling_question_id}/review",
                headers=headers,
                json={
                    "confirmation_source": "pharmacist",
                    "confirmation_details": "The pharmacist confirmed a different current dose.",
                    "confirmed_instructions": {"dose": "12 mg"},
                },
            )
            assert sibling_review.status_code == 200, sibling_review.text
            assert sibling_review.json()["confirmed_instructions"] == {"dose": "12 mg"}

            changed_retry = client.post(
                f"/api/v1/care-continuity/medications/{medication_id}/status-questions/{question_id}/review",
                headers=headers,
                json={
                    "confirmed_status": "active",
                    "confirmation_source": "prescriber",
                    "confirmation_details": "A different status was reported after the first review.",
                },
            )
            assert changed_retry.status_code == 409, changed_retry.text
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()
