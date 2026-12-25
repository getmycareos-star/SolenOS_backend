from datetime import datetime, timezone
from types import SimpleNamespace

from app.services.medication_appointment_context import project_appointment_medication_context


def workspace(**overrides):
    values = {
        "id": "workspace-1", "appointment_id": "appointment-1", "status": "saved",
        "version_number": 3, "updated_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
        "created_by_caregiver_id": "caregiver-1", "updated_by_caregiver_id": "caregiver-2",
        "payload": {
            "medicationReconciliation": "Caregiver reports the discharge list includes a new medicine.",
            "medicationQuestions": "Was the previous dose stopped?",
            "visitPurpose": "Routine review",
            "attachedEvidenceIds": ["discharge-evidence-1"],
        },
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_projects_workspace_medication_notes_and_exact_evidence_link_without_promoting():
    assertion = SimpleNamespace(
        id="assertion-1", subject_id="med-1", field="dose", asserted_value="5 mg",
        assertion_status="reported", epistemic_state="reported",
        source_label="Discharge document extraction",
        evidence_ids=["discharge-evidence-1"],
    )
    result = project_appointment_medication_context([workspace()], medication_assertions=[assertion])
    item = result["records"][0]
    assert item["source_type"] == "caregiver_authored_appointment_workspace"
    assert item["epistemic_status"] == "caregiver_reported_context"
    assert item["current_instruction_authority"] is False
    assert item["recorded_by_caregiver_id"] == "caregiver-2"
    assert item["reported_by_caregiver_id"] is None
    assert {field["field"] for field in item["fields"]} == {"medicationReconciliation", "medicationQuestions"}
    assert item["linked_medication_assertions"][0]["assertion_id"] == "assertion-1"
    assert item["linked_medication_assertions"][0]["current_instruction_authority"] is False


def test_general_appointment_notes_are_not_misclassified_as_medication_context():
    row = workspace(payload={"changes": "Caregiver says sleep has improved.", "visitPurpose": "Sleep review"})
    assert project_appointment_medication_context([row])["records"] == []


def test_appointment_record_medication_questions_and_linked_document_assertions_are_projected():
    appointment = SimpleNamespace(
        id="appointment-1", status="completed", updated_at=datetime(2026, 12, 2, tzinfo=timezone.utc),
        created_by_caregiver_id="caregiver-1",
        preparation_notes="Ask whether the blood thinner dose was changed.",
        medication_questions=["Was the old prescription stopped?", "Should we bring the discharge list?"],
        evidence_ids=["visit-document-1"],
    )
    assertion = SimpleNamespace(
        id="assertion-2", subject_id="med-2", field="medication_status",
        asserted_value="active", assertion_status="accepted", epistemic_state="caregiver_reviewed",
        source_label="Visit summary", evidence_ids=["visit-document-1"],
    )
    result = project_appointment_medication_context([], appointment_rows=[appointment], medication_assertions=[assertion])
    record = result["records"][0]
    assert record["source_type"] == "appointment_record"
    assert record["recorded_by_caregiver_id"] == "caregiver-4"
    assert record["reported_by_caregiver_id"] is None
    assert record["reported_by_label"] is None
    assert len(record["linked_medication_assertions"]) == 1
    assert record["linked_medication_assertions"][0]["medication_id"] == "med-2"
    assert record["current_instruction_authority"] is False


def test_historical_workspace_revision_is_preserved_as_historical_not_current():
    revision = SimpleNamespace(
        id="revision-1", record_id="workspace-1", revision_number=2,
        changed_at=datetime(2026, 11, 30, tzinfo=timezone.utc),
        changed_by_caregiver_id="caregiver-3",
        payload={"instructions": "Caregiver reports medicine was discontinued after discharge."},
    )
    result = project_appointment_medication_context([], revision_rows=[revision])
    record = result["records"][0]
    assert record["source_type"] == "historical_appointment_workspace_revision"
    assert record["epistemic_status"] == "historical_caregiver_report"
    assert record["current_instruction_authority"] is False


def test_name_similarity_does_not_create_medication_assertion_link():
    assertion = SimpleNamespace(
        id="assertion-3", subject_id="med-3", field="dose", asserted_value="5 mg",
        assertion_status="accepted", epistemic_state="caregiver_reviewed",
        source_label="Other source", evidence_ids=["different-evidence"],
    )
    result = project_appointment_medication_context([workspace()], medication_assertions=[assertion])
    assert result["records"][0]["linked_medication_assertions"] == []
