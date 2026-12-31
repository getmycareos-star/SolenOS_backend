"""Shared task/context/expectation contract creation and projection helpers.

This service is intentionally deterministic. It never infers a clinical target or
creates a responsibility from an observation; callers must already be creating
an explicit Open Loop responsibility.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.models.open_loop import OpenLoopRecord
from app.models.open_loop_intelligence import OpenLoopIntelligence, OpenLoopIntelligenceRevision


def seed_task_context_contract(
    db: Session,
    *,
    loop: OpenLoopRecord,
    caregiver_id: str,
    context_refs: list[dict[str, str]],
    expectations: list[dict[str, Any]],
    context_note: str,
    change_reason: str,
    owner_caregiver_id: str | None = None,
    clear_owner: bool = False,
    due_at: datetime | None = None,
    replace_system_default_expectations: bool = False,
) -> OpenLoopIntelligence:
    """Create revision 1 for a newly accepted responsibility in the caller transaction.

    Existing caregiver-authored plans are never overwritten by source synchronizers.
    """
    existing = db.query(OpenLoopIntelligence).filter(
        OpenLoopIntelligence.person_id == loop.person_id,
        OpenLoopIntelligence.loop_id == loop.id,
    ).with_for_update().first()
    if existing is not None:
        existing_refs = list(existing.context_refs or [])
        existing_keys = {
            (str(ref.get("type") or ""), str(ref.get("id") or ""))
            for ref in existing_refs if isinstance(ref, dict)
        }
        additions = [
            {"type": str(ref.get("type")), "id": str(ref.get("id"))}
            for ref in context_refs
            if isinstance(ref, dict)
            and ref.get("type") and ref.get("id")
            and (str(ref.get("type")), str(ref.get("id"))) not in existing_keys
        ]
        owner_changed = (
            (owner_caregiver_id is not None and existing.owner_caregiver_id != owner_caregiver_id)
            or (clear_owner and existing.owner_caregiver_id is not None)
        )
        is_replaceable_default = (
            replace_system_default_expectations
            and len(existing.expectations or []) == 1
            and isinstance((existing.expectations or [{}])[0], dict)
            and (existing.expectations or [{}])[0].get("system_default") is True
        )
        if additions or owner_changed or is_replaceable_default:
            if additions:
                existing.context_refs = existing_refs + additions
            if owner_changed:
                existing.owner_caregiver_id = owner_caregiver_id
            if is_replaceable_default:
                existing.context_note = context_note.strip()[:8000] or existing.context_note
                if due_at is not None:
                    existing.due_at = due_at
                existing.expectations = [{
                    "id": str(item["id"]),
                    "outcome": str(item["outcome"]),
                    "acceptance_criteria": [
                        str(value) for value in item.get("acceptance_criteria", [])
                        if isinstance(value, str) and value.strip()
                    ],
                    "status": "pending",
                    "evidence_ids": [],
                    "rationale": None,
                } for item in expectations if isinstance(item, dict)]
                if not existing.expectations:
                    raise ValueError("A source-specific responsibility requires at least one intended outcome.")
            existing.revision += 1
            existing.updated_at = datetime.now(timezone.utc)
            db.add(OpenLoopIntelligenceRevision(
                person_id=loop.person_id,
                loop_id=loop.id,
                intelligence_id=existing.id,
                caregiver_id=caregiver_id,
                revision=existing.revision,
                change_reason=change_reason[:1000],
                snapshot={
                    "task_statement": existing.task_statement,
                    "context_note": existing.context_note,
                    "context_refs": existing.context_refs or [],
                    "expectations": existing.expectations or [],
                    "owner_caregiver_id": existing.owner_caregiver_id,
                    "due_at": existing.due_at.isoformat() if existing.due_at else None,
                    "revision": existing.revision,
                },
                created_at=existing.updated_at,
            ))
            db.flush()
        return existing
    normalized_refs = []
    seen = set()
    for ref in context_refs:
        if not isinstance(ref, dict):
            continue
        source_type = str(ref.get("type") or "").strip()
        source_id = str(ref.get("id") or "").strip()
        if source_type and source_id and (source_type, source_id) not in seen:
            seen.add((source_type, source_id))
            normalized_refs.append({"type": source_type, "id": source_id})
    normalized_expectations = []
    for item in expectations:
        if not isinstance(item, dict):
            continue
        normalized_expectations.append({
            "id": str(item["id"]),
            "outcome": str(item["outcome"]),
            "acceptance_criteria": [
                str(value) for value in item.get("acceptance_criteria", [])
                if isinstance(value, str) and value.strip()
            ],
            "status": "pending",
            "evidence_ids": [],
            "rationale": None,
            **({"system_default": True} if item.get("system_default") is True else {}),
        })
    if not normalized_expectations:
        raise ValueError("An explicitly created responsibility requires at least one intended outcome.")
    now = datetime.now(timezone.utc)
    row = OpenLoopIntelligence(
        person_id=loop.person_id,
        loop_id=loop.id,
        caregiver_id=caregiver_id,
        task_statement=str(loop.title or "").strip(),
        context_note=context_note.strip()[:8000] or None,
        context_refs=normalized_refs,
        expectations=normalized_expectations,
        owner_caregiver_id=owner_caregiver_id,
        due_at=due_at,
        revision=1,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.flush()
    db.add(OpenLoopIntelligenceRevision(
        person_id=loop.person_id,
        loop_id=loop.id,
        intelligence_id=row.id,
        caregiver_id=caregiver_id,
        revision=1,
        change_reason=change_reason[:1000],
        snapshot={
            "task_statement": row.task_statement,
            "context_note": row.context_note,
            "context_refs": normalized_refs,
            "expectations": normalized_expectations,
            "owner_caregiver_id": owner_caregiver_id,
            "due_at": due_at.isoformat() if due_at else None,
            "revision": 1,
        },
        created_at=now,
    ))
    db.flush()
    return row


def evidence_context_refs(items: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    refs = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        evidence_id = item.get("evidence_id")
        if isinstance(evidence_id, str) and evidence_id.strip():
            refs.append({"type": "evidence", "id": evidence_id.strip()})
    return refs



def open_loop_context_refs(
    *,
    source_type: str | None,
    source_id: str | None,
    evidence: list[dict[str, Any]] | None,
) -> list[dict[str, str]]:
    """Build typed links only from persisted source identifiers already attached to a responsibility."""
    refs = evidence_context_refs(evidence)
    supported = {
        "evidence", "care_event", "care_assertion", "appointment",
        "appointment_workspace", "capture_analysis", "registered_action",
        "open_question", "contradiction", "handoff_draft",
        "care_record_relationship", "care_action_outcome", "care_state_revision",
    }
    if source_type in supported and isinstance(source_id, str) and source_id.strip():
        refs.append({"type": source_type, "id": source_id.strip()})
    elif source_type == "appointment_workspace_follow_up" and isinstance(source_id, str) and ":" in source_id:
        workspace_id = source_id.split(":", 1)[0].strip()
        if workspace_id:
            refs.append({"type": "appointment_workspace", "id": workspace_id})
    record_types = {
        "daily_care_entry": "care_event",
        "care_event": "care_event",
        "care_assertion": "care_assertion",
        "appointment": "appointment",
        "appointment_workspace": "appointment_workspace",
        "capture_analysis": "capture_analysis",
    }
    for item in evidence or []:
        if not isinstance(item, dict):
            continue
        record_type = record_types.get(str(item.get("record_type") or ""))
        record_id = item.get("record_id")
        if record_type and isinstance(record_id, str) and record_id.strip():
            refs.append({"type": record_type, "id": record_id.strip()})
        appointment_id = item.get("appointment_id")
        if isinstance(appointment_id, str) and appointment_id.strip():
            refs.append({"type": "appointment", "id": appointment_id.strip()})
        analysis_id = item.get("analysis_id") or item.get("document_analysis_id")
        if isinstance(analysis_id, str) and analysis_id.strip():
            refs.append({"type": "capture_analysis", "id": analysis_id.strip()})
        event_id = item.get("event_id") or item.get("care_event_id")
        if isinstance(event_id, str) and event_id.strip():
            refs.append({"type": "care_event", "id": event_id.strip()})
        assertion_id = item.get("assertion_id") or item.get("care_assertion_id")
        if isinstance(assertion_id, str) and assertion_id.strip():
            refs.append({"type": "care_assertion", "id": assertion_id.strip()})
        workspace_id = item.get("workspace_id")
        if isinstance(workspace_id, str) and workspace_id.strip():
            refs.append({"type": "appointment_workspace", "id": workspace_id.strip()})
        action_id = item.get("registered_action_id") or item.get("action_id")
        if isinstance(action_id, str) and action_id.strip():
            refs.append({"type": "registered_action", "id": action_id.strip()})
        question_id = item.get("open_question_id") or item.get("question_id")
        if isinstance(question_id, str) and question_id.strip():
            refs.append({"type": "open_question", "id": question_id.strip()})
        contradiction_id = item.get("contradiction_id")
        if isinstance(contradiction_id, str) and contradiction_id.strip():
            refs.append({"type": "contradiction", "id": contradiction_id.strip()})
        handoff_id = item.get("handoff_draft_id")
        if isinstance(handoff_id, str) and handoff_id.strip():
            refs.append({"type": "handoff_draft", "id": handoff_id.strip()})
        relationship_id = item.get("care_record_relationship_id") or item.get("relationship_id")
        if isinstance(relationship_id, str) and relationship_id.strip():
            refs.append({"type": "care_record_relationship", "id": relationship_id.strip()})
        outcome_id = item.get("care_action_outcome_id")
        if isinstance(outcome_id, str) and outcome_id.strip():
            refs.append({"type": "care_action_outcome", "id": outcome_id.strip()})
        revision_id = item.get("care_state_revision_id")
        if isinstance(revision_id, str) and revision_id.strip():
            refs.append({"type": "care_state_revision", "id": revision_id.strip()})
    unique = {}
    for ref in refs:
        unique[(ref["type"], ref["id"])] = ref
    return list(unique.values())
