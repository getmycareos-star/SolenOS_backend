"""PostgreSQL integration coverage for appointment-to-medication reconciliation.

The appointment report may raise a professional question, but must not alter the
current medication assertion. Only synthetic records are created.
"""
import os
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import get_db
from app.main import app
from app.models.care_continuity import CareAssertion
import app.main as main_module

DATABASE_URL = os.environ.get("DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL.startswith(("postgresql://", "postgresql+psycopg2://", "postgresql+psycopg://")),
    reason="requires the disposable PostgreSQL integration database",
)


def test_postgres_appointment_medication_change_opens_professional_question_without_changing_medication(monkeypatch):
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
            session = client.post(
                "/api/v1/sessions/anonymous",
                json={"caregiver_name": "Synthetic appointment medication reconciliation"},
            )
            assert session.status_code == 201, session.text
            headers = {"Authorization": "Bearer " + session.json()["access_token"]}
            medication_name = "Synthetic appointment medicine " + suffix

            medication = client.post(
                "/api/v1/care-continuity/medications",
                headers=headers,
                json={
                    "name": medication_name,
                    "dose": "5 mg once daily",
                    "attributes": {"strength": "5 mg", "route": "by mouth", "frequency": "once daily"},
                    "review_after_days": 30,
                },
            )
            assert medication.status_code == 201, medication.text
            medication_id = medication.json()["medication_id"]
            reviewed = client.post(
                f"/api/v1/care-continuity/medications/{medication_id}/review",
                headers=headers,
                json={},
            )
            assert reviewed.status_code == 200, reviewed.text

            workspace = client.post(
                "/api/v1/appointment-workspaces",
                headers=headers,
                json={
                    "status": "outcome_pending",
                    "payload": {
                        "visitPurpose": "Synthetic medication follow-up",
                        "medicationReconciliation": (
                            f"The prescriber discontinued {medication_name}. "
                            "The current instructions need to be confirmed."
                        ),
                    },
                    "change_reason": "Synthetic appointment medication reconciliation fixture",
                    "idempotency_key": "appt-medication-" + suffix,
                },
            )
            assert workspace.status_code == 201, workspace.text
            record_id = workspace.json()["id"]

            proposals = client.post(
                f"/api/v1/appointment-workspaces/{record_id}/outcome-proposals",
                headers=headers,
            )
            assert proposals.status_code == 200, proposals.text
            items = proposals.json()["items"]
            medication_proposal = next(
                item for item in items
                if item["proposed_change"].get("field") == "medication_information"
            )
            assert medication_proposal["proposed_change"]["medication_match_status"] == "unique_current_medication_match"
            assert medication_proposal["proposed_change"]["matched_lcr_medication_id"] == medication_id

            accepted = client.post(
                f"/api/v1/appointment-workspaces/{record_id}/outcome-proposals/{medication_proposal['id']}/review",
                headers=headers,
                json={"decision": "accept"},
            )
            assert accepted.status_code == 200, accepted.text
            assert accepted.json()["written_to_lcr"] is True

            current = client.get("/api/v1/care-continuity/medications", headers=headers)
            assert current.status_code == 200, current.text
            current_medication = next(item for item in current.json()["medications"] if item["medication_id"] == medication_id)
            assert current_medication["status"] == "active", (
                "appointment narrative must never automatically discontinue a medication"
            )

            intelligence = client.get(
                "/api/v1/care-continuity/medications/intelligence",
                headers=headers,
            )
            assert intelligence.status_code == 200, intelligence.text
            question = next(
                item for item in intelligence.json()["unresolved_treatment_questions"]
                if medication_id == item.get("subject_id") or "Synthetic appointment medicine" in item["question"]
            )
            assert "confirm the current instructions" in question["question"].lower()

            reviewed_change = client.post(
                f"/api/v1/care-continuity/medications/{medication_id}/change-questions/{question['question_id']}/review",
                headers=headers,
                json={
                    "confirmed_status": "discontinued",
                    "confirmation_source": "prescriber",
                    "confirmation_details": "The prescriber confirmed this medicine was discontinued.",
                    "review_after_days": 30,
                },
            )
            assert reviewed_change.status_code == 200, reviewed_change.text
            assert reviewed_change.json()["clinical_verification"] == "not_independently_verified"

            after_review = client.get(
                "/api/v1/care-continuity/medications/intelligence",
                headers=headers,
            )
            assert after_review.status_code == 200, after_review.text
            updated_medication = next(
                item for item in after_review.json()["medications"]
                if item["medication_id"] == medication_id
            )
            assert updated_medication["reported_status"] == "discontinued"
            assert updated_medication["conflict_count"] == 0
            assert after_review.json()["counts"]["unresolved_treatment_questions"] == 0

            # A later appointment must still match a reviewed discontinued
            # medication record when the report says it was restarted.
            restart_workspace = client.post(
                "/api/v1/appointment-workspaces",
                headers=headers,
                json={
                    "status": "outcome_pending",
                    "payload": {
                        "visitPurpose": "Synthetic restart follow-up",
                        "medicationReconciliation": (
                            f"The prescriber restarted {medication_name}. Please confirm the new instructions."
                        ),
                    },
                    "change_reason": "Synthetic appointment restart fixture",
                    "idempotency_key": "appt-restart-" + suffix,
                },
            )
            assert restart_workspace.status_code == 201, restart_workspace.text
            restart_record_id = restart_workspace.json()["id"]
            restart_proposals = client.post(
                f"/api/v1/appointment-workspaces/{restart_record_id}/outcome-proposals",
                headers=headers,
            )
            assert restart_proposals.status_code == 200, restart_proposals.text
            restart_proposal = next(
                item for item in restart_proposals.json()["items"]
                if item["proposed_change"].get("field") == "medication_information"
            )
            assert restart_proposal["proposed_change"]["medication_match_status"] == "unique_existing_medication_record_match"
            assert restart_proposal["proposed_change"]["matched_lcr_medication_status"] == "discontinued"
            restart_accepted = client.post(
                f"/api/v1/appointment-workspaces/{restart_record_id}/outcome-proposals/{restart_proposal['id']}/review",
                headers=headers,
                json={"decision": "accept"},
            )
            assert restart_accepted.status_code == 200, restart_accepted.text
            restart_intelligence = client.get(
                "/api/v1/care-continuity/medications/intelligence",
                headers=headers,
            )
            restart_question = next(
                item for item in restart_intelligence.json()["unresolved_treatment_questions"]
                if item["subject_id"] == medication_id
            )
            restart_review = client.post(
                f"/api/v1/care-continuity/medications/{medication_id}/change-questions/{restart_question['question_id']}/review",
                headers=headers,
                json={
                    "confirmed_status": "active",
                    "confirmation_source": "prescriber",
                    "confirmation_details": "The prescriber confirmed this medicine was restarted.",
                },
            )
            assert restart_review.status_code == 200, restart_review.text
            assert restart_review.json()["confirmed_status"] == "active"

            dose_medication_name = "Synthetic dose-change medicine " + suffix
            dose_medication = client.post(
                "/api/v1/care-continuity/medications",
                headers=headers,
                json={
                    "name": dose_medication_name,
                    "dose": "5 mg once daily",
                    "attributes": {"strength": "5 mg", "route": "by mouth", "frequency": "once daily"},
                    "review_after_days": 30,
                },
            )
            assert dose_medication.status_code == 201, dose_medication.text
            dose_medication_id = dose_medication.json()["medication_id"]
            dose_reviewed = client.post(
                f"/api/v1/care-continuity/medications/{dose_medication_id}/review",
                headers=headers,
                json={},
            )
            assert dose_reviewed.status_code == 200, dose_reviewed.text
            person_id = session.json()["person"]["id"]
            db = test_session_local()
            try:
                original_dose_claim = db.query(CareAssertion).filter(
                    CareAssertion.person_id == person_id,
                    CareAssertion.subject_id == dose_medication_id,
                    CareAssertion.field == "dose",
                    CareAssertion.asserted_value == "5 mg once daily",
                    CareAssertion.assertion_status == "accepted",
                ).one()
                original_dose_claim_id = original_dose_claim.id
            finally:
                db.close()

            dose_workspace = client.post(
                "/api/v1/appointment-workspaces",
                headers=headers,
                json={
                    "status": "outcome_pending",
                    "payload": {
                        "visitPurpose": "Synthetic dose-change follow-up",
                        "medicationReconciliation": (
                            f"Dose changed to 10 mg once daily for {dose_medication_name}."
                        ),
                    },
                    "change_reason": "Synthetic appointment dose-change fixture",
                    "idempotency_key": "appt-dose-" + suffix,
                },
            )
            assert dose_workspace.status_code == 201, dose_workspace.text
            dose_record_id = dose_workspace.json()["id"]
            dose_proposals = client.post(
                f"/api/v1/appointment-workspaces/{dose_record_id}/outcome-proposals",
                headers=headers,
            )
            assert dose_proposals.status_code == 200, dose_proposals.text
            dose_proposal = next(
                item for item in dose_proposals.json()["items"]
                if item["proposed_change"].get("field") == "medication_information"
            )
            assert dose_proposal["proposed_change"]["reported_change_fields"] == ["dose"]
            dose_accepted = client.post(
                f"/api/v1/appointment-workspaces/{dose_record_id}/outcome-proposals/{dose_proposal['id']}/review",
                headers=headers,
                json={"decision": "accept"},
            )
            assert dose_accepted.status_code == 200, dose_accepted.text
            dose_intelligence = client.get(
                "/api/v1/care-continuity/medications/intelligence",
                headers=headers,
            )
            dose_question = next(
                item for item in dose_intelligence.json()["unresolved_treatment_questions"]
                if item["subject_id"] == dose_medication_id
            )
            assert dose_question["required_fields"] == ["dose"]

            missing_dose = client.post(
                f"/api/v1/care-continuity/medications/{dose_medication_id}/change-questions/{dose_question['question_id']}/review",
                headers=headers,
                json={
                    "confirmed_status": "active",
                    "confirmation_source": "prescriber",
                    "confirmation_details": "The prescriber confirmed the medicine is still active.",
                },
            )
            assert missing_dose.status_code == 422, missing_dose.text

            confirmed_dose = client.post(
                f"/api/v1/care-continuity/medications/{dose_medication_id}/change-questions/{dose_question['question_id']}/review",
                headers=headers,
                json={
                    "confirmed_status": "active",
                    "confirmation_source": "prescriber",
                    "confirmation_details": "The prescriber confirmed the new daily dose.",
                    "confirmed_instructions": {"dose": "10 mg once daily"},
                },
            )
            assert confirmed_dose.status_code == 200, confirmed_dose.text
            assert confirmed_dose.json()["confirmed_instructions"] == {"dose": "10 mg once daily"}
            assert original_dose_claim_id in confirmed_dose.json()["superseded_assertion_ids"]
            db = test_session_local()
            try:
                previous_dose = db.query(CareAssertion).filter_by(
                    id=original_dose_claim_id,
                    person_id=person_id,
                ).one()
                replacement_dose = db.query(CareAssertion).filter(
                    CareAssertion.person_id == person_id,
                    CareAssertion.subject_id == dose_medication_id,
                    CareAssertion.field == "dose",
                    CareAssertion.asserted_value == "10 mg once daily",
                    CareAssertion.assertion_status == "accepted",
                ).one()
                assert previous_dose.assertion_status == "superseded"
                assert replacement_dose.epistemic_state == "reported"
                assert replacement_dose.source_event_id is not None
            finally:
                db.close()
            current_after_dose = client.get("/api/v1/care-continuity/medications", headers=headers)
            assert current_after_dose.status_code == 200, current_after_dose.text
            updated_dose_medication = next(
                item for item in current_after_dose.json()["medications"]
                if item["medication_id"] == dose_medication_id
            )
            assert updated_dose_medication["dose"] == "10 mg once daily"
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()
