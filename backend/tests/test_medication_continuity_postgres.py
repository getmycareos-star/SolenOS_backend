"""PostgreSQL integration coverage for the existing medication continuity endpoint.

Only synthetic records are created in the disposable CI database.
"""
import hashlib
import json
import os
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.core.database import get_db
from app.main import app
import app.main as main_module
from app.models.anonymous_session import AnonymousSession
from app.models.care import CareEvent
from app.models.care_continuity import CareAssertion
from app.models.appointment_workspace import AppointmentWorkspaceRecord, AppointmentWorkspaceRevision
from app.models.time_location import Appointment

DATABASE_URL = os.environ.get("TEST_POSTGRES_URL") or os.environ.get("DATABASE_URL", "")
def _is_local_disposable_postgres(url: str) -> bool:
    try:
        return make_url(url).host in {"localhost", "127.0.0.1", "::1"}
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not DATABASE_URL.startswith(("postgresql://", "postgresql+psycopg2://", "postgresql+psycopg://"))
    or not _is_local_disposable_postgres(DATABASE_URL),
    reason="requires the disposable PostgreSQL integration database",
)


def test_postgres_medication_continuity_endpoint_reads_and_isolates_person_data(monkeypatch, create_cuaf_authorized_assertion):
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
    suffix = uuid.uuid4().hex

    try:
        with TestClient(app) as client:
            owner = client.post(
                "/api/v1/sessions/anonymous",
                json={"caregiver_name": "Synthetic medication continuity owner"},
            )
            other = client.post(
                "/api/v1/sessions/anonymous",
                json={"caregiver_name": "Synthetic medication continuity other"},
            )
            assert owner.status_code == 201, owner.text
            assert other.status_code == 201, other.text
            owner_token = owner.json()["access_token"]
            other_token = other.json()["access_token"]
            owner_person_id = owner.json()["person"]["id"]
            other_person_id = other.json()["person"]["id"]
            owner_headers = {"Authorization": "Bearer " + owner_token}
            other_headers = {"Authorization": "Bearer " + other_token}

            write_db = test_session_local()
            try:
                owner_session = write_db.query(AnonymousSession).filter_by(
                    token_hash=hashlib.sha256(owner_token.encode("utf-8")).hexdigest()
                ).one()
                other_session = write_db.query(AnonymousSession).filter_by(
                    token_hash=hashlib.sha256(other_token.encode("utf-8")).hexdigest()
                ).one()
                now = datetime.now(timezone.utc)
                medication_name = "Synthetic medicine " + suffix[:8]
                medication_id = str(uuid.uuid4())
                appointment_id = str(uuid.uuid4())
                workspace_id = str(uuid.uuid4())
                discharge_evidence_id = str(uuid.uuid4())
                workspace_payload = {
                    "medicationReconciliation": "Caregiver reports discharge paperwork lists a changed medicine dose.",
                    "medicationQuestions": "Confirm whether the previous dose was discontinued.",
                    "attachedEvidenceIds": [discharge_evidence_id],
                }
                create_cuaf_authorized_assertion(
                    write_db,
                    person_id=owner_person_id,
                    caregiver_id=owner_session.caregiver_id,
                    subject_type="medication",
                    subject_id=medication_id,
                    field="medication_name",
                    assertion_kind="current_state",
                    asserted_value=medication_name,
                    source_label="caregiver_report",
                    source_text="Synthetic PostgreSQL integration fixture",
                    assertion_status="accepted",
                    epistemic_state="reported",
                    observed_at=now,
                    recorded_at=now,
                )
                create_cuaf_authorized_assertion(
                    write_db,
                    person_id=owner_person_id,
                    caregiver_id=owner_session.caregiver_id,
                    subject_type="medication",
                    subject_id=medication_id,
                    field="dose",
                    assertion_kind="current_state",
                    asserted_value="5 mg",
                    source_label="Caregiver-reviewed discharge document",
                    source_text="Synthetic discharge instruction source",
                    evidence_ids=[discharge_evidence_id],
                    assertion_status="reported",
                    epistemic_state="reported",
                    observed_at=now,
                    recorded_at=now,
                )
                create_cuaf_authorized_assertion(
                    write_db,
                    person_id=owner_person_id,
                    caregiver_id=owner_session.caregiver_id,
                    subject_type="medication",
                    subject_id=medication_id,
                    field="medication_status",
                    assertion_kind="current_state",
                    asserted_value="active",
                    source_label="caregiver_report",
                    source_text="Synthetic PostgreSQL integration fixture",
                    assertion_status="accepted",
                    epistemic_state="reported",
                    observed_at=now,
                    recorded_at=now,
                )
                write_db.add_all([
                    Appointment(
                        id=appointment_id,
                        person_id=owner_person_id,
                        title="Synthetic hospital follow-up",
                        status="completed",
                        created_by_caregiver_id=owner_session.caregiver_id,
                        evidence_ids=[discharge_evidence_id],
                        medication_questions=["Confirm whether the previous dose was discontinued."],
                    ),
                    AppointmentWorkspaceRecord(
                        id=workspace_id,
                        person_id=owner_person_id,
                        created_by_caregiver_id=owner_session.caregiver_id,
                        updated_by_caregiver_id=owner_session.caregiver_id,
                        appointment_id=appointment_id,
                        status="saved",
                        version_number=2,
                        payload=workspace_payload,
                        idempotency_key="medication-context-" + suffix,
                    ),
                    AppointmentWorkspaceRevision(
                        id=str(uuid.uuid4()),
                        record_id=workspace_id,
                        person_id=owner_person_id,
                        revision_number=1,
                        payload={"instructions": "Earlier note: medication dose needs confirmation."},
                        changed_by_caregiver_id=owner_session.caregiver_id,
                    ),
                    CareEvent(
                        person_id=owner_person_id,
                        event_type="daily_care_entry",
                        status="recorded",
                        occurred_at=now,
                        occurred_at_precision="exact",
                        title="Synthetic medication administration and supply report",
                        description=json.dumps({
                            "original_capture": {
                                "medications": [
                                    {
                                        "medication_id": medication_id,
                                        "medication_name": medication_name,
                                        "status": "given",
                                        "dose": "5 mg",
                                        "administered_at": now.isoformat(),
                                    },
                                    {
                                        "medication_id": medication_id,
                                        "medication_name": medication_name,
                                        "status": "out_of_stock",
                                        "note": "Synthetic pharmacy supply shortage",
                                    },
                                    {
                                        "medication_id": medication_id,
                                        "medication_name": medication_name,
                                        "status": "missed",
                                        "note": "Caregiver reports the scheduled dose was not taken.",
                                    },
                                    {
                                        "medication_id": medication_id,
                                        "medication_name": medication_name,
                                        "status": "withheld",
                                        "note": "Caregiver reports the dose was withheld pending professional advice.",
                                    },
                                    {
                                        "medication_id": medication_id,
                                        "medication_name": medication_name,
                                        "status": "refused",
                                        "note": "Person declined the dose.",
                                    },
                                    {
                                        "medication_id": medication_id,
                                        "medication_name": medication_name,
                                        "status": "uncertain",
                                        "note": "Caregiver is unsure whether the dose was taken.",
                                    },
                                    {
                                        "medication_id": medication_id,
                                        "medication_name": medication_name,
                                        "status": "scheduled",
                                        "scheduled_for": now.isoformat(),
                                    },
                                    {
                                        "medication_id": medication_id,
                                        "medication_name": medication_name,
                                        "status": "running_low",
                                        "note": "Only two doses remain in the supply.",
                                    },
                                    {
                                        "medication_id": medication_id,
                                        "medication_name": medication_name,
                                        "status": "refill_requested",
                                        "note": "Refill request submitted to pharmacy.",
                                    },
                                    {
                                        "medication_id": medication_id,
                                        "medication_name": medication_name,
                                        "status": "pharmacy_unavailable",
                                        "note": "Pharmacy reports the medicine is unavailable.",
                                    },
                                ]
                            }
                        }),
                        evidence_ids=[],
                        created_by_caregiver_id=owner_session.caregiver_id,
                    ),
                ])
                other_caregiver_id = other_session.caregiver_id
                write_db.commit()
            finally:
                write_db.close()

            with test_session_local() as other_write_db:
                create_cuaf_authorized_assertion(
                    other_write_db,
                    person_id=other_person_id,
                    caregiver_id=other_caregiver_id,
                    subject_type="medication",
                    subject_id=str(uuid.uuid4()),
                    field="medication_name",
                    assertion_kind="current_state",
                    asserted_value="PRIVATE OTHER PERSON MEDICINE " + suffix[:8],
                    source_label="caregiver_report",
                    source_text="Synthetic isolation fixture",
                    assertion_status="accepted",
                    epistemic_state="reported",
                    observed_at=now,
                    recorded_at=now,
                )
                other_write_db.commit()

            endpoint = "/api/v1/care-continuity/medications/intelligence"
            response = client.get(endpoint, headers=owner_headers)
            assert response.status_code == 200, response.text
            body = response.json()
            assert any(item["name"] == medication_name for item in body["medications"])
            medication = next(item for item in body["medications"] if item["name"] == medication_name)
            discharge_source = next(source for source in medication["assertion_sources"] if source["source_label"] == "Caregiver-reviewed discharge document")
            assert discharge_source["source_evidence_ids"] == [discharge_evidence_id]
            assert body["counts"]["reported_given_doses"] == 1
            assert body["counts"]["reported_missed_or_not_taken_doses"] == 1
            assert body["counts"]["reported_withheld_doses"] == 1
            assert body["counts"]["reported_refusals"] == 1
            assert body["counts"]["reported_uncertain_administration"] == 1
            assert body["counts"]["scheduled_doses_not_confirmed_as_given"] == 1
            assert body["counts"]["reported_availability_issues"] == 4
            assert body["counts"]["reported_administration_events"] == 5
            assert body["reported_given_doses"][0]["reported_dose"] == "5 mg"
            assert body["reported_missed_or_not_taken_doses"][0]["reported_status"] == "missed"
            assert body["reported_withheld_doses"][0]["reported_status"] == "withheld"
            assert body["reported_refusals"][0]["reported_status"] == "refused"
            assert body["reported_uncertain_administration"][0]["reported_status"] == "uncertain"
            assert body["scheduled_doses_not_confirmed_as_given"][0]["reported_status"] == "scheduled"
            assert all(item["reported_status"] != "scheduled" for item in body["reported_given_doses"])
            assert {item["reported_status"] for item in body["reported_availability_issues"]} == {
                "out_of_stock", "running_low", "refill_requested", "pharmacy_unavailable"
            }
            assert body["reported_given_doses"][0]["entered_by"] != "a caregiver"
            assert body["source_coverage"]["scope"] == "authenticated_person_only"
            assert body["safety_boundaries"]["prescription_changes_made"] is False
            appointment_context = body["appointment_medication_context"]["records"]
            workspace_context = next(item for item in appointment_context if item["source_type"] == "caregiver_authored_appointment_workspace")
            appointment_context_record = next(item for item in appointment_context if item["source_type"] == "appointment_record")
            historical_context = next(item for item in appointment_context if item["source_type"] == "historical_appointment_workspace_revision")
            assert workspace_context["current_instruction_authority"] is False
            assert workspace_context["entered_by"] != owner_session.caregiver_id
            assert workspace_context["entered_by"]
            assert "discharge paperwork" in workspace_context["fields"][0]["reported_text"]
            assert workspace_context["linked_medication_assertions"][0]["assertion_id"] == discharge_source["assertion_id"]
            assert appointment_context_record["linked_medication_assertions"][0]["medication_id"] == medication_id
            assert historical_context["epistemic_status"] == "historical_caregiver_report"

            isolated = client.get(endpoint, headers=other_headers)
            assert isolated.status_code == 200, isolated.text
            isolated_body = isolated.json()
            assert "PRIVATE OTHER PERSON MEDICINE " + suffix[:8] in str(isolated_body)
            assert medication_name not in str(isolated_body)
            assert isolated_body["counts"]["reported_given_doses"] == 0

            assert client.get(endpoint).status_code == 401
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()
