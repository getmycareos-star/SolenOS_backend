"""Evidence-linked appointment medication context projection.

Appointment/workspace text remains a caregiver-authored report. Exact evidence-ID
overlap may link it to an existing medication assertion, but never upgrades that
assertion or chooses a winning instruction.
"""
from __future__ import annotations

from typing import Any, Iterable

MEDICATION_CONTEXT_FIELDS = (
    "medicationReconciliation", "medicationQuestions", "changes",
    "clinicianFindings", "decisions", "instructions", "unanswered",
    "preparation_notes", "medication_questions",
)
MEDICATION_TERMS = (
    "medication", "medicine", "meds", "prescription", "dose", "tablet",
    "capsule", "pill", " mg", "mcg", "discontinued", "stopped", "started",
    "withheld", "refused", "missed", "pharmacy", "refill",
)


def _text_items(value: Any, limit: int = 1200) -> list[str]:
    if isinstance(value, str):
        value = value.strip()
        return [value[:limit]] if value else []
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return [str(value)[:limit]]
    if isinstance(value, (list, tuple)):
        items: list[str] = []
        for item in value[:20]:
            if isinstance(item, str) and item.strip():
                items.append(item.strip()[:limit])
            elif isinstance(item, dict):
                # Keep structured appointment questions bounded and labelled.
                label = item.get("question") or item.get("label") or item.get("text")
                if isinstance(label, str) and label.strip():
                    items.append(label.strip()[:limit])
        return items
    return []


def _evidence_ids(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple, set)):
        return []
    return list(dict.fromkeys(
        str(item).strip() for item in value
        if isinstance(item, str) and item.strip()
    ))[:50]


def _medication_fields(payload: Any) -> list[dict[str, str]]:
    if not isinstance(payload, dict):
        return []
    fields: list[dict[str, str]] = []
    for field in MEDICATION_CONTEXT_FIELDS:
        for value in _text_items(payload.get(field)):
            if field in {"medicationReconciliation", "medicationQuestions", "medication_questions"} or any(
                term in value.casefold() for term in MEDICATION_TERMS
            ):
                fields.append({"field": field, "reported_text": value})
    return fields


def _assertion_links(evidence_ids: list[str], assertions: Iterable[Any]) -> list[dict[str, Any]]:
    if not evidence_ids:
        return []
    wanted = set(evidence_ids)
    links: list[dict[str, Any]] = []
    for assertion in assertions:
        raw_ids = getattr(assertion, "evidence_ids", None)
        if not isinstance(raw_ids, (list, tuple, set)):
            continue
        overlap = [str(value) for value in raw_ids if str(value) in wanted]
        if not overlap:
            continue
        links.append({
            "assertion_id": str(getattr(assertion, "id", "") or ""),
            "medication_id": str(getattr(assertion, "subject_id", "") or ""),
            "field": str(getattr(assertion, "field", "") or ""),
            "reported_value": str(getattr(assertion, "asserted_value", "") or "")[:240],
            "assertion_status": str(getattr(assertion, "assertion_status", "unknown") or "unknown"),
            "epistemic_state": str(getattr(assertion, "epistemic_state", "unknown") or "unknown"),
            "source_label": str(getattr(assertion, "source_label", "") or "Source not labelled")[:120],
            "matched_evidence_ids": overlap[:20],
            "current_instruction_authority": False,
        })
    return links[:100]


