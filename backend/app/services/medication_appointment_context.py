"""Bounded extraction of appointment-workspace medication context.

Appointment notes are caregiver-authored context, not accepted medication
instructions. This adapter preserves provenance and never changes LCR assertions.
"""
from __future__ import annotations
from typing import Any, Iterable

MEDICATION_CONTEXT_FIELDS = ("medicationReconciliation", "medicationQuestions", "changes", "clinicianFindings", "decisions", "instructions", "unanswered")
MEDICATION_TERMS = ("medication", "medicine", "meds", "prescription", "dose", "tablet", "capsule", "pill", "mg", "mcg", "discontinued", "stopped", "started", "withheld", "refused", "missed", "pharmacy", "refill")

def _text(value: Any, limit: int = 1200) -> str | None:
    if isinstance(value, str):
        value = value.strip()
        return value[:limit] if value else None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)[:limit]
    return None

def project_appointment_medication_context(rows: Iterable[Any]) -> dict[str, Any]:
    """Project labelled medication-related appointment notes without promoting them."""
    records: list[dict[str, Any]] = []
    examined = 0
    for row in rows:
        examined += 1
        payload = getattr(row, "payload", None)
        if not isinstance(payload, dict):
            continue
        fields: list[dict[str, str]] = []
        for field in MEDICATION_CONTEXT_FIELDS:
            value = _text(payload.get(field))
            if value is None:
                continue
            if field not in {"medicationReconciliation", "medicationQuestions"} and not any(term in value.casefold() for term in MEDICATION_TERMS):
                continue
            fields.append({"field": field, "reported_text": value})
        if not fields:
            continue
        updated_at = getattr(row, "updated_at", None)
        records.append({
            "workspace_id": str(getattr(row, "id", "") or ""),
            "appointment_id": str(getattr(row, "appointment_id", "") or "") or None,
            "status": str(getattr(row, "status", "unknown") or "unknown"),
            "version_number": getattr(row, "version_number", None),
            "updated_at": updated_at.isoformat() if updated_at else None,
            "created_by_caregiver_id": str(getattr(row, "created_by_caregiver_id", "") or "") or None,
            "fields": fields,
            "source_type": "caregiver_authored_appointment_workspace",
            "epistemic_status": "caregiver_reported_context",
            "current_instruction_authority": False,
            "interpretation_limit": "These are appointment-workspace notes. They may describe what someone said during a visit, but they are not independently verified and do not change the current medication record.",
        })
    return {
        "records": records,
        "source_coverage": {"rows_examined": examined, "records_returned": len(records)},
        "limitations": [
            "Appointment notes are shown as reported context, not as current prescription instructions.",
            "A reported medication change must be checked against the discharge or visit documentation and confirmed with the prescribing professional or pharmacist.",
        ],
    }
