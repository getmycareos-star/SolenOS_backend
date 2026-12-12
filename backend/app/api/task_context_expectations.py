"""Caregiver-governed Task + Context + Expectations API for Open Loops."""
from datetime import datetime, timezone, timedelta
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.models.open_loop import OpenLoopRecord, OpenLoopEvent, OpenLoopOccurrence, OpenLoopDependency
from app.models.open_loop_intelligence import OpenLoopIntelligence, OpenLoopIntelligenceRevision
from app.models.care import Evidence, CareEvent, Caregiver
from app.models.action import Action
from app.models.care_continuity import (
    CareAssertion, CareActionOutcome, CareRecordRelationship, CareStateRevision, EvidenceReviewRecord,
)
from app.models.uncertainty import OpenQuestion, Contradiction
from app.models.privacy_delivery import HandoffDraft
from app.models.time_location import Appointment
from app.models.appointment_workspace import AppointmentWorkspaceRecord
from app.models.capture_analysis import CaptureAnalysis
from app.core.evidence_status import RETIRED_EVIDENCE_STATUSES, blocked_by_latest_source_reviews
from app.models.caregiver_access import CaregiverAccessGrant
from app.services.caregiver_permissions import require_caregiver_permission
from app.services.scal_authorization import evaluate_caregiver_grant
from app.api.open_loops import _scope
from app.services.task_context_engine import open_loop_context_refs

router = APIRouter(prefix="/open-loops", tags=["task-context-expectations"])
EXPECTATION_STATES = {"pending", "in_progress", "satisfied", "not_applicable"}


class ExpectationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=80)
    outcome: str = Field(min_length=1, max_length=1000)
    acceptance_criteria: list[str] = Field(min_length=1, max_length=20)
    status: str = "pending"
    evidence_ids: list[str] = Field(default_factory=list, max_length=30)
    rationale: str | None = Field(default=None, max_length=1000)

    @field_validator("status")
    @classmethod
    def valid_status(cls, value):
        if value not in EXPECTATION_STATES:
            raise ValueError("Unsupported expectation status")
        return value

    @field_validator("id", "outcome")
    @classmethod
    def nonblank_expectation_text(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Expectation identifiers and outcomes cannot be blank.")
        return value

    @field_validator("acceptance_criteria")
    @classmethod
    def valid_criteria(cls, values):
        cleaned = [value.strip() for value in values if isinstance(value, str)]
        if not cleaned or any(not value or len(value) > 1000 for value in cleaned):
            raise ValueError("Each outcome needs non-empty success conditions of at most 1,000 characters.")
        return cleaned


class IntelligenceUpsert(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_statement: str = Field(min_length=1, max_length=4000)
    context_note: str | None = Field(default=None, max_length=8000)
    context_refs: list[dict[str, Any]] = Field(default_factory=list, max_length=50)
    expectations: list[ExpectationInput] = Field(min_length=1, max_length=30)
    owner_caregiver_id: str | None = Field(default=None, max_length=160)
    due_at: datetime | None = None
    expected_revision: int | None = Field(default=None, ge=1)
    change_reason: str = Field(min_length=5, max_length=1000)

    @field_validator("task_statement", "change_reason")
    @classmethod
    def nonblank_plan_text(cls, value):
        value = value.strip()
        if len(value) < 5:
            raise ValueError("Task statements and change reasons must contain meaningful text.")
        return value

    @field_validator("context_note")
    @classmethod
    def normalize_context_note(cls, value):
        return value.strip() or None if value is not None else None

    @field_validator("due_at")
    @classmethod
    def require_aware_due_time(cls, value):
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("Due dates must include a timezone.")
        return value


def _iso(value):
    return value.isoformat() if value else None


def _snapshot(row):
    return {
        "id": row.id, "person_id": row.person_id, "loop_id": row.loop_id,
        "task_statement": row.task_statement, "context_note": row.context_note,
        "context_refs": row.context_refs or [],
        "expectations": [
            {key: value for key, value in item.items() if key != "system_default"}
            if isinstance(item, dict) else item
            for item in (row.expectations or [])
        ],
        "owner_caregiver_id": row.owner_caregiver_id, "due_at": _iso(row.due_at),
        "revision": row.revision, "created_at": _iso(row.created_at), "updated_at": _iso(row.updated_at),
    }


CONTEXT_SOURCE_TYPES = {
    "evidence": Evidence,
    "care_event": CareEvent,
    "care_assertion": CareAssertion,
    "appointment": Appointment,
    "appointment_workspace": AppointmentWorkspaceRecord,
    "capture_analysis": CaptureAnalysis,
    "registered_action": Action,
    "open_question": OpenQuestion,
    "contradiction": Contradiction,
    "handoff_draft": HandoffDraft,
    "care_record_relationship": CareRecordRelationship,
    "care_action_outcome": CareActionOutcome,
    "care_state_revision": CareStateRevision,
}
CONTEXT_SOURCE_TERMINAL_STATES = {
    "care_event": {"deleted", "retracted", "superseded", "historical"},
    "care_assertion": {"rejected", "superseded", "retracted", "withdrawn", "historical"},
    "appointment": {"cancelled", "deleted", "superseded"},
    "appointment_workspace": {"deleted", "superseded"},
    "capture_analysis": {"rejected", "superseded", "withdrawn"},
    "registered_action": {"cancelled", "superseded", "expired"},
    "open_question": {"closed", "cancelled", "dismissed", "superseded"},
    "contradiction": {"superseded"},
    "handoff_draft": {"superseded", "withdrawn", "rejected"},
}


def _source_projection(source_type: str, row: Any | None, source_id: str) -> dict:
    if row is None:
        return {"type": source_type, "id": source_id, "availability": "missing"}
    if source_type == "evidence":
        lifecycle = str(getattr(row, "evidence_status", None) or "active").casefold()
        availability = "retired" if lifecycle in RETIRED_EVIDENCE_STATUSES else "available"
        return {
            "type": source_type, "id": source_id, "availability": availability,
            "status": lifecycle, "label": " ".join(str(row.source_text or "").split())[:180],
            "epistemic_status": row.epistemic_status,
            "source_type": row.source_type, "occurred_at": _iso(row.occurred_at),
            "recorded_at": _iso(row.uploaded_at), "origin_channel": row.origin_channel,
        }
    if source_type == "care_event":
        lifecycle = str(row.status or "recorded").casefold()
        return {
            "type": source_type, "id": source_id,
            "availability": "historical" if lifecycle in CONTEXT_SOURCE_TERMINAL_STATES[source_type] else "available",
            "status": lifecycle, "label": row.title, "event_type": row.event_type,
            "occurred_at": _iso(row.occurred_at), "recorded_at": _iso(row.recorded_at),
            "evidence_ids": row.evidence_ids or [],
        }
    if source_type == "care_assertion":
        lifecycle = str(row.assertion_status or "reported").casefold()
        return {
            "type": source_type, "id": source_id,
            "availability": "historical" if lifecycle in CONTEXT_SOURCE_TERMINAL_STATES[source_type] else "available",
            "status": lifecycle, "epistemic_status": row.epistemic_state,
            "label": " ".join(f"{row.field}: {row.asserted_value}".split())[:180],
            "source_label": row.source_label, "subject_type": row.subject_type,
            "subject_id": row.subject_id, "source_event_id": row.source_event_id,
            "occurred_at": _iso(row.observed_at),
            "event_time_text": row.event_time_text,
            "recorded_at": _iso(row.recorded_at),
            "evidence_ids": row.evidence_ids or [],
        }
    if source_type == "appointment":
        lifecycle = str(row.status or "unknown").casefold()
        return {
            "type": source_type, "id": source_id,
            "availability": "historical" if lifecycle in CONTEXT_SOURCE_TERMINAL_STATES[source_type] else "available",
            "status": lifecycle, "label": row.title,
            "scheduled_at": _iso(row.scheduled_at), "provider": row.provider,
            "recorded_at": _iso(row.created_at), "evidence_ids": row.evidence_ids or [],
        }
    if source_type == "appointment_workspace":
        lifecycle = str(row.status or "unknown").casefold()
        return {
            "type": source_type, "id": source_id,
            "availability": "historical" if lifecycle in CONTEXT_SOURCE_TERMINAL_STATES[source_type] else "available",
            "status": lifecycle, "version": row.version_number,
            "label": str((row.payload or {}).get("visit_purpose") or "Appointment preparation record")[:180],
            "appointment_id": row.appointment_id,
            "recorded_at": _iso(row.created_at), "updated_at": _iso(row.updated_at),
        }
    if source_type == "open_question":
        lifecycle = str(row.status or "open").casefold()
        return {
            "type": source_type, "id": source_id,
            "availability": "historical" if lifecycle in CONTEXT_SOURCE_TERMINAL_STATES[source_type] else "available",
            "status": lifecycle, "label": row.question,
            "subject_type": row.subject_type, "subject_id": row.subject_id,
            "occurred_at": _iso(row.asked_at), "recorded_at": _iso(row.asked_at),
            "answered_at": _iso(row.answered_at), "answer_provenance": row.answer_provenance,
        }
    if source_type == "contradiction":
        lifecycle = str(row.resolution_status or "unresolved").casefold()
        return {
            "type": source_type, "id": source_id,
            "availability": "historical" if lifecycle in CONTEXT_SOURCE_TERMINAL_STATES[source_type] else "available",
            "status": lifecycle, "label": row.description,
            "subject_type": row.subject_type, "subject_id": row.subject_id,
            "field": row.field, "occurred_at": _iso(row.effective_from),
            "recorded_at": _iso(row.created_at), "resolved_at": _iso(row.resolved_at),
            "unresolved_remainder": row.unresolved_remainder,
        }
    if source_type == "handoff_draft":
        lifecycle = str(row.review_status or "pending_review").casefold()
        return {
            "type": source_type, "id": source_id,
            "availability": "historical" if lifecycle in CONTEXT_SOURCE_TERMINAL_STATES[source_type] else "available",
            "status": lifecycle, "label": str(row.purpose or "Care handoff").replace("_", " "),
            "audience": row.audience, "revision": row.revision_number,
            "validation_status": row.validation_status,
            "generation_status": row.generation_status,
            "occurred_at": _iso(row.created_at), "recorded_at": _iso(row.created_at),
            "approved_at": _iso(row.approved_at),
        }
    if source_type == "care_state_revision":
        return {
            "type": source_type, "id": source_id, "availability": "available",
            "status": row.change_kind,
            "label": f"{row.target_type.replace('_', ' ')} {row.change_kind} revision {row.revision_number}",
            "target_type": row.target_type, "target_id": row.target_id,
            "revision": row.revision_number, "evidence_ids": row.evidence_ids or [],
            "occurred_at": _iso(row.changed_at), "recorded_at": _iso(row.changed_at),
            "changed_by_caregiver_id": row.changed_by_caregiver_id,
        }
    if source_type == "care_record_relationship":
        return {
            "type": source_type, "id": source_id, "availability": "available",
            "status": row.relationship_type,
            "relationship_version": row.relationship_version,
            "label": f"Related {row.source_type.replace('_', ' ')} {row.relationship_type.replace('_', ' ')} {row.target_type.replace('_', ' ')}",
            "occurred_at": _iso(row.created_at), "recorded_at": _iso(row.created_at),
        }
    if source_type == "care_action_outcome":
        return {
            "type": source_type, "id": source_id, "availability": "available",
            "status": row.outcome_status,
            "label": row.notes or row.correction_text or "Recorded care action outcome",
            "action_type": row.action_type, "action_id": row.action_id,
            "occurred_at": _iso(row.created_at), "recorded_at": _iso(row.created_at),
            "evidence_ids": row.evidence_ids or [],
        }
    if source_type == "registered_action":
        lifecycle = str(row.status or "unknown").casefold()
        return {
            "type": source_type, "id": source_id,
            "availability": "historical" if lifecycle in CONTEXT_SOURCE_TERMINAL_STATES[source_type] else "available",
            "status": lifecycle, "label": row.normalized_action,
            "original_text": row.original_text, "provenance_notes": row.provenance_notes,
            "action_type": row.action_type, "responsible_caregiver_id": row.responsible_caregiver_id,
            "deadline": _iso(row.deadline), "approved_at": _iso(row.approved_at),
            "completed_at": _iso(row.completed_at),
            "source_evidence_ids": row.source_evidence_ids or [row.source_evidence_id],
            "completion_evidence_ids": row.completion_evidence_ids or [],
            "recorded_at": _iso(row.created_at), "updated_at": _iso(row.updated_at),
        }
    lifecycle = str(row.extraction_status or "unknown").casefold()
    return {
        "type": source_type, "id": source_id,
        "availability": "historical" if lifecycle in CONTEXT_SOURCE_TERMINAL_STATES[source_type] else "available",
        "status": lifecycle, "label": " ".join(str(row.source_text or "").split())[:180],
        "source_event_id": row.source_event_id,
        "source_evidence_id": row.source_evidence_id,
        "recorded_at": _iso(row.created_at), "updated_at": _iso(row.updated_at),
    }


def _latest_relationship_versions(rows: list[CareRecordRelationship]) -> list[CareRecordRelationship]:
    latest: dict[tuple[str, str, str, str], CareRecordRelationship] = {}
    for row in rows:
        key = (
            str(row.source_type), str(row.source_id),
            str(row.target_type), str(row.target_id),
        )
        current = latest.get(key)
        if current is None or int(row.relationship_version or 1) > int(current.relationship_version or 1):
            latest[key] = row
    return list(latest.values())


def _expand_relationship_context_refs(
    db: Session,
    person_id: str,
    refs: list[dict],
    *,
    limit: int = 50,
) -> list[dict]:
    keys = {
        (str(ref.get("type") or ""), str(ref.get("id") or ""))
        for ref in refs
        if isinstance(ref, dict) and ref.get("type") and ref.get("id")
    }
    ids_by_type: dict[str, set[str]] = {}
    for source_type, source_id in keys:
        if source_type in CONTEXT_SOURCE_TYPES:
            ids_by_type.setdefault(source_type, set()).add(source_id)
    predicates = []
    for source_type, source_ids in ids_by_type.items():
        predicates.extend([
            and_(CareRecordRelationship.source_type == source_type,
                 CareRecordRelationship.source_id.in_(sorted(source_ids))),
            and_(CareRecordRelationship.target_type == source_type,
                 CareRecordRelationship.target_id.in_(sorted(source_ids))),
        ])
    if not predicates:
        return refs
    relationships = _latest_relationship_versions(db.query(CareRecordRelationship).filter(
        CareRecordRelationship.person_id == str(person_id),
        or_(*predicates),
    ).order_by(
        CareRecordRelationship.relationship_version.desc(),
        CareRecordRelationship.created_at.desc(),
        CareRecordRelationship.id.desc(),
    ).limit(limit).all())
    expanded = list(refs)
    seen = set(keys)
    for relationship in relationships:
        if len(expanded) >= 50:
            break
        relationship_key = ("care_record_relationship", str(relationship.id))
        if relationship_key not in seen:
            expanded.append({"type": relationship_key[0], "id": relationship_key[1]})
            seen.add(relationship_key)
        source_key = (str(relationship.source_type), str(relationship.source_id))
        target_key = (str(relationship.target_type), str(relationship.target_id))
        if len(expanded) < 50 and source_key in keys and target_key[0] in CONTEXT_SOURCE_TYPES and target_key not in seen:
            expanded.append({"type": target_key[0], "id": target_key[1]})
            seen.add(target_key)
        if len(expanded) < 50 and target_key in keys and source_key[0] in CONTEXT_SOURCE_TYPES and source_key not in seen:
            expanded.append({"type": source_key[0], "id": source_key[1]})
            seen.add(source_key)
    return expanded


def _combined_context_refs(
    db: Session,
    person_id: str,
    loop: OpenLoopRecord,
    saved_refs: list[dict] | None,
    occurrences: list[OpenLoopOccurrence] | None = None,
):
    refs = list(saved_refs or [])
    seen = {
        (str(ref.get("type") or ""), str(ref.get("id") or ""))
        for ref in refs if isinstance(ref, dict)
    }
    inferred = open_loop_context_refs(
        source_type=loop.source_type,
        source_id=loop.source_id,
        evidence=loop.evidence or [],
    )
    if occurrences is None:
        occurrences = db.query(OpenLoopOccurrence).filter(
            OpenLoopOccurrence.person_id == str(person_id),
            OpenLoopOccurrence.loop_id == loop.id,
        ).all()
    for occurrence in occurrences:
        inferred.extend(open_loop_context_refs(
            source_type=occurrence.source_type,
            source_id=occurrence.source_id,
            evidence=occurrence.evidence or [],
        ))
    inferred = list({
        (ref["type"], ref["id"]): ref for ref in inferred
    }.values())
    candidates = [
        ref for ref in inferred
        if (ref["type"], ref["id"]) not in seen
        and ref["type"] in CONTEXT_SOURCE_TYPES
    ]
    for ref in candidates:
        # Preserve broken source lineage so the caregiver sees it as missing
        # rather than having the system silently drop the original reference.
        refs.append(ref)
        seen.add((ref["type"], ref["id"]))
    return _expand_relationship_context_refs(db, person_id, refs)


def _parse_context_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
        except ValueError:
            return None
    return None


def _apply_context_review_state(
    sources: list[dict],
    plan: OpenLoopIntelligence | None,
) -> list[dict]:
    if plan is None or plan.updated_at is None:
        return sources
    reviewed_at = _parse_context_timestamp(plan.updated_at)
    if reviewed_at is None:
        return sources
    for source in sources:
        if source.get("availability") != "available":
            continue
        changed_at = _parse_context_timestamp(source.get("source_changed_at"))
        if changed_at is not None and changed_at > reviewed_at:
            source["availability"] = "changed_since_review"
            source["changed_since_review"] = True
    return sources


def _current_context_sources(db: Session, person_id: str, refs: list[dict]):
    ids_by_type: dict[str, set[str]] = {}
    for ref in refs:
        if not isinstance(ref, dict):
            continue
        source_type = ref.get("type")
        source_id = str(ref.get("id") or "").strip()
        if isinstance(source_type, str) and source_type in CONTEXT_SOURCE_TYPES and source_id:
            ids_by_type.setdefault(source_type, set()).add(source_id)
    rows_by_type: dict[str, dict[str, Any]] = {}
    for source_type, source_ids in ids_by_type.items():
        model = CONTEXT_SOURCE_TYPES[source_type]
        rows = db.query(model).filter(
            model.person_id == str(person_id), model.id.in_(sorted(source_ids)),
        ).all()
        rows_by_type[source_type] = {str(row.id): row for row in rows}

    latest_relationship_ids: set[str] = set()
    linked_relationship_rows = list(rows_by_type.get("care_record_relationship", {}).values())
    if linked_relationship_rows:
        relationship_pairs = {
            (
                str(row.source_type), str(row.source_id),
                str(row.target_type), str(row.target_id),
            )
            for row in linked_relationship_rows
        }
        relationship_predicates = [
            and_(
                CareRecordRelationship.source_type == source_type,
                CareRecordRelationship.source_id == source_id,
                CareRecordRelationship.target_type == target_type,
                CareRecordRelationship.target_id == target_id,
            )
            for source_type, source_id, target_type, target_id in relationship_pairs
        ]
        current_relationship_rows = db.query(CareRecordRelationship).filter(
            CareRecordRelationship.person_id == str(person_id),
            or_(*relationship_predicates),
        ).all()
        latest_relationship_ids = {
            str(row.id) for row in _latest_relationship_versions(current_relationship_rows)
        }

    evidence_ids = sorted(ids_by_type.get("evidence", set()))
    blocked_evidence_ids: set[str] = set()
    if evidence_ids:
        evidence_reviews = db.query(EvidenceReviewRecord).filter(
            EvidenceReviewRecord.person_id == str(person_id),
            EvidenceReviewRecord.evidence_id.in_(evidence_ids),
            EvidenceReviewRecord.review_type.in_(("quality", "reliability")),
        ).all()
        blocked_evidence_ids = blocked_by_latest_source_reviews(evidence_reviews, evidence_ids)

    result = []
    for ref in refs:
        if not isinstance(ref, dict):
            result.append({"type": "unknown", "id": None, "availability": "invalid_reference"})
            continue
        source_type = ref.get("type")
        source_id = str(ref.get("id") or "").strip()
        if not isinstance(source_type, str) or source_type not in CONTEXT_SOURCE_TYPES or not source_id:
            result.append({"type": str(source_type or "unknown")[:80], "id": source_id or None, "availability": "invalid_reference"})
            continue
        row = rows_by_type.get(source_type, {}).get(source_id)
        projection = _source_projection(source_type, row, source_id)
        if (
            source_type == "care_record_relationship"
            and row is not None
            and source_id not in latest_relationship_ids
        ):
            projection["availability"] = "historical"
            projection["is_latest_version"] = False
        elif source_type == "care_record_relationship" and row is not None:
            projection["is_latest_version"] = True
        if row is not None:
            source_changed_at = (
                getattr(row, "updated_at", None)
                or getattr(row, "recorded_at", None)
                or getattr(row, "created_at", None)
                or getattr(row, "uploaded_at", None)
                or getattr(row, "asked_at", None)
                or getattr(row, "changed_at", None)
            )
            projection["source_changed_at"] = _iso(source_changed_at)
        if (
            source_type == "evidence"
            and row is not None
            and projection.get("availability") == "available"
            and source_id in blocked_evidence_ids
        ):
            projection["availability"] = "review_blocked"
        result.append(projection)
    return result


def _combined_context_refs_bulk(
    db: Session,
    person_id: str,
    loops: list[OpenLoopRecord],
    plans_by_loop: dict[str, OpenLoopIntelligence],
    occurrences_by_loop: dict[str, list[OpenLoopOccurrence]],
):
    refs_by_loop: dict[str, list[dict]] = {}
    pending_by_loop: dict[str, list[tuple[str, str]]] = {}
    candidate_refs: dict[tuple[str, str], dict] = {}
    for loop in loops:
        plan = plans_by_loop.get(loop.id)
        refs = list(plan.context_refs or []) if plan else []
        seen = {
            (str(ref.get("type") or ""), str(ref.get("id") or ""))
            for ref in refs if isinstance(ref, dict)
        }
        inferred = open_loop_context_refs(
            source_type=loop.source_type,
            source_id=loop.source_id,
            evidence=loop.evidence or [],
        )
        for occurrence in occurrences_by_loop.get(loop.id, []):
            inferred.extend(open_loop_context_refs(
                source_type=occurrence.source_type,
                source_id=occurrence.source_id,
                evidence=occurrence.evidence or [],
            ))
        unique_inferred = {
            (ref["type"], ref["id"]): ref for ref in inferred
            if isinstance(ref, dict) and ref.get("type") and ref.get("id")
        }
        pending = []
        for key, ref in unique_inferred.items():
            if key in seen or ref["type"] not in CONTEXT_SOURCE_TYPES:
                continue
            candidate_refs[key] = ref
            pending.append(key)
        refs_by_loop[loop.id] = refs
        pending_by_loop[loop.id] = pending

    for loop in loops:
        refs = refs_by_loop[loop.id]
        seen = {
            (str(ref.get("type") or ""), str(ref.get("id") or ""))
            for ref in refs if isinstance(ref, dict)
        }
        for key in pending_by_loop[loop.id]:
            if key not in seen:
                refs.append(candidate_refs[key])
                seen.add(key)

    initial_keys_by_loop = {
        loop_id: {
            (str(ref.get("type") or ""), str(ref.get("id") or ""))
            for ref in refs
            if isinstance(ref, dict) and ref.get("type") and ref.get("id")
        }
        for loop_id, refs in refs_by_loop.items()
    }
    global_ids_by_type: dict[str, set[str]] = {}
    for keys in initial_keys_by_loop.values():
        for source_type, source_id in keys:
            if source_type in CONTEXT_SOURCE_TYPES:
                global_ids_by_type.setdefault(source_type, set()).add(source_id)
    relationship_predicates = []
    for source_type, source_ids in global_ids_by_type.items():
        relationship_predicates.extend([
            and_(CareRecordRelationship.source_type == source_type,
                 CareRecordRelationship.source_id.in_(sorted(source_ids))),
            and_(CareRecordRelationship.target_type == source_type,
                 CareRecordRelationship.target_id.in_(sorted(source_ids))),
        ])
    if relationship_predicates:
        related_relationships = _latest_relationship_versions(db.query(CareRecordRelationship).filter(
            CareRecordRelationship.person_id == str(person_id),
            or_(*relationship_predicates),
        ).order_by(
            CareRecordRelationship.relationship_version.desc(),
            CareRecordRelationship.created_at.desc(),
            CareRecordRelationship.id.desc(),
        ).limit(500).all())
        relationships_by_endpoint: dict[tuple[str, str], list[CareRecordRelationship]] = {}
        for relationship in related_relationships:
            relationships_by_endpoint.setdefault(
                (str(relationship.source_type), str(relationship.source_id)), []
            ).append(relationship)
            relationships_by_endpoint.setdefault(
                (str(relationship.target_type), str(relationship.target_id)), []
            ).append(relationship)
        for loop_id, initial_keys in initial_keys_by_loop.items():
            refs = refs_by_loop[loop_id]
            seen = {
                (str(ref.get("type") or ""), str(ref.get("id") or ""))
                for ref in refs if isinstance(ref, dict)
            }
            for endpoint in initial_keys:
                if len(refs) >= 50:
                    break
                for relationship in relationships_by_endpoint.get(endpoint, []):
                    if len(refs) >= 50:
                        break
                    relation_key = ("care_record_relationship", str(relationship.id))
                    if relation_key not in seen:
                        refs.append({"type": relation_key[0], "id": relation_key[1]})
                        seen.add(relation_key)
                    source_key = (str(relationship.source_type), str(relationship.source_id))
                    target_key = (str(relationship.target_type), str(relationship.target_id))
                    related_key = target_key if endpoint == source_key else source_key
                    if len(refs) < 50 and related_key[0] in CONTEXT_SOURCE_TYPES and related_key not in seen:
                        refs.append({"type": related_key[0], "id": related_key[1]})
                        seen.add(related_key)

    all_refs_by_key = {}
    for refs in refs_by_loop.values():
        for ref in refs:
            if isinstance(ref, dict) and ref.get("type") and ref.get("id"):
                all_refs_by_key[(str(ref["type"]), str(ref["id"]))] = ref
    all_states = _current_context_sources(
        db, person_id, list(all_refs_by_key.values())
    ) if all_refs_by_key else []
    state_by_key = {
        (item.get("type"), item.get("id")): item for item in all_states
    }
    sources_by_loop = {
        loop_id: [
            state_by_key[(str(ref["type"]), str(ref["id"]))]
            for ref in refs
            if isinstance(ref, dict)
            and (str(ref.get("type") or ""), str(ref.get("id") or "")) in state_by_key
        ]
        for loop_id, refs in refs_by_loop.items()
    }
    return refs_by_loop, sources_by_loop


def _validate_evidence(
    db: Session,
    person_id: str,
    refs: list[dict],
    expectations: list[dict],
    *,
    allow_missing_context_refs: set[tuple[str, str]] | None = None,
):
    seen_refs = set()
    for ref in refs:
        if not isinstance(ref, dict) or set(ref) - {"type", "id", "label"}:
            raise HTTPException(status_code=422, detail="Context references must use supported source fields.")
        if "label" in ref and (not isinstance(ref["label"], str) or len(ref["label"]) > 200):
            raise HTTPException(status_code=422, detail="Context source labels must be plain text of at most 200 characters.")
        source_type = ref.get("type")
        source_id = ref.get("id")
        if not isinstance(source_type, str) or source_type not in CONTEXT_SOURCE_TYPES or not isinstance(source_id, str) or not source_id.strip():
            raise HTTPException(status_code=422, detail="Context must link to a supported, saved care-record source.")
        identity = (source_type, source_id.strip())
        if identity in seen_refs:
            raise HTTPException(status_code=422, detail="Context source references must be unique.")
        seen_refs.add(identity)
        model = CONTEXT_SOURCE_TYPES[source_type]
        if db.query(model.id).filter(
            model.person_id == str(person_id), model.id == source_id.strip()
        ).first() is None and identity not in (allow_missing_context_refs or set()):
            raise HTTPException(status_code=404, detail="One or more context sources are not in this care record.")

    supporting_ids = set()
    for item in expectations:
        evidence_ids = item.get("evidence_ids", [])
        if len(evidence_ids) != len(set(evidence_ids)):
            raise HTTPException(status_code=422, detail="Outcome evidence references must be unique.")
        if item.get("status") == "satisfied" and not evidence_ids:
            raise HTTPException(status_code=422, detail="A satisfied expectation needs persisted evidence or must remain unconfirmed.")
        if item.get("status") == "not_applicable" and not str(item.get("rationale") or "").strip():
            raise HTTPException(status_code=422, detail="Explain why an expectation no longer applies before revising it.")
        supporting_ids.update(str(value).strip() for value in evidence_ids)
    if supporting_ids:
        rows = db.query(Evidence).filter(
            Evidence.person_id == str(person_id), Evidence.id.in_(sorted(supporting_ids))
        ).all()
        found = {str(row.id) for row in rows}
        if found != supporting_ids:
            raise HTTPException(status_code=404, detail="One or more outcome evidence items are not in this care record.")
        if any(str(row.evidence_status or "active").casefold() in RETIRED_EVIDENCE_STATUSES for row in rows):
            raise HTTPException(status_code=409, detail="A retired source cannot support a completed care outcome.")
        review_rows = db.query(EvidenceReviewRecord).filter(
            EvidenceReviewRecord.person_id == str(person_id),
            EvidenceReviewRecord.evidence_id.in_(sorted(supporting_ids)),
            EvidenceReviewRecord.review_type.in_(("quality", "reliability")),
        ).all()
        blocked_ids = blocked_by_latest_source_reviews(review_rows, supporting_ids)
        if blocked_ids:
            raise HTTPException(status_code=409, detail="A source with an adverse latest review cannot support a completed care outcome. Choose current supporting evidence or leave the outcome unresolved.")


def _responsibility_deviations(
    loop: OpenLoopRecord,
    plan: OpenLoopIntelligence | None,
    context_sources: list[dict],
    supporting_sources: list[dict],
    evaluation: dict,
    now: datetime,
    owner_assignment_active: bool | None = None,
) -> list[dict]:
    deviations = []
    due_at = (plan.due_at if plan and plan.due_at else loop.deadline_at)
    if due_at is not None:
        normalized_due = due_at.replace(tzinfo=timezone.utc) if due_at.tzinfo is None else due_at.astimezone(timezone.utc)
        if normalized_due <= now:
            deviations.append({"kind": "overdue", "severity": "operational", "detail": "The recorded due time has passed."})
        elif normalized_due <= now.replace(microsecond=0) + timedelta(hours=24):
            deviations.append({"kind": "due_soon", "severity": "operational", "detail": "The recorded due time is within 24 hours."})
    if loop.dependency_blocked:
        deviations.append({"kind": "blocked_by_prerequisite", "severity": "operational", "detail": "A prerequisite care responsibility remains unresolved."})
    if loop.dependency_review_required:
        deviations.append({"kind": "dependency_changed", "severity": "review", "detail": "A related care responsibility changed and needs review."})
    if owner_assignment_active is False:
        deviations.append({"kind": "owner_access_changed", "severity": "review", "detail": "The assigned caregiver no longer has active access to this care record. Reassign the responsibility."})
    if loop.missing_information:
        deviations.append({"kind": "missing_information", "severity": "review", "detail": "Information required to address this responsibility is still missing."})
    if any(item.get("availability") != "available" for item in context_sources):
        deviations.append({"kind": "context_source_changed", "severity": "review", "detail": "One or more related sources changed, are missing or are historical; review the context."})
    if any(item.get("availability") != "available" for item in supporting_sources):
        deviations.append({"kind": "outcome_evidence_changed", "severity": "review", "detail": "Outcome evidence is missing, retired or blocked by its latest review."})
    if plan is None:
        deviations.append({"kind": "outcome_contract_missing", "severity": "review", "detail": "The intended outcome and its success conditions have not yet been defined."})
    elif not evaluation.get("completion_is_proven"):
        deviations.append({"kind": "outcome_unresolved", "severity": "review", "detail": "At least one intended outcome remains unsupported or needs revision."})
    else:
        deviations.append({"kind": "caregiver_review_required", "severity": "review", "detail": "Evidence supports the intended outcomes; a caregiver must review this care matter before it is closed."})
    if loop.status == "waiting":
        deviations.append({"kind": "waiting_for_response", "severity": "operational", "detail": "A response is still outstanding."})
    elif loop.status == "deferred":
        deviations.append({"kind": "deferred", "severity": "review", "detail": "This responsibility was deferred and needs its review condition checked."})
    return deviations


@router.get("/intelligence/board")
def get_task_context_intelligence_board(
    request: Request,
    limit: int = 50,
    offset: int = 0,
    db: Session = Depends(get_db),
):
    """Shared, person-scoped continuity projection for every SolenOS workflow."""
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    if limit < 1 or limit > 100 or offset < 0:
        raise HTTPException(status_code=422, detail="Invalid responsibility board page.")
    # Open responsibilities are person-scoped care continuity records. Any
    # caregiver with LCR access must see unresolved items regardless of who
    # created or currently owns them; ownership never hides an unresolved risk.
    effective_due_at = func.coalesce(
        OpenLoopIntelligence.due_at, OpenLoopRecord.deadline_at,
    )
    query = db.query(OpenLoopRecord).outerjoin(
        OpenLoopIntelligence,
        and_(
            OpenLoopIntelligence.person_id == OpenLoopRecord.person_id,
            OpenLoopIntelligence.loop_id == OpenLoopRecord.id,
        ),
    ).filter(
        OpenLoopRecord.person_id == person_id,
        OpenLoopRecord.status.notin_({"closed", "cancelled"}),
    )
    total = query.count()
    loops = query.order_by(
        effective_due_at.is_(None),
        effective_due_at.asc(),
        OpenLoopRecord.created_at.asc(),
        OpenLoopRecord.id.asc(),
    ).offset(offset).limit(limit).all()
    loop_ids = [loop.id for loop in loops]
    dependency_rows = db.query(OpenLoopDependency).filter(
        OpenLoopDependency.person_id == person_id,
        OpenLoopDependency.dependent_id.in_(loop_ids or ["__none__"]),
        OpenLoopDependency.removed_at.is_(None),
    ).all()
    prerequisite_ids = sorted({row.prerequisite_id for row in dependency_rows})
    prerequisite_rows = db.query(OpenLoopRecord).filter(
        OpenLoopRecord.person_id == person_id,
        OpenLoopRecord.id.in_(prerequisite_ids or ["__none__"]),
    ).all()
    prerequisite_by_id = {row.id: row for row in prerequisite_rows}
    dependencies_by_loop: dict[str, list[dict]] = {}
    for dependency in dependency_rows:
        prerequisite = prerequisite_by_id.get(dependency.prerequisite_id)
        if prerequisite is None:
            continue
        dependencies_by_loop.setdefault(dependency.dependent_id, []).append({
            "id": dependency.id,
            "prerequisite_id": prerequisite.id,
            "title": prerequisite.title,
            "status": prerequisite.status,
            "mandatory": bool(dependency.mandatory),
            "dependency_review_required": bool(prerequisite.dependency_review_required),
        })
    occurrence_rows = db.query(OpenLoopOccurrence).filter(
        OpenLoopOccurrence.person_id == person_id,
        OpenLoopOccurrence.loop_id.in_(loop_ids or ["__none__"]),
    ).all()
    occurrences_by_loop: dict[str, list[OpenLoopOccurrence]] = {}
    for occurrence in occurrence_rows:
        occurrences_by_loop.setdefault(occurrence.loop_id, []).append(occurrence)
    plans = db.query(OpenLoopIntelligence).filter(
        OpenLoopIntelligence.person_id == person_id,
        OpenLoopIntelligence.loop_id.in_(loop_ids or ["__none__"]),
    ).all()
    plan_by_loop = {row.loop_id: row for row in plans}
    context_refs_by_loop, context_sources_by_loop = _combined_context_refs_bulk(
        db, person_id, loops, plan_by_loop, occurrences_by_loop,
    )
    owner_ids = {
        str((plan_by_loop.get(loop.id).owner_caregiver_id if plan_by_loop.get(loop.id) else None) or loop.assigned_caregiver_id)
        for loop in loops
        if (plan_by_loop.get(loop.id).owner_caregiver_id if plan_by_loop.get(loop.id) else None) or loop.assigned_caregiver_id
    }
    owner_rows = db.query(Caregiver.id, Caregiver.name).filter(
        Caregiver.person_id == person_id, Caregiver.id.in_(owner_ids or ["__none__"])
    ).all()
    owner_names = {str(owner_id): owner_name for owner_id, owner_name in owner_rows}
    owner_grants = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id.in_(owner_ids or ["__none__"]),
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).all()
    active_owner_ids = {
        str(grant.caregiver_id)
        for grant in owner_grants
        if evaluate_caregiver_grant(grant, "manage_responsibilities").allowed
    }
    supporting_by_loop = _supporting_evidence_state_bulk(
        db, person_id,
        {loop_id: (plan.expectations or []) for loop_id, plan in plan_by_loop.items()},
    )
    events = db.query(OpenLoopEvent).filter(
        OpenLoopEvent.person_id == person_id,
        OpenLoopEvent.loop_id.in_(loop_ids or ["__none__"]),
    ).order_by(OpenLoopEvent.created_at.desc()).all()
    latest_event_by_loop = {}
    for event in events:
        latest_event_by_loop.setdefault(event.loop_id, event)
    items = []
    now = datetime.now(timezone.utc)
    for loop in loops:
        plan = plan_by_loop.get(loop.id)
        context_refs = context_refs_by_loop.get(loop.id, [])
        context_sources = _apply_context_review_state(
            context_sources_by_loop.get(loop.id, []), plan,
        )
        supporting = supporting_by_loop.get(loop.id, []) if plan else []
        evaluation = evaluate_expectations(plan, supporting) if plan else {
            "state": "not_defined", "completion_is_proven": False,
            "rule": "The caregiver has not yet defined the intended outcome and its success conditions.",
        }
        latest_event = latest_event_by_loop.get(loop.id)
        effective_owner_id = (plan.owner_caregiver_id if plan else None) or loop.assigned_caregiver_id
        owner_assignment_active = (
            None if effective_owner_id is None else str(effective_owner_id) in active_owner_ids
        )
        items.append({
            "responsibility": {
                "id": loop.id, "title": loop.title, "description": loop.description,
                "status": loop.status, "priority": loop.priority,
                "deadline_at": _iso(loop.deadline_at), "source_type": loop.source_type,
                "source_id": loop.source_id, "owner_label": loop.owner_label,
                "assigned_caregiver_id": loop.assigned_caregiver_id,
                "owner_caregiver_id": (plan.owner_caregiver_id if plan else None) or loop.assigned_caregiver_id,
                "owner_name": owner_names.get(str(effective_owner_id)),
                "owner_assignment_active": owner_assignment_active,
                "dependency_blocked": bool(loop.dependency_blocked),
                "dependency_review_required": bool(loop.dependency_review_required),
                "dependencies": dependencies_by_loop.get(loop.id, []),
                "missing_information": loop.missing_information or [],
                "updated_at": _iso(loop.updated_at),
            },
            "configured": plan is not None,
            "plan": _snapshot(plan) if plan else None,
            "context_refs": context_refs,
            "context_sources": context_sources,
            "supporting_sources": supporting,
            "evaluation": evaluation,
            "actual_progress": {
                "latest_event_type": latest_event.event_type if latest_event else None,
                "latest_event_at": _iso(latest_event.created_at) if latest_event else None,
                "outcome_status": loop.outcome_status,
                "status": loop.status,
            },
            "deviations": _responsibility_deviations(
                loop, plan, context_sources, supporting, evaluation, now,
                owner_assignment_active=owner_assignment_active,
            ),
        })
    return {"items": items, "total": total, "limit": limit, "offset": offset, "complete": offset + len(items) >= total}


@router.get("/{loop_id}/intelligence")
def get_task_context_expectations(loop_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    loop = db.query(OpenLoopRecord).filter(OpenLoopRecord.id == loop_id, OpenLoopRecord.person_id == person_id).first()
    if loop is None:
        raise HTTPException(status_code=404, detail="Care responsibility not found.")
    row = db.query(OpenLoopIntelligence).filter(
        OpenLoopIntelligence.person_id == person_id, OpenLoopIntelligence.loop_id == loop_id
    ).first()
    if row is None:
        inherited_refs = _combined_context_refs(db, person_id, loop, [])
        return {
            "configured": False, "loop_id": loop_id,
            "task": {"title": loop.title, "description": loop.description},
            "owner_caregiver_id": loop.assigned_caregiver_id,
            "due_at": _iso(loop.deadline_at),
            "context_refs": inherited_refs,
            "inherited_context_refs": inherited_refs,
            "context_sources": _current_context_sources(db, person_id, inherited_refs),
        }
    inherited_context_refs = _combined_context_refs(db, person_id, loop, [])
    context_refs = _combined_context_refs(db, person_id, loop, row.context_refs or [])
    context_sources = _apply_context_review_state(
        _current_context_sources(db, person_id, context_refs), row,
    )
    return {
        "configured": True,
        **_snapshot(row),
        "owner_caregiver_id": row.owner_caregiver_id or loop.assigned_caregiver_id,
        "due_at": _iso(row.due_at or loop.deadline_at),
        "context_refs": context_refs,
        "inherited_context_refs": inherited_context_refs,
        "context_sources": context_sources,
        "supporting_sources": _supporting_evidence_state(db, person_id, row.expectations or []),
        "evaluation": evaluate_expectations(row, _supporting_evidence_state(db, person_id, row.expectations or [])),
    }


@router.put("/{loop_id}/intelligence")
def put_task_context_expectations(loop_id: str, payload: IntelligenceUpsert, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_responsibilities")
    loop = db.query(OpenLoopRecord).filter(
        OpenLoopRecord.id == loop_id, OpenLoopRecord.person_id == person_id
    ).with_for_update().first()
    if loop is None:
        raise HTTPException(status_code=404, detail="Care responsibility not found.")
    if loop.status in {"closed", "cancelled"}:
        raise HTTPException(status_code=409, detail="Reopen this care matter before changing its outcome expectations.")
    expectations = [item.model_dump() for item in payload.expectations]
    if len({item["id"] for item in expectations}) != len(expectations):
        raise HTTPException(status_code=422, detail="Expectation identifiers must be unique.")
    inherited_context_refs = _combined_context_refs(db, person_id, loop, [])
    inherited_context_keys = {
        (str(ref.get("type") or ""), str(ref.get("id") or ""))
        for ref in inherited_context_refs if isinstance(ref, dict)
    }
    context_refs = _combined_context_refs(db, person_id, loop, payload.context_refs)
    _validate_evidence(
        db, person_id, payload.context_refs, expectations,
        allow_missing_context_refs=inherited_context_keys,
    )
    if payload.due_at is not None and payload.due_at.tzinfo is None:
        raise HTTPException(status_code=422, detail="Due dates must include a timezone.")
    if payload.owner_caregiver_id:
        owner = db.query(CaregiverAccessGrant).filter(
            CaregiverAccessGrant.person_id == person_id,
            CaregiverAccessGrant.caregiver_id == payload.owner_caregiver_id,
            CaregiverAccessGrant.status == "active",
            CaregiverAccessGrant.revoked_at.is_(None),
        ).first()
        if owner is None:
            raise HTTPException(status_code=404, detail="The responsible caregiver is not an active member of this care record.")
        owner_policy = evaluate_caregiver_grant(owner, "manage_responsibilities")
        if not owner_policy.allowed:
            raise HTTPException(
                status_code=409,
                detail="The selected caregiver does not have permission to own care responsibilities.",
            )
    row = db.query(OpenLoopIntelligence).filter(
        OpenLoopIntelligence.person_id == person_id, OpenLoopIntelligence.loop_id == loop_id
    ).with_for_update().first()
    now = datetime.now(timezone.utc)
    if row is None:
        if payload.expected_revision is not None:
            raise HTTPException(status_code=409, detail="This care plan changed. Refresh before editing.")
        row = OpenLoopIntelligence(
            person_id=person_id, loop_id=loop_id, caregiver_id=caregiver_id,
            task_statement=payload.task_statement, context_note=payload.context_note,
            context_refs=context_refs, expectations=expectations,
            owner_caregiver_id=payload.owner_caregiver_id,
            due_at=payload.due_at.astimezone(timezone.utc) if payload.due_at else None,
            revision=1,
        )
        db.add(row)
        db.flush()
    else:
        if payload.expected_revision is None or payload.expected_revision != row.revision:
            raise HTTPException(status_code=409, detail="This care plan changed after it was displayed. Refresh and review it.")
        row.task_statement = payload.task_statement
        row.context_note = payload.context_note
        row.context_refs = context_refs
        row.expectations = expectations
        row.owner_caregiver_id = payload.owner_caregiver_id
        row.due_at = payload.due_at.astimezone(timezone.utc) if payload.due_at else None
        row.revision += 1
        row.updated_at = now
    snap = _snapshot(row)
    db.add(OpenLoopIntelligenceRevision(
        person_id=person_id, loop_id=loop_id, intelligence_id=row.id,
        caregiver_id=caregiver_id, revision=row.revision,
        change_reason=payload.change_reason, snapshot=snap,
    ))
    db.commit()
    db.refresh(row)
    saved_inherited_context_refs = _combined_context_refs(db, person_id, loop, [])
    saved_context_refs = _combined_context_refs(db, person_id, loop, row.context_refs or [])
    saved_context_sources = _apply_context_review_state(
        _current_context_sources(db, person_id, saved_context_refs), row,
    )
    return {
        "saved": True,
        **_snapshot(row),
        "owner_caregiver_id": row.owner_caregiver_id or loop.assigned_caregiver_id,
        "due_at": _iso(row.due_at or loop.deadline_at),
        "context_refs": saved_context_refs,
        "inherited_context_refs": saved_inherited_context_refs,
        "context_sources": saved_context_sources,
        "supporting_sources": _supporting_evidence_state(db, person_id, row.expectations or []),
        "evaluation": evaluate_expectations(row, _supporting_evidence_state(db, person_id, row.expectations or [])),
    }




def _supporting_evidence_state(db: Session, person_id: str, expectations: list[dict]) -> list[dict]:
    ids = sorted({
        str(evidence_id)
        for item in expectations
        if isinstance(item, dict)
        for evidence_id in (item.get("evidence_ids") or [])
        if evidence_id
    })
    if not ids:
        return []
    rows = db.query(Evidence).filter(
        Evidence.person_id == str(person_id), Evidence.id.in_(ids)
    ).all()
    by_id = {str(row.id): row for row in rows}
    reviews = db.query(EvidenceReviewRecord).filter(
        EvidenceReviewRecord.person_id == str(person_id),
        EvidenceReviewRecord.evidence_id.in_(ids),
        EvidenceReviewRecord.review_type.in_(("quality", "reliability")),
    ).all()
    blocked = blocked_by_latest_source_reviews(reviews, ids)
    result = []
    for evidence_id in ids:
        row = by_id.get(evidence_id)
        lifecycle = str(getattr(row, "evidence_status", None) or "active").casefold() if row else None
        state = (
            "missing" if row is None
            else "retired" if lifecycle in RETIRED_EVIDENCE_STATUSES
            else "review_blocked" if evidence_id in blocked
            else "available"
        )
        result.append({
            "evidence_id": evidence_id, "availability": state,
            "evidence_status": lifecycle,
            "epistemic_status": getattr(row, "epistemic_status", None) if row else None,
            "source_type": getattr(row, "source_type", None) if row else None,
            "occurred_at": _iso(getattr(row, "occurred_at", None)) if row else None,
            "recorded_at": _iso(getattr(row, "uploaded_at", None)) if row else None,
        })
    return result

def _supporting_evidence_state_bulk(
    db: Session,
    person_id: str,
    expectations_by_key: dict[str, list[dict]],
) -> dict[str, list[dict]]:
    ids = sorted({
        str(evidence_id)
        for expectations in expectations_by_key.values()
        for item in expectations
        if isinstance(item, dict)
        for evidence_id in (item.get("evidence_ids") or [])
        if evidence_id
    })
    if not ids:
        return {key: [] for key in expectations_by_key}
    rows = db.query(Evidence).filter(
        Evidence.person_id == str(person_id), Evidence.id.in_(ids)
    ).all()
    by_id = {str(row.id): row for row in rows}
    reviews = db.query(EvidenceReviewRecord).filter(
        EvidenceReviewRecord.person_id == str(person_id),
        EvidenceReviewRecord.evidence_id.in_(ids),
        EvidenceReviewRecord.review_type.in_(("quality", "reliability")),
    ).all()
    blocked = blocked_by_latest_source_reviews(reviews, ids)
    states = {}
    for evidence_id in ids:
        row = by_id.get(evidence_id)
        lifecycle = str(getattr(row, "evidence_status", None) or "active").casefold() if row else None
        states[evidence_id] = {
            "evidence_id": evidence_id,
            "availability": (
                "missing" if row is None
                else "retired" if lifecycle in RETIRED_EVIDENCE_STATUSES
                else "review_blocked" if evidence_id in blocked
                else "available"
            ),
            "evidence_status": lifecycle,
            "epistemic_status": getattr(row, "epistemic_status", None) if row else None,
            "source_type": getattr(row, "source_type", None) if row else None,
            "occurred_at": _iso(getattr(row, "occurred_at", None)) if row else None,
            "recorded_at": _iso(getattr(row, "uploaded_at", None)) if row else None,
        }
    return {
        key: [states[evidence_id] for evidence_id in sorted({
            str(value)
            for item in expectations
            if isinstance(item, dict)
            for value in (item.get("evidence_ids") or [])
            if value
        })]
        for key, expectations in expectations_by_key.items()
    }


def evaluate_expectations(row: OpenLoopIntelligence, supporting_sources: list[dict] | None = None):
    expectations = row.expectations or []
    source_state = {item["evidence_id"]: item["availability"] for item in (supporting_sources or [])}
    supported, unresolved, not_applicable = [], [], []
    for item in expectations:
        if not isinstance(item, dict):
            unresolved.append({"id": None})
        elif item.get("status") == "not_applicable":
            if str(item.get("rationale") or "").strip():
                not_applicable.append(item)
            else:
                unresolved.append(item)
        elif item.get("status") != "satisfied":
            unresolved.append(item)
        elif not isinstance(item.get("evidence_ids"), list) or not item.get("evidence_ids") or any(
            source_state.get(str(value)) != "available" for value in item.get("evidence_ids", [])
        ):
            unresolved.append(item)
        else:
            supported.append(item)
    proven = bool(supported) and not unresolved
    return {
        "state": "outcome_supported" if proven else "expectations_revised" if not_applicable and not unresolved else "outcome_unresolved",
        "total": len(expectations), "satisfied": len(supported),
        "not_applicable": len(not_applicable),
        "unresolved_expectation_ids": [item.get("id") for item in unresolved],
        "completion_is_proven": proven,
        "rule": "Each satisfied expectation needs persisted, same-record evidence that remains active and is not blocked by the latest source review. Actions and status changes alone are progress, not proof.",
    }


@router.get("/{loop_id}/intelligence/evidence-options")
def get_task_context_evidence_options(
    loop_id: str,
    request: Request,
    limit: int = 50,
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    if limit < 1 or limit > 100:
        raise HTTPException(status_code=422, detail="Evidence option limit must be between 1 and 100.")
    loop = db.query(OpenLoopRecord.id).filter(
        OpenLoopRecord.id == loop_id, OpenLoopRecord.person_id == person_id
    ).first()
    if loop is None:
        raise HTTPException(status_code=404, detail="Care responsibility not found.")
    rows = db.query(Evidence).filter(
        Evidence.person_id == person_id
    ).order_by(Evidence.uploaded_at.desc(), Evidence.id.desc()).limit(limit).all()
    ids = [str(row.id) for row in rows]
    reviews = db.query(EvidenceReviewRecord).filter(
        EvidenceReviewRecord.person_id == person_id,
        EvidenceReviewRecord.evidence_id.in_(ids or ["__none__"]),
        EvidenceReviewRecord.review_type.in_(("quality", "reliability")),
    ).all()
    blocked = blocked_by_latest_source_reviews(reviews, ids)
    items = []
    for row in rows:
        lifecycle = str(row.evidence_status or "active").casefold()
        availability = (
            "retired" if lifecycle in RETIRED_EVIDENCE_STATUSES
            else "review_blocked" if str(row.id) in blocked
            else "available"
        )
        items.append({
            "id": str(row.id),
            "label": " ".join(str(row.source_text or "").split())[:220] or "Saved care source",
            "source_type": row.source_type,
            "epistemic_status": row.epistemic_status,
            "status": lifecycle,
            "availability": availability,
            "occurred_at": _iso(row.occurred_at),
            "recorded_at": _iso(row.uploaded_at),
        })
    return {"items": items, "limit": limit, "returned": len(items)}


@router.get("/{loop_id}/intelligence/context-options")
def get_task_context_context_options(
    loop_id: str,
    request: Request,
    limit: int = 100,
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    if limit < 1 or limit > 100:
        raise HTTPException(status_code=422, detail="Context option limit must be between 1 and 100.")
    loop = db.query(OpenLoopRecord.id).filter(
        OpenLoopRecord.id == loop_id,
        OpenLoopRecord.person_id == person_id,
    ).first()
    if loop is None:
        raise HTTPException(status_code=404, detail="Care responsibility not found.")

    # Keep the option query bounded per source family, then rank the merged
    # result by recorded time. This exposes actual LCR context without
    # materializing an unbounded person-wide record graph.
    source_queries = [
        ("evidence", Evidence, Evidence.uploaded_at),
        ("care_event", CareEvent, CareEvent.recorded_at),
        ("care_assertion", CareAssertion, CareAssertion.recorded_at),
        ("appointment", Appointment, Appointment.created_at),
        ("appointment_workspace", AppointmentWorkspaceRecord, AppointmentWorkspaceRecord.created_at),
        ("capture_analysis", CaptureAnalysis, CaptureAnalysis.created_at),
        ("registered_action", Action, Action.created_at),
        ("open_question", OpenQuestion, OpenQuestion.asked_at),
        ("contradiction", Contradiction, Contradiction.created_at),
        ("handoff_draft", HandoffDraft, HandoffDraft.created_at),
        ("care_record_relationship", CareRecordRelationship, CareRecordRelationship.created_at),
        ("care_action_outcome", CareActionOutcome, CareActionOutcome.created_at),
        ("care_state_revision", CareStateRevision, CareStateRevision.changed_at),
    ]
    refs = []
    for source_type, model, timestamp_column in source_queries:
        source_query = db.query(model.id).filter(
            model.person_id == str(person_id),
        )
        if source_type == "care_record_relationship":
            source_query = source_query.order_by(
                CareRecordRelationship.relationship_version.desc(),
                timestamp_column.desc().nullslast(),
                model.id.desc(),
            )
        else:
            source_query = source_query.order_by(
                timestamp_column.desc().nullslast(),
                model.id.desc(),
            )
        rows = source_query.limit(50).all()
        refs.extend({"type": source_type, "id": str(row_id)} for (row_id,) in rows)

    states = _current_context_sources(db, person_id, refs) if refs else []
    states.sort(
        key=lambda item: (
            str(item.get("recorded_at") or item.get("occurred_at") or ""),
            str(item.get("type") or ""),
            str(item.get("id") or ""),
        ),
        reverse=True,
    )
    return {
        "items": states[:limit],
        "returned": min(len(states), limit),
        "candidate_count": len(states),
        "limit": limit,
    }


@router.get("/{loop_id}/intelligence/history")
def get_task_context_expectations_history(loop_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    loop = db.query(OpenLoopRecord.id).filter(
        OpenLoopRecord.id == loop_id, OpenLoopRecord.person_id == person_id
    ).first()
    if loop is None:
        raise HTTPException(status_code=404, detail="Care responsibility not found.")
    rows = db.query(OpenLoopIntelligenceRevision).filter(
        OpenLoopIntelligenceRevision.person_id == person_id,
        OpenLoopIntelligenceRevision.loop_id == loop_id,
    ).order_by(OpenLoopIntelligenceRevision.revision.desc()).limit(50).all()
    history = []
    for row in rows:
        snapshot = dict(row.snapshot or {})
        snapshot["expectations"] = [
            {key: value for key, value in item.items() if key != "system_default"}
            if isinstance(item, dict) else item
            for item in (snapshot.get("expectations") or [])
        ]
        history.append({
            "revision": row.revision,
            "actor_caregiver_id": row.caregiver_id,
            "change_reason": row.change_reason,
            "snapshot": snapshot,
            "created_at": _iso(row.created_at),
        })
    return history