def project_appointment_medication_context(
    workspace_rows: Iterable[Any],
    *,
    appointment_rows: Iterable[Any] = (),
    revision_rows: Iterable[Any] = (),
    medication_assertions: Iterable[Any] = (),
) -> dict[str, Any]:
    """Project current and historical appointment context with exact source links."""
    assertions = list(medication_assertions)
    records: list[dict[str, Any]] = []
    examined_workspaces = 0
    examined_appointments = 0
    examined_revisions = 0

    for row in workspace_rows:
        examined_workspaces += 1
        payload = getattr(row, "payload", None)
        fields = _medication_fields(payload)
        if not fields:
            continue
        evidence_ids = _evidence_ids(
            payload.get("attachedEvidenceIds", payload.get("attached_evidence_ids"))
            if isinstance(payload, dict) else None
        )
        updated_at = getattr(row, "updated_at", None)
        records.append({
            "source_record_id": str(getattr(row, "id", "") or ""),
            "source_type": "caregiver_authored_appointment_workspace",
            "appointment_id": str(getattr(row, "appointment_id", "") or "") or None,
            "status": str(getattr(row, "status", "unknown") or "unknown"),
            "version_number": getattr(row, "version_number", None),
            "updated_at": updated_at.isoformat() if updated_at else None,
            "recorded_by_caregiver_id": str(getattr(row, "updated_by_caregiver_id", None) or getattr(row, "created_by_caregiver_id", "") or "") or None,
            "reported_by_caregiver_id": str(payload.get("reported_by_caregiver_id") or "") or None,
            "reported_by_label": payload.get("reported_by_label"),
            "fields": fields,
            "source_evidence_ids": evidence_ids,
            "linked_medication_assertions": _assertion_links(evidence_ids, assertions),
            "epistemic_status": "caregiver_reported_context",
            "current_instruction_authority": False,
            "interpretation_limit": "These are appointment-workspace notes. Exact evidence links are shown where available, but the notes do not independently verify a prescription or change the current medication record.",
        })

    for row in revision_rows:
        examined_revisions += 1
        payload = getattr(row, "payload", None)
        fields = _medication_fields(payload)
        if not fields:
            continue
        changed_at = getattr(row, "changed_at", None)
        records.append({
            "source_record_id": str(getattr(row, "record_id", "") or ""),
            "source_type": "historical_appointment_workspace_revision",
            "revision_id": str(getattr(row, "id", "") or ""),
            "revision_number": getattr(row, "revision_number", None),
            "updated_at": changed_at.isoformat() if changed_at else None,
            "recorded_by_caregiver_id": str(getattr(row, "changed_by_caregiver_id", "") or "") or None,
            "reported_by_caregiver_id": str(payload.get("reported_by_caregiver_id") or "") or None,
            "reported_by_label": payload.get("reported_by_label"),
            "fields": fields,
            "source_evidence_ids": [],
            "linked_medication_assertions": [],
            "epistemic_status": "historical_caregiver_report",
            "current_instruction_authority": False,
            "interpretation_limit": "This is an earlier saved version of appointment notes. It is retained as history and must not be treated as the latest instruction.",
        })

    for row in appointment_rows:
        examined_appointments += 1
        payload = {
            "preparation_notes": getattr(row, "preparation_notes", None),
            "medication_questions": getattr(row, "medication_questions", None),
        }
        fields = _medication_fields(payload)
        if not fields:
            continue
        evidence_ids = _evidence_ids(getattr(row, "evidence_ids", None))
        records.append({
            "source_record_id": str(getattr(row, "id", "") or ""),
            "source_type": "appointment_record",
            "appointment_id": str(getattr(row, "id", "") or ""),
            "status": str(getattr(row, "status", "unknown") or "unknown"),
            "updated_at": getattr(row, "updated_at", None).isoformat() if getattr(row, "updated_at", None) else None,
            "recorded_by_caregiver_id": str(getattr(row, "created_by_caregiver_id", "") or "") or None,
            "reported_by_caregiver_id": None,
            "reported_by_label": None,
            "fields": fields,
            "source_evidence_ids": evidence_ids,
            "linked_medication_assertions": _assertion_links(evidence_ids, assertions),
            "epistemic_status": "caregiver_reported_context",
            "current_instruction_authority": False,
            "interpretation_limit": "These are notes attached to the appointment record, not independently verified current medication instructions.",
        })

    records.sort(key=lambda item: (item.get("updated_at") or "", item["source_type"], item["source_record_id"]), reverse=True)
    return {
        "records": records[:300],
        "source_coverage": {
            "workspace_rows_examined": examined_workspaces,
            "appointment_rows_examined": examined_appointments,
            "revision_rows_examined": examined_revisions,
            "records_returned": min(len(records), 300),
            "records_may_be_truncated": len(records) > 300,
        },
        "limitations": [
            "Appointment and workspace notes are reported context, not current prescription instructions.",
            "Only exact shared evidence IDs create a link to a medication assertion; name similarity alone is not used to match prescriptions.",
            "A reported medication change must be checked against the original discharge or visit documentation and confirmed with the prescribing professional or pharmacist.",
            "Earlier workspace revisions are historical reports and are never treated as current instructions.",
        ],
    }
