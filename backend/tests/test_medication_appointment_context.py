from datetime import datetime, timezone
from types import SimpleNamespace
from app.services.medication_appointment_context import project_appointment_medication_context

def test_projects_explicit_medication_reconciliation_as_reported_context():
    row = SimpleNamespace(id="workspace-1", appointment_id="appointment-1", status="saved", version_number=3, updated_at=datetime(2026, 12, 1, tzinfo=timezone.utc), created_by_caregiver_id="caregiver-1", payload={"medicationReconciliation": "Caregiver reports the discharge list includes a new medicine.", "medicationQuestions": "Was the previous dose stopped?", "visitPurpose": "Routine review"})
    result = project_appointment_medication_context([row])
    assert len(result["records"]) == 1
    item = result["records"][0]
    assert item["source_type"] == "caregiver_authored_appointment_workspace"
    assert item["epistemic_status"] == "caregiver_reported_context"
    assert item["current_instruction_authority"] is False
    assert {field["field"] for field in item["fields"]} == {"medicationReconciliation", "medicationQuestions"}
    assert item["appointment_id"] == "appointment-1"

def test_general_appointment_notes_are_not_misclassified_as_medication_context():
    row = SimpleNamespace(id="workspace-2", appointment_id="appointment-2", status="saved", version_number=1, updated_at=None, created_by_caregiver_id="caregiver-1", payload={"changes": "Caregiver says sleep has improved.", "visitPurpose": "Sleep review"})
    assert project_appointment_medication_context([row])["records"] == []

def test_medication_change_in_general_changes_field_is_preserved_without_promoting_it():
    row = SimpleNamespace(id="workspace-3", appointment_id="appointment-3", status="saved", version_number=2, updated_at=None, created_by_caregiver_id="caregiver-2", payload={"changes": "Medication dose was changed at the appointment."})
    result = project_appointment_medication_context([row])
    assert result["records"][0]["fields"][0]["reported_text"].startswith("Medication dose")
    assert result["records"][0]["current_instruction_authority"] is False
