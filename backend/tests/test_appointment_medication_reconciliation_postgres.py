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
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()
