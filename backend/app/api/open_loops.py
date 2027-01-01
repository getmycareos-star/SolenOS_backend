"""Persistent, evidence-backed open-loop tracking for caregiver continuity."""
import asyncio
import hashlib
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import (
    Boolean, Column, DateTime, ForeignKey, Index, Integer, JSON, String, Text,
    UniqueConstraint, and_, case, or_, text, func
)
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from app.core.database import get_db, SessionLocal
from app.core.session_cookies import require_request_session_token
from app.services.caregiver_permissions import require_caregiver_permission
from app.services.scal_authorization import evaluate_caregiver_grant
from app.services.care_continuity_execution import has_unresolved_care_dependency_reassessment, record_care_dependency_reassessment_review
from app.models.anonymous_session import AnonymousSession
from app.models.caregiver_access import CaregiverAccessGrant, CaregiverResponsibilityTransfer
from app.models.care import Evidence, Caregiver
from app.models.care import CareEvent
from app.models.capture_analysis import CaptureAnalysis, DocumentReviewEvent
from app.models.ai_output_governance import AIOutputLCRProposal
from app.core.evidence_status import RETIRED_EVIDENCE_STATUSES, blocked_by_latest_source_reviews
from app.models.care_continuity import EvidenceReviewRecord
from app.models.open_loop import OpenLoopRecord, OpenLoopEvent, OpenLoopOccurrence, OpenLoopDependency
from app.models.action import Action
from app.models.reminder import CareReminder
from app.models.time_location import Appointment
from app.models.appointment_workspace import AppointmentWorkspaceRecord, AppointmentWorkspaceRevision
from app.models.privacy_delivery import HandoffRecord, HandoffRecipient, HandoffAcknowledgement
from app.models.collaboration import EvidenceUpload
from app.services.task_context_engine import seed_task_context_contract, open_loop_context_refs
from app.services.document_access import document_evidence_predicate
from app.models.open_loop_intelligence import OpenLoopIntelligence, OpenLoopIntelligenceRevision
from app.models.caregiver_intelligence import CaregiverProfile, CaregiverResponsibility, CaregiverAppointmentCoverageEvent, CaregiverHandoff
from app.core.caregiver_enums import ResponsibilityStatus, ResponsibilityAcceptanceStatus

router = APIRouter(prefix="/open-loops", tags=["open-loops"])

LOOP_TYPES = {
    "unresolved_concern", "pending_decision", "pending_action", "follow_up",
    "unconfirmed_outcome", "missing_information", "awaiting_response",
    "professional_input", "contradiction", "deferred_decision",
}
OPEN_STATES = {"open", "waiting", "deferred", "blocked", "review_abandoned", "pending_closure_verification"}
TERMINAL_STATES = {"closed", "cancelled"}
ALL_STATES = OPEN_STATES | TERMINAL_STATES
OUTCOME_STATES = {"outcome_unknown", "outcome_reported", "outcome_verified"}
PRIORITY_ORDER = {"critical": 0, "high": 1, "normal": 2, "low": 3}


class LoopCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    loop_type: str
    title: str = Field(min_length=1, max_length=240)
    description: str = Field(min_length=1, max_length=12000)
    evidence: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    uncertainty: str = "unknown"
    source_type: Optional[str] = Field(default=None, max_length=80)
    source_id: Optional[str] = Field(default=None, max_length=160)
    owner_role: Optional[str] = Field(default=None, max_length=100)
    owner_label: Optional[str] = Field(default=None, max_length=200)
    # The creator is not implicitly assigned responsibility.
    assigned_caregiver_id: Optional[str] = Field(default=None, max_length=160)
    deadline_at: Optional[datetime] = None
    deadline_source: Optional[str] = None
    deadline_timezone: Optional[str] = Field(default=None, max_length=80)
    consequence_of_delay: Optional[str] = None
    missing_information: list[str] = Field(default_factory=list, max_length=50)
    options: list[str] = Field(default_factory=list, max_length=50)
    request_text: Optional[str] = Field(default=None, max_length=12000)
    recipient_label: Optional[str] = Field(default=None, max_length=200)
    verification_rule: Optional[str] = Field(default=None, max_length=4000)
    deferred_reason: Optional[str] = Field(default=None, max_length=4000)
    review_at: Optional[datetime] = None
    idempotency_key: Optional[str] = Field(default=None, max_length=160)

    @field_validator("loop_type")
    @classmethod
    def valid_type(cls, value):
        if value not in LOOP_TYPES:
            raise ValueError("Unsupported open-loop type")
        return value

    @field_validator("source_type")
    @classmethod
    def normalize_persisted_change_source_type(cls, value):
        if value is not None and str(value).strip().casefold() == "persisted_change":
            return "persisted_change"
        return value

    @field_validator("deadline_source")
    @classmethod
    def valid_deadline_source(cls, value):
        # API callers may report their own explicit commitment, but cannot
        # impersonate a server policy deadline to escalate attention priority.
        if value is not None and value not in {"explicit_user", "recorded_commitment"}:
            raise ValueError("deadline_source must be an explicit caregiver source")
        return value


class LoopUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Optional[str] = Field(default=None, min_length=1, max_length=240)
    description: Optional[str] = Field(default=None, min_length=1, max_length=12000)
    owner_role: Optional[str] = Field(default=None, max_length=100)
    owner_label: Optional[str] = Field(default=None, max_length=200)
    # Explicit null clears assignment; omission leaves it unchanged.
    assigned_caregiver_id: Optional[str] = Field(default=None, max_length=160)
    deadline_at: Optional[datetime] = None
    deadline_source: Optional[str] = None
    deadline_timezone: Optional[str] = Field(default=None, max_length=80)
    consequence_of_delay: Optional[str] = None
    missing_information: Optional[list[str]] = None
    options: Optional[list[str]] = None
    deferred_reason: Optional[str] = Field(default=None, max_length=4000)
    review_at: Optional[datetime] = None
    status: Optional[str] = None
    # Required for caregiver decisions that change a saved follow-up's lifecycle.
    # This is an optimistic-concurrency check against the version the caregiver saw.
    expected_version: Optional[int] = Field(default=None, ge=1)
    reason: Optional[str] = Field(default=None, max_length=4000)
    evidence: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    idempotency_key: Optional[str] = Field(default=None, max_length=160)

    @field_validator("deadline_source")
    @classmethod
    def valid_deadline_source(cls, value):
        if value is not None and value not in {"explicit_user", "recorded_commitment"}:
            raise ValueError("deadline_source must be an explicit caregiver source")
        return value


class EvidenceAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=12000)
    evidence: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    expected_version: Optional[int] = Field(default=None, ge=1)
    idempotency_key: Optional[str] = Field(default=None, max_length=160)
    verification_rule: Optional[str] = Field(default=None, max_length=4000)
    response_outcome: Optional[str] = Field(default=None, max_length=40)

    @field_validator("response_outcome")
    @classmethod
    def valid_response_outcome(cls, value):
        if value is not None and value not in {"response_received", "callback_promised"}:
            raise ValueError("response_outcome must identify a received response or a promised callback")
        return value


class LoopDelegate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    to_caregiver_id: str = Field(min_length=1, max_length=160)
    reason: str = Field(min_length=1, max_length=2000)
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=1, max_length=160)


class DependencyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prerequisite_id: str
    mandatory: bool = True


def _utc(value):
    if value is None:
        return None
    if value.tzinfo is None:
        raise HTTPException(status_code=422, detail="Timestamps must include a timezone")
    return value.astimezone(timezone.utc)


def _require_expected_version(loop: OpenLoopRecord, expected_version: int | None) -> None:
    """Reject lifecycle decisions made against a stale or missing suggestion version."""
    if expected_version is None:
        raise HTTPException(
            status_code=409,
            detail="A saved version is required before changing this follow-up. Refresh and review it first.",
        )
    if expected_version != loop.version:
        raise HTTPException(
            status_code=409,
            detail="This follow-up changed after it was shown. Refresh and review the latest details.",
        )




def _validate_source_evidence_references(db: Session, person_id: str, evidence: list[dict[str, Any]], *, required: bool = False) -> set[str]:
    """Validate cited evidence IDs against the authenticated person's persisted evidence.

    Descriptive report payloads may be recorded without a source ID, but they
    cannot verify an outcome or reconcile a contradiction.
    """
    from app.models.care import Evidence

    evidence_ids: set[str] = set()
    for item in evidence:
        if not isinstance(item, dict):
            raise HTTPException(status_code=422, detail="Evidence entries must be structured objects")
        if "evidence_id" not in item:
            continue
        raw_id = item.get("evidence_id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise HTTPException(status_code=422, detail="evidence_id must be a non-empty persisted evidence identifier")
        evidence_ids.add(raw_id.strip())

    if required and not evidence_ids:
        raise HTTPException(
            status_code=422,
            detail="Verification requires at least one persisted source evidence ID from this care record; descriptive labels are not source evidence",
        )
    if evidence_ids:
        found = {
            str(row.id)
            for row in db.query(Evidence.id).filter(
                Evidence.person_id == str(person_id),
                Evidence.id.in_(sorted(evidence_ids)),
            ).all()
        }
        if found != evidence_ids:
            raise HTTPException(status_code=404, detail="Referenced source evidence was not found in this care record")
    return evidence_ids


def _validate_source_record_reference(
    db: Session,
    person_id: str,
    source_type: str | None,
    source_id: str | None,
) -> None:
    """Reject persisted change references outside the authenticated care record."""
    if not source_type or str(source_type).strip().casefold() != "persisted_change":
        return
    if not source_id or not str(source_id).strip():
        raise HTTPException(status_code=422, detail="A persisted care change link requires a source identifier")
    from app.models.change import Change

    exists = db.query(Change.id).filter(
        Change.id == str(source_id).strip(),
        Change.person_id == str(person_id),
        Change.is_active.is_(True),
        Change.superseded_by_change_id.is_(None),
    ).first()
    if exists is None:
        raise HTTPException(status_code=404, detail="Referenced care change was not found in this care record")


def _scope(request: Request, db: Session) -> tuple[str, str]:
    token = require_request_session_token(request)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    session = db.query(AnonymousSession).filter(
        AnonymousSession.token_hash == digest,
        AnonymousSession.revoked_at.is_(None),
        AnonymousSession.expires_at > datetime.now(timezone.utc),
    ).first()
    if session is None:
        raise HTTPException(status_code=401, detail="Session is invalid or expired")
    return str(session.person_id), str(session.caregiver_id)


def _validate_assigned_caregiver(db: Session, person_id: str, caregiver_id: str | None) -> None:
    """Require an explicit assignment to an active full-record member."""
    if caregiver_id is None:
        return
    grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == str(person_id),
        CaregiverAccessGrant.caregiver_id == str(caregiver_id),
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
        CaregiverAccessGrant.access_scope == "full_record",
    ).first()
    if grant is None:
        raise HTTPException(status_code=404, detail="The selected caregiver is not an active member of this care record")
    if not evaluate_caregiver_grant(grant, "view_lcr").allowed:
        raise HTTPException(status_code=409, detail="The selected caregiver cannot view this care record")
    if not evaluate_caregiver_grant(grant, "manage_responsibilities").allowed:
        raise HTTPException(status_code=409, detail="The selected caregiver does not have permission to own care responsibilities")


def _healthcare_source_evidence_ids(loop: OpenLoopRecord) -> list[str]:
    ids: list[str] = []
    for item in loop.evidence or []:
        if not isinstance(item, dict):
            continue
        raw_ids = item.get("evidence_ids")
        if isinstance(raw_ids, list):
            ids.extend(str(value) for value in raw_ids if value)
        assessment = item.get("clarification_assessment")
        if isinstance(assessment, dict):
            assessment_ids = assessment.get("evidence_ids")
            if isinstance(assessment_ids, list):
                ids.extend(str(value) for value in assessment_ids if value)
    return list(dict.fromkeys(ids))


def _healthcare_source_evidence_states(
    db: Session, person_id: str, loops: list[OpenLoopRecord],
) -> dict[str, dict[str, Any]]:
    """Batch-check source lifecycle and adverse reviews for healthcare follow-ups."""
    eligible = [
        loop for loop in loops
        if loop.source_type == "appointment_workspace_follow_up"
    ]
    ids_by_loop = {loop.id: _healthcare_source_evidence_ids(loop) for loop in eligible}
    all_ids = sorted({value for values in ids_by_loop.values() for value in values})
    by_id: dict[str, Any] = {}
    review_blocked_ids: set[str] = set()
    if all_ids:
        rows = db.query(Evidence.id, Evidence.evidence_status).filter(
            Evidence.person_id == str(person_id),
            Evidence.id.in_(all_ids),
        ).all()
        by_id = {str(row[0]): row[1] for row in rows}
        review_rows = db.query(EvidenceReviewRecord).filter(
            EvidenceReviewRecord.person_id == str(person_id),
            EvidenceReviewRecord.evidence_id.in_(all_ids),
            EvidenceReviewRecord.review_type.in_(("quality", "reliability")),
        ).all()
        review_blocked_ids = blocked_by_latest_source_reviews(review_rows, all_ids)

    result: dict[str, dict[str, Any]] = {}
    for loop in eligible:
        evidence_ids = ids_by_loop[loop.id]
        if not evidence_ids:
            result[loop.id] = {
                "linked_evidence": [],
                "source_review_state": "no_linked_source",
                "requires_source_review": False,
            }
            continue
        linked = []
        requires_review = False
        for evidence_id in evidence_ids:
            if evidence_id not in by_id:
                state = "missing_or_not_accessible"
                requires_review = True
            else:
                raw_status = by_id[evidence_id]
                status = str(getattr(raw_status, "value", raw_status) or "active").casefold()
                if status in RETIRED_EVIDENCE_STATUSES:
                    state = "retired_or_withdrawn"
                    requires_review = True
                elif evidence_id in review_blocked_ids:
                    state = "review_blocked"
                    requires_review = True
                else:
                    state = status
            linked.append({"evidence_id": evidence_id, "state": state})
        result[loop.id] = {
            "linked_evidence": linked,
            "source_review_state": "review_required" if requires_review else "linked_sources_current",
            "requires_source_review": requires_review,
        }
    return result


def _healthcare_source_evidence_state(db: Session, person_id: str, loop: OpenLoopRecord) -> dict[str, Any]:
    """Detail-view wrapper around the batch source-review projection."""
    return _healthcare_source_evidence_states(db, person_id, [loop]).get(loop.id, {})


def _snapshot(loop):
    now = datetime.now(timezone.utc)
    def iso(value):
        return value.isoformat() if value is not None else None
    deadline = (loop.deadline_at.replace(tzinfo=timezone.utc) if loop.deadline_at and loop.deadline_at.tzinfo is None else _utc(loop.deadline_at) if loop.deadline_at else None)
    deps = getattr(loop, "_mandatory_blockers", [])
    return {
        "id": loop.id, "person_id": loop.person_id, "caregiver_id": loop.caregiver_id, "assigned_caregiver_id": loop.assigned_caregiver_id,
        "loop_type": loop.loop_type, "title": loop.title, "description": loop.description,
        "status": loop.status, "dependency_blocked": bool(loop.dependency_blocked), "dependency_review_required": bool(loop.dependency_review_required), "outcome_status": loop.outcome_status,
        "owner_role": loop.owner_role, "owner_label": loop.owner_label,
        "source_type": loop.source_type, "source_id": loop.source_id,
        "appointment_id": next((
            item.get("appointment_id") for item in (loop.evidence or [])
            if isinstance(item, dict) and item.get("appointment_id")
        ), None),
        "appointment_workspace_id": next((
            item.get("record_id") for item in (loop.evidence or [])
            if isinstance(item, dict) and item.get("record_type") == "appointment_workspace"
        ), None),
        "evidence": loop.evidence or [], "uncertainty": loop.uncertainty,
        "missing_information": loop.missing_information or [], "options": loop.options or [],
        "request_text": loop.request_text, "recipient_label": loop.recipient_label,
        "requested_at": iso(loop.requested_at), "last_contact_at": iso(loop.last_contact_at),
        "response_evidence": loop.response_evidence or [], "action_evidence": loop.action_evidence or [],
        "outcome_evidence": loop.outcome_evidence or [], "verification_rule": loop.verification_rule,
        "deadline_at": iso(deadline), "deadline_source": loop.deadline_source,
        "deadline_timezone": loop.deadline_timezone, "overdue": bool(deadline and deadline <= now and loop.status not in TERMINAL_STATES),
        "priority": loop.priority, "priority_reasons": loop.priority_reasons or [],
        "deferred_reason": loop.deferred_reason, "review_at": iso(loop.review_at),
        "closure_evidence": loop.closure_evidence or [], "closure_result": loop.closure_result,
        "closure_actor": loop.closure_actor, "closed_at": iso(loop.closed_at),
        "cancellation_reason": loop.cancellation_reason, "recurrence_of_id": loop.recurrence_of_id,
        "blocking_prerequisites": deps, "created_at": iso(loop.created_at), "updated_at": iso(loop.updated_at),
        "version": loop.version,
    }


def _audit(
    db, loop, event_type, before, evidence=None, key=None, actor="session_caregiver",
    event_context: dict[str, Any] | None = None,
):
    if key:
        existing = db.query(OpenLoopEvent).filter(
            OpenLoopEvent.person_id == loop.person_id,
            OpenLoopEvent.idempotency_key == key,
        ).first()
        if existing:
            # A reused key must abort the surrounding transaction. Returning
            # silently here allowed a retried request to commit a second state
            # mutation without a corresponding audit event.
            raise HTTPException(
                status_code=409,
                detail="Idempotency key has already been used for this care record",
            )
    # Persist explicit block ownership in every subsequent event. The
    # dependency_blocked column is authoritative; event context is its audit
    # explanation, not a heuristic used to reconstruct ownership.
    if event_context is None and loop.status == "blocked" and loop.dependency_blocked:
        event_context = {
            "coordination_dependency_managed": True,
            "ownership_carried_forward_by": event_type,
        }
    after_state = _snapshot(loop)
    if event_context:
        after_state["event_context"] = event_context
    db.add(OpenLoopEvent(
        loop_id=loop.id, person_id=loop.person_id, caregiver_id=loop.caregiver_id,
        event_type=event_type, before_state=before, after_state=after_state,
        evidence=evidence or [], idempotency_key=key, actor=actor,
    ))
    return None


def _get_scoped(db, person_id, caregiver_id, loop_id, *, for_update=False):
    # Open Loops are shared care-record history. The route enforces view_lcr
    # for reads and manage_responsibilities for mutations; ownership is not a
    # visibility boundary between authorised caregivers.
    query = db.query(OpenLoopRecord).filter(
        OpenLoopRecord.id == loop_id,
        OpenLoopRecord.person_id == person_id,
    )
    # Mutations must serialize on the parent row before reading JSON-backed
    # evidence arrays. PostgreSQL's row lock makes concurrent append operations
    # reload the latest committed record instead of overwriting one another.
    if for_update and db.bind is not None and db.bind.dialect.name == "postgresql":
        query = query.with_for_update().populate_existing()
    loop = query.first()
    if loop is None:
        raise HTTPException(status_code=404, detail="Open loop not found")
    return loop


def _get_person_scoped(db: Session, person_id: str, loop_id: str, *, for_update: bool = False):
    """Internal graph lookup after the route has authorized the actor for this person."""
    query = db.query(OpenLoopRecord).filter(
        OpenLoopRecord.id == loop_id,
        OpenLoopRecord.person_id == person_id,
    )
    if for_update and db.bind is not None and db.bind.dialect.name == "postgresql":
        query = query.with_for_update().populate_existing()
    loop = query.first()
    if loop is None:
        raise HTTPException(status_code=409, detail="A linked care matter is no longer available")
    return loop


def _reassess(db, loop, *, now: datetime | None = None):
    reasons = []
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    deadline = loop.deadline_at
    if deadline and deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    if deadline and deadline <= now and loop.status not in TERMINAL_STATES:
        reasons.append("Persisted deadline has passed")
    elif (
        deadline
        and now < deadline <= now + timedelta(hours=24)
        and loop.status not in TERMINAL_STATES
    ):
        # A deadline is an explicit operational commitment, not a clinical
        # urgency signal. Surface it in the existing Open Loop projection.
        reasons.append("Explicit follow-up deadline is within 24 hours")
    if loop.loop_type == "contradiction" and loop.status not in TERMINAL_STATES:
        reasons.append("Competing claims remain unresolved")
    if loop.missing_information:
        reasons.append("Required information is still missing")
    if loop.status == "blocked":
        reasons.append("Another care step needs to be completed first")
    if loop.dependency_review_required:
        reasons.append("A care step this depended on changed; check whether this is still complete")
    if loop.consequence_of_delay == "critical" and loop.status not in TERMINAL_STATES:
        reasons.append("Critical consequence of delay was explicitly recorded")
    if loop.status == "review_abandoned":
        reasons.append("Inactive item requires human review; this is not closure")
    if reasons and (
        "Persisted deadline has passed" in reasons
        or "Explicit follow-up deadline is within 24 hours" in reasons
        or loop.consequence_of_delay == "critical"
    ):
        loop.priority = "high"
    elif reasons:
        loop.priority = "normal"
    else:
        loop.priority = "low" if loop.status in TERMINAL_STATES else "normal"
    loop.priority_reasons = reasons
    loop.updated_at = now
    # SQLAlchemy column defaults are applied at INSERT/flush time, so a new
    # transient ORM object can still have version=None during its first pass.
    # Initialize the first persisted version deterministically.
    loop.version = (loop.version or 0) + 1
    return reasons



def _lock_dependency_graph(db: Session, person_id: str) -> None:
    """Serialize dependency-graph mutations for one care record on PostgreSQL.

    Locking only the two loop rows is insufficient: concurrent requests can
    each observe an acyclic graph and insert opposite edges. A person-scoped
    transaction advisory lock serializes cycle validation and graph transitions.
    """
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": f"open-loop-dependency-graph:{person_id}"},
        )


def _last_dependency_engine_transition(db: Session, loop: OpenLoopRecord) -> bool:
    """Read the explicit owner of a blocked state, never infer it from event order."""
    return bool(getattr(loop, "dependency_blocked", False))


def _reconcile_dependency_descendants(
    db: Session, person_id: str, caregiver_id: str, root_loop_id: str,
) -> dict[str, int]:
    """Recompute dependency-owned blocking through the complete downstream graph.

    Never closes work or clears a block created for another reason. Mandatory
    prerequisites count as satisfied only when explicitly closed; cancellation,
    reported completion, and missing records do not satisfy them.
    The caller owns the transaction and must hold the person graph lock.
    """
    frontier = [str(root_loop_id)]
    visited = {str(root_loop_id)}
    blocked = unblocked = examined = 0
    while frontier:
        prerequisite_id = frontier.pop(0)
        edges = db.query(OpenLoopDependency).filter(
            OpenLoopDependency.person_id == str(person_id),
            OpenLoopDependency.prerequisite_id == prerequisite_id,
            OpenLoopDependency.removed_at.is_(None),
        ).order_by(OpenLoopDependency.dependent_id.asc()).all()
        for edge in edges:
            dependent_id = str(edge.dependent_id)
            if dependent_id in visited:
                continue
            visited.add(dependent_id)
            frontier.append(dependent_id)
            dependent = _get_person_scoped(db, person_id, dependent_id, for_update=True)
            examined += 1
            if dependent.status == "cancelled":
                continue
            mandatory_edges = db.query(OpenLoopDependency).filter(
                OpenLoopDependency.person_id == str(person_id),
                OpenLoopDependency.dependent_id == dependent.id,
                OpenLoopDependency.removed_at.is_(None),
                OpenLoopDependency.mandatory.is_(True),
            ).all()
            unresolved = False
            for mandatory_edge in mandatory_edges:
                prerequisite = _get_person_scoped(db, person_id, mandatory_edge.prerequisite_id)
                if prerequisite.status != "closed" or prerequisite.dependency_review_required:
                    unresolved = True
                    break
            if dependent.status == "closed":
                if unresolved and not dependent.dependency_review_required:
                    before_closed = _snapshot(dependent)
                    dependent.dependency_review_required = True
                    _reassess(db, dependent)
                    _audit(
                        db, dependent, "dependency_review_required", before_closed,
                        [{"reason": "A mandatory prerequisite was reopened or requires review"}],
                        event_context={
                            "dependency_review_required": True,
                            "root_loop_id": str(root_loop_id),
                        },
                    )
                # A completed item remains historical. It is not silently
                # reopened, but it cannot satisfy downstream dependencies until
                # a caregiver explicitly reviews its completion.
                continue
            if dependent.status in TERMINAL_STATES:
                continue
            before = None
            event_type = None
            event_evidence = []
            if unresolved and dependent.status == "open":
                before = _snapshot(dependent)
                dependent.status = "blocked"
                dependent.dependency_blocked = True
                event_type = "dependency_blocked"
                event_evidence = [{"reason": "A mandatory prerequisite is not verified closed"}]
                blocked += 1
            elif (
                not unresolved
                and dependent.status == "blocked"
                and _last_dependency_engine_transition(db, dependent)
                and not dependent.missing_information
                and dependent.loop_type != "contradiction"
            ):
                before = _snapshot(dependent)
                dependent.status = "open"
                dependent.dependency_blocked = False
                event_type = "dependency_unblocked"
                event_evidence = [{"reason": "All mandatory prerequisites are verified closed"}]
                unblocked += 1
            if event_type is not None:
                _reassess(db, dependent)
                _audit(
                    db, dependent, event_type, before, event_evidence,
                    event_context={
                        "coordination_dependency_managed": True,
                        "root_loop_id": str(root_loop_id),
                        "evaluated_prerequisite_id": prerequisite_id,
                    },
                )
    return {"examined": examined, "blocked": blocked, "unblocked": unblocked}


def _event_payload_matches(event, event_type: str, payload: BaseModel) -> bool:
    """Compare a retry with the exact mutation represented by its audit event."""
    after = event.after_state if isinstance(event.after_state, dict) else {}
    saved_evidence = event.evidence if isinstance(event.evidence, list) else []

    if isinstance(payload, LoopUpdate):
        changes = payload.model_dump(exclude_unset=True)
        changes.pop("idempotency_key", None)
        evidence = changes.pop("evidence", []) or []
        reason = changes.pop("reason", None)
        requested_status = changes.pop("status", None)
        expected_evidence = [*evidence]
        if reason:
            expected_evidence.append({"kind": "human_reason", "text": reason})
        if saved_evidence != expected_evidence:
            return False
        if requested_status is not None and after.get("status") != requested_status:
            return False
        if requested_status == "deferred" and reason:
            changes["deferred_reason"] = reason
        for field, value in changes.items():
            if field in {"deadline_at", "review_at"}:
                value = _utc(value).isoformat() if value is not None else None
            if after.get(field) != value:
                return False
        return True

    if not isinstance(payload, EvidenceAction):
        return False
    evidence = payload.evidence or []
    if event_type == "dependency_review_confirmed":
        saved = saved_evidence[-1] if saved_evidence else None
        return bool(
            saved
            and saved.get("kind") == "human_dependency_review"
            and saved.get("text") == payload.text
            and saved.get("evidence", []) == evidence
            and after.get("dependency_review_required") is False
        )
    if saved_evidence != evidence:
        return False

    if event_type == "response_recorded":
        records = after.get("response_evidence") or []
        saved = records[-1] if records else None
        return bool(
            saved
            and saved.get("text") == payload.text
            and saved.get("evidence", []) == evidence
            and saved.get("response_outcome") == (payload.response_outcome or "response_received")
        )
    if event_type == "action_recorded":
        records = after.get("action_evidence") or []
        saved = records[-1] if records else None
        return bool(saved and saved.get("text") == payload.text and saved.get("evidence", []) == evidence)
    if event_type == "contradiction_reconciled":
        records = after.get("outcome_evidence") or []
        saved = records[-1] if records else None
        return bool(saved and saved.get("kind") == "explicit_reconciliation"
                    and saved.get("decision") == payload.text and saved.get("evidence", []) == evidence)
    if event_type in {"outcome_reported", "outcome_attested", "outcome_corroborated"}:
        records = after.get("outcome_evidence") or []
        saved = records[-1] if records else None
        if not saved or saved.get("text") != payload.text or saved.get("evidence", []) != evidence:
            return False
        if event_type in {"outcome_attested", "outcome_corroborated"}:
            event_context = after.get("event_context")
            if isinstance(event_context, dict) and "submitted_verification_rule" in event_context:
                if event_context.get("submitted_verification_rule") != payload.verification_rule:
                    return False
            expected_rule = (event.before_state or {}).get("verification_rule") or payload.verification_rule
            return saved.get("verification_rule") == expected_rule
        return True
    if event_type == "closure_verified":
        event_context = after.get("event_context")
        if not isinstance(event_context, dict) or "closure_note" not in event_context:
            # Older audit events did not retain the closure note. Preserve
            # replay compatibility for those records without guessing its value.
            return after.get("closure_evidence", []) == evidence
        return (
            after.get("closure_evidence", []) == evidence
            and event_context.get("closure_note") == payload.text
        )
    if event_type == "cancelled":
        return after.get("cancellation_reason") == payload.text
    if event_type == "reopened":
        records = after.get("closure_evidence") or []
        saved = records[-1] if records else None
        return bool(saved and saved.get("reopen_reason") == payload.text
                    and saved.get("evidence", []) == evidence)
    return False


def _replay_event(db: Session, person_id: str, caregiver_id: str, loop_id: str,
                  event_type: str, idempotency_key: Optional[str],
                  payload: Optional[BaseModel] = None):
    """Replay only an identical committed mutation; reject key reuse for changed content."""
    if not idempotency_key:
        return None
    event = db.query(OpenLoopEvent).filter(
        OpenLoopEvent.person_id == person_id,
        OpenLoopEvent.idempotency_key == idempotency_key,
    ).first()
    if event is None:
        return None
    if event.loop_id != loop_id or event.event_type != event_type:
        raise HTTPException(status_code=409, detail="Idempotency key was already used for a different Open Loop event")
    if payload is not None and not _event_payload_matches(event, event_type, payload):
        raise HTTPException(status_code=409, detail="Idempotency key was already used for a different Open Loop payload")
    return _snapshot(_get_scoped(db, person_id, caregiver_id, loop_id))


@router.post("", status_code=201)
def create_loop(payload: LoopCreate, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_responsibilities")
    _validate_source_evidence_references(db, person_id, payload.evidence)
    _validate_source_record_reference(db, person_id, payload.source_type, payload.source_id)
    _validate_assigned_caregiver(db, person_id, payload.assigned_caregiver_id)
    if payload.assigned_caregiver_id and str(payload.assigned_caregiver_id) != str(caregiver_id):
        raise HTTPException(
            status_code=422,
            detail="A different caregiver must explicitly accept ownership. Create the follow-up unassigned, then send an assignment request.",
        )
    deadline = _utc(payload.deadline_at)
    if deadline and not payload.deadline_source:
        raise HTTPException(status_code=422, detail="A deadline requires an explicit source")
    if payload.deadline_source and not deadline:
        raise HTTPException(status_code=422, detail="A deadline source requires a deadline")
    if payload.loop_type == "deferred_decision" and not payload.deferred_reason:
        raise HTTPException(status_code=422, detail="A deferred decision requires its recorded reason")
    # Responsibility identity must preserve meaningful distinctions. Two
    # otherwise identical follow-ups with different explicit deadlines,
    # assigned caregivers, or ownership labels are not duplicates.
    canonical = json.dumps({
        "type": payload.loop_type,
        "title": payload.title.strip().casefold(),
        "description": payload.description.strip().casefold(),
        "source_type": payload.source_type,
        "deadline_at": deadline.isoformat() if deadline else None,
        "deadline_source": payload.deadline_source,
        "deadline_timezone": payload.deadline_timezone,
        "assigned_caregiver_id": payload.assigned_caregiver_id,
        "owner_role": payload.owner_role.strip().casefold() if payload.owner_role else None,
        "owner_label": payload.owner_label.strip().casefold() if payload.owner_label else None,
        "recipient_label": payload.recipient_label.strip().casefold() if payload.recipient_label else None,
        "request_text": payload.request_text.strip().casefold() if payload.request_text else None,
        "verification_rule": payload.verification_rule.strip().casefold() if payload.verification_rule else None,
        "options": payload.options,
        "missing_information": payload.missing_information,
        "uncertainty": payload.uncertainty,
        "consequence_of_delay": payload.consequence_of_delay,
    }, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    fingerprint = hashlib.sha256(canonical.encode()).hexdigest()
    request_payload = payload.model_dump(mode="json", exclude={"idempotency_key"})
    request_payload["title"] = payload.title.strip()
    request_payload["description"] = payload.description.strip()
    for time_field in ("deadline_at", "review_at"):
        normalized_time = _utc(getattr(payload, time_field))
        request_payload[time_field] = normalized_time.isoformat() if normalized_time else None
    request_canonical = json.dumps(
        request_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    )
    request_fingerprint = hashlib.sha256(request_canonical.encode("utf-8")).hexdigest()

    def assert_same_create_request(occurrence: OpenLoopOccurrence) -> None:
        if occurrence.source_fingerprint != fingerprint:
            raise HTTPException(
                status_code=409,
                detail="Idempotency key was already used for a different Open Loop payload",
            )
        saved_event = db.query(OpenLoopEvent).filter(
            OpenLoopEvent.person_id == person_id,
            OpenLoopEvent.idempotency_key == payload.idempotency_key,
        ).first()
        saved_context = (
            saved_event.after_state.get("event_context", {})
            if saved_event is not None and isinstance(saved_event.after_state, dict)
            else {}
        )
        saved_request_fingerprint = (
            saved_context.get("request_fingerprint")
            if isinstance(saved_context, dict) else None
        )
        # Older occurrences predate the complete request fingerprint. Keep
        # their legacy core-payload comparison for backward compatibility;
        # every new occurrence stores and checks the complete normalized body.
        if saved_request_fingerprint is not None and saved_request_fingerprint != request_fingerprint:
            raise HTTPException(
                status_code=409,
                detail="Idempotency key was already used for a different Open Loop payload",
            )

    request_event_context = (
        {"request_fingerprint": request_fingerprint}
        if payload.idempotency_key else None
    )
    if payload.idempotency_key:
        replay = db.query(OpenLoopOccurrence).filter(
            OpenLoopOccurrence.person_id == person_id,
            OpenLoopOccurrence.idempotency_key == payload.idempotency_key,
        ).first()
        if replay:
            assert_same_create_request(replay)
            return _snapshot(_get_scoped(db, person_id, caregiver_id, replay.loop_id))
    if payload.source_id:
        replay = db.query(OpenLoopOccurrence).join(
            OpenLoopRecord, OpenLoopOccurrence.loop_id == OpenLoopRecord.id
        ).filter(
            OpenLoopOccurrence.person_id == person_id,
            OpenLoopOccurrence.source_type == payload.source_type,
            OpenLoopOccurrence.source_id == payload.source_id,
            OpenLoopOccurrence.source_fingerprint == fingerprint,
            OpenLoopRecord.loop_type == payload.loop_type,
        ).first()
        if replay:
            existing_loop = _get_scoped(db, person_id, caregiver_id, replay.loop_id, for_update=True)
            existing_occurrence_evidence = list(replay.evidence or [])
            new_occurrence_evidence = [
                item for item in payload.evidence
                if item not in existing_occurrence_evidence
            ]
            if new_occurrence_evidence:
                before = _snapshot(existing_loop)
                replay.evidence = [*existing_occurrence_evidence, *new_occurrence_evidence]
                current_loop_evidence = list(existing_loop.evidence or [])
                existing_loop.evidence = [
                    *current_loop_evidence,
                    *[item for item in new_occurrence_evidence if item not in current_loop_evidence],
                ]
                existing_loop.updated_at = datetime.now(timezone.utc)
                existing_loop.version = int(existing_loop.version or 0) + 1
                _audit(
                    db, existing_loop, "source_evidence_updated", before,
                    new_occurrence_evidence, payload.idempotency_key,
                    event_context={"source_type": payload.source_type, "source_id": payload.source_id},
                )
                db.commit()
                db.refresh(existing_loop)
                return {
                    **_snapshot(existing_loop),
                    "recurrence_detected": True,
                    "occurrence_id": replay.id,
                    "evidence_updated": True,
                }
            return {
                **_snapshot(existing_loop),
                "recurrence_detected": True,
                "occurrence_id": replay.id,
                "evidence_updated": False,
            }
    recurrence = db.query(OpenLoopRecord).filter(
        # A repeated care matter is deduplicated across the whole shared care
        # record, not separately for each caregiver who reports it.
        OpenLoopRecord.person_id == person_id,
        OpenLoopRecord.loop_type == payload.loop_type,
        OpenLoopRecord.source_fingerprint == fingerprint,
        OpenLoopRecord.status.notin_(TERMINAL_STATES),
    ).order_by(OpenLoopRecord.created_at.asc()).first()
    if recurrence:
        occurrence = OpenLoopOccurrence(
            loop_id=recurrence.id, person_id=person_id, caregiver_id=caregiver_id,
            source_type=payload.source_type, source_id=payload.source_id,
            source_fingerprint=fingerprint, evidence=payload.evidence,
            idempotency_key=payload.idempotency_key,
        )
        db.add(occurrence)
        before = _snapshot(recurrence)
        _audit(
            db, recurrence, "recurrence_linked", before, payload.evidence,
            payload.idempotency_key, event_context=request_event_context,
        )
        db.commit()
        return {**_snapshot(recurrence), "recurrence_detected": True, "occurrence_id": occurrence.id}
    loop = OpenLoopRecord(
        person_id=person_id, caregiver_id=caregiver_id,
        assigned_caregiver_id=payload.assigned_caregiver_id, loop_type=payload.loop_type,
        title=payload.title.strip(), description=payload.description.strip(), evidence=payload.evidence,
        uncertainty=payload.uncertainty, source_type=payload.source_type, source_id=payload.source_id,
        source_fingerprint=fingerprint, owner_role=payload.owner_role, owner_label=payload.owner_label,
        deadline_at=deadline, deadline_source=payload.deadline_source, deadline_timezone=payload.deadline_timezone,
        consequence_of_delay=payload.consequence_of_delay, missing_information=payload.missing_information,
        options=payload.options, request_text=payload.request_text, recipient_label=payload.recipient_label,
        verification_rule=payload.verification_rule, deferred_reason=payload.deferred_reason,
        review_at=_utc(payload.review_at), status="deferred" if payload.loop_type == "deferred_decision" else "open",
    )
    if payload.loop_type == "awaiting_response":
        loop.requested_at = datetime.now(timezone.utc)
        loop.status = "waiting"
    _reassess(db, loop)
    db.add(loop)
    db.flush()
    # Every explicitly accepted responsibility receives a non-clinical,
    # evidence-aware continuity contract. Source-specific workflows may replace
    # this untouched default with their own documented outcome requirements.
    seed_task_context_contract(
        db,
        loop=loop,
        caregiver_id=caregiver_id,
        context_refs=open_loop_context_refs(
            source_type=payload.source_type,
            source_id=payload.source_id,
            evidence=payload.evidence,
        ),
        context_note=(
            "The original caregiver description remains attached to this responsibility. "
            "Review it alongside the linked Living Care Record sources. "
            "No cause, clinical target or completed outcome is inferred."
        ),
        expectations=[{
            "id": "caregiver-follow-through",
            "outcome": "The caregiver's chosen next step, response, or reason for not proceeding is recorded.",
            "acceptance_criteria": [
                "The action taken, response received, or reason no action was taken is saved in the Living Care Record with its source.",
                "Anything still unresolved remains visible to the next caregiver rather than being treated as complete.",
            ],
            "system_default": True,
        }],
        change_reason="Initial continuity contract created with the caregiver's explicit responsibility.",
    )
    occurrence = OpenLoopOccurrence(
        loop_id=loop.id, person_id=person_id, caregiver_id=caregiver_id,
        source_type=payload.source_type, source_id=payload.source_id,
        source_fingerprint=fingerprint, evidence=payload.evidence,
        idempotency_key=payload.idempotency_key,
    )
    db.add(occurrence)
    try:
        _audit(
            db, loop, "created", None, payload.evidence,
            payload.idempotency_key, event_context=request_event_context,
        )
    except HTTPException as exc:
        # A concurrent identical create can pass the first occurrence lookup,
        # then observe the winning request's audit row before its own commit.
        # _audit correctly refuses a duplicate audit mutation; recover the
        # already committed occurrence instead of leaking a false 409.
        db.rollback()
        if (
            payload.idempotency_key
            and exc.status_code == 409
            and exc.detail == "Idempotency key has already been used for this care record"
        ):
            replay = db.query(OpenLoopOccurrence).filter(
                OpenLoopOccurrence.person_id == person_id,
                OpenLoopOccurrence.idempotency_key == payload.idempotency_key,
            ).first()
            if replay is not None:
                assert_same_create_request(replay)
                existing = _get_scoped(db, person_id, caregiver_id, replay.loop_id)
                return {
                    **_snapshot(existing),
                    "recurrence_detected": True,
                    "occurrence_id": replay.id,
                }
        raise
    try:
        db.commit()
    except IntegrityError:
        # Concurrent retries can both pass the initial lookup. The unique
        # occurrence constraint is the database arbiter; after rollback, return
        # the already committed record for the same idempotency/source key.
        db.rollback()
        replay_query = db.query(OpenLoopOccurrence).filter(
            OpenLoopOccurrence.person_id == person_id,
        )
        if payload.idempotency_key:
            replay_query = replay_query.filter(
                OpenLoopOccurrence.idempotency_key == payload.idempotency_key,
            )
        elif payload.source_id:
            replay_query = replay_query.filter(
                OpenLoopOccurrence.source_type == payload.source_type,
                OpenLoopOccurrence.source_id == payload.source_id,
            )
        else:
            raise HTTPException(status_code=409, detail="Open Loop creation conflicted with a concurrent write")
        replay = replay_query.first()
        if replay is None:
            raise HTTPException(status_code=409, detail="Open Loop creation conflicted with a concurrent write")
        if payload.idempotency_key:
            assert_same_create_request(replay)
        existing = _get_scoped(db, person_id, caregiver_id, replay.loop_id)
        return {**_snapshot(existing), "recurrence_detected": True, "occurrence_id": replay.id}
    db.refresh(loop)
    return {**_snapshot(loop), "recurrence_detected": False, "occurrence_id": occurrence.id}


@router.get("")
def list_loops(request: Request, status: Optional[str] = None, loop_type: Optional[str] = None,
               priority: Optional[str] = None, overdue: Optional[bool] = None,
               sort: Optional[str] = Query(default=None, pattern="^(attention|created)$"),
               limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0),
               db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    # Every caregiver authorised to view this care record sees the same
    # outstanding-work list. Assignment controls responsibility, not whether
    # another authorised caregiver can understand the current care picture.
    query = db.query(OpenLoopRecord).filter(
        OpenLoopRecord.person_id == person_id,
    )
    if status:
        if status not in ALL_STATES:
            raise HTTPException(status_code=422, detail="Invalid status filter")
        # "Open" is the caregiver-facing unresolved view, not the literal
        # database state. Waiting, deferred, blocked and review-needed items
        # are still outstanding commitments and must not disappear from it.
        if status == "open":
            query = query.filter(or_(
                OpenLoopRecord.status.in_(OPEN_STATES),
                OpenLoopRecord.dependency_review_required.is_(True),
            ))
        else:
            query = query.filter(OpenLoopRecord.status == status)
    if loop_type:
        if loop_type not in LOOP_TYPES: raise HTTPException(status_code=422, detail="Invalid loop type filter")
        query = query.filter(OpenLoopRecord.loop_type == loop_type)
    if priority:
        query = query.filter(OpenLoopRecord.priority == priority)
    now = datetime.now(timezone.utc)
    if overdue is True:
        query = query.filter(
            OpenLoopRecord.deadline_at.is_not(None),
            OpenLoopRecord.deadline_at <= now,
            OpenLoopRecord.status.notin_(TERMINAL_STATES),
        )
    elif overdue is False:
        query = query.filter(
            or_(
                OpenLoopRecord.deadline_at.is_(None),
                OpenLoopRecord.deadline_at > now,
                OpenLoopRecord.status.in_(TERMINAL_STATES),
            )
        )
    total = query.count()
    # Offset pagination must not reorder existing rows when a caregiver
    # edits a deadline, status, or description between page requests. Creation
    # time and ID are immutable ordering keys; newly created rows append later.
    if sort == "attention":
        # This is an administrative ordering of persisted responsibilities,
        # not a clinical risk score. It uses only explicit deadlines/review
        # dates and the priority already stored on the open-loop record.
        overdue_order = case(
            (
                and_(
                    OpenLoopRecord.deadline_at.is_not(None),
                    OpenLoopRecord.deadline_at <= now,
                    OpenLoopRecord.status.notin_(TERMINAL_STATES),
                ),
                0,
            ),
            else_=1,
        )
        priority_order = case(
            (OpenLoopRecord.priority == "critical", 0),
            (OpenLoopRecord.priority == "high", 1),
            (OpenLoopRecord.priority == "normal", 2),
            (OpenLoopRecord.priority == "low", 3),
            else_=4,
        )
        rows = query.order_by(
            overdue_order.asc(),
            OpenLoopRecord.deadline_at.asc().nullslast(),
            OpenLoopRecord.review_at.asc().nullslast(),
            priority_order.asc(),
            OpenLoopRecord.created_at.asc(),
            OpenLoopRecord.id.asc(),
        ).offset(offset).limit(limit).all()
    else:
        # Stable default history ordering: editing a deadline or status must
        # not reorder offset-paginated history between page requests.
        rows = query.order_by(
            OpenLoopRecord.created_at.asc(),
            OpenLoopRecord.id.asc(),
        ).offset(offset).limit(limit).all()
    items = []
    source_review_by_loop = _healthcare_source_evidence_states(db, person_id, rows)
    for loop in rows:
        deps = db.query(OpenLoopDependency).filter(
            OpenLoopDependency.dependent_id == loop.id, OpenLoopDependency.removed_at.is_(None),
            OpenLoopDependency.mandatory.is_(True)).all()
        blockers = []
        for dep in deps:
            prerequisite = db.query(OpenLoopRecord).filter(
                OpenLoopRecord.id == dep.prerequisite_id,
                OpenLoopRecord.person_id == person_id,
            ).first()
            if prerequisite and (prerequisite.status != "closed" or prerequisite.dependency_review_required):
                blockers.append({
                    "id": prerequisite.id, "title": prerequisite.title,
                    "status": prerequisite.status,
                    "dependency_review_required": bool(prerequisite.dependency_review_required),
                })
        loop._mandatory_blockers = blockers
        item = _snapshot(loop)
        item.update(source_review_by_loop.get(loop.id, {}))
        items.append(item)
    return {"items": items, "limit": limit, "offset": offset, "count": total}


def _related_record_version_is_stale(source_snapshot: dict | None, current_version: int | None) -> bool:
    """Fail closed when a linked responsibility version cannot be compared."""
    if not isinstance(source_snapshot, dict):
        return False
    expected_version = source_snapshot.get("related_record_version")
    if expected_version is None:
        return False
    try:
        return int(expected_version) != int(current_version or 1)
    except (TypeError, ValueError, OverflowError):
        return True


@router.get("/attention-queue")
def get_attention_queue(
    request: Request,
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=5000),
    db: Session = Depends(get_db),
):
    """Build a read-only daily projection from persisted care workflows.

    Responsibilities and review work are read from their authoritative
    records: Open Loops, Care Reminders, appointments, caregiver transfers,
    handoffs, and persisted daily-care/document extraction reviews. Accepted
    Companion proposals are counted as LCR assertions, not promoted into
    tasks. This endpoint never derives responsibility from generated
    summaries or notification delivery state.
    """
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")

    now = datetime.now(timezone.utc)
    caregiver_timezone = "UTC"
    timezone_configured = False
    caregiver_profile = db.query(Caregiver.timezone, Caregiver.timezone_configured).filter(
        Caregiver.id == caregiver_id,
        Caregiver.person_id == person_id,
    ).first()
    if caregiver_profile:
        timezone_configured = bool(caregiver_profile.timezone_configured)
        if timezone_configured and caregiver_profile.timezone:
            try:
                caregiver_timezone = str(caregiver_profile.timezone)
                display_zone = ZoneInfo(caregiver_timezone)
            except (ZoneInfoNotFoundError, ValueError):
                caregiver_timezone = "UTC"
                display_zone = timezone.utc
                timezone_configured = False
        else:
            display_zone = timezone.utc
    else:
        display_zone = timezone.utc
    now_local = now.astimezone(display_zone)
    soon_cutoff = now_local + timedelta(days=7)
    local_day_start = datetime.combine(now_local.date(), time.min, tzinfo=display_zone).astimezone(timezone.utc)
    local_day_end = datetime.combine(now_local.date() + timedelta(days=1), time.min, tzinfo=display_zone).astimezone(timezone.utc)
    candidate_count = offset + limit

    loop_due_for_sort = case(
        (OpenLoopRecord.status == "deferred", func.coalesce(OpenLoopRecord.review_at, OpenLoopRecord.deadline_at)),
        else_=OpenLoopRecord.deadline_at,
    )
    loop_state_order = case(
        (OpenLoopRecord.dependency_review_required.is_(True), 3),
        (OpenLoopRecord.dependency_blocked.is_(True), 6),
        (OpenLoopRecord.status == "waiting", 4),
        (OpenLoopRecord.status.in_(("review_abandoned", "pending_closure_verification")), 3),
        (and_(OpenLoopRecord.status == "blocked", func.json_array_length(OpenLoopRecord.missing_information) > 0), 5),
        (OpenLoopRecord.status == "blocked", 3),
        (and_(OpenLoopRecord.status == "deferred", loop_due_for_sort.is_not(None), loop_due_for_sort <= now), 0),
        (and_(OpenLoopRecord.status == "deferred", loop_due_for_sort >= local_day_start, loop_due_for_sort < local_day_end), 1),
        (and_(OpenLoopRecord.status == "deferred", loop_due_for_sort <= soon_cutoff), 2),
        (OpenLoopRecord.status == "deferred", 7),
        (and_(OpenLoopRecord.deadline_at.is_not(None), OpenLoopRecord.deadline_at <= now), 0),
        (and_(OpenLoopRecord.deadline_at >= local_day_start, OpenLoopRecord.deadline_at < local_day_end), 1),
        (OpenLoopRecord.deadline_at <= soon_cutoff, 2),
        else_=7,
    )
    priority_order = case(
        (OpenLoopRecord.priority == "critical", 0),
        (OpenLoopRecord.priority == "high", 1),
        (OpenLoopRecord.priority == "normal", 2),
        (OpenLoopRecord.priority == "low", 3),
        else_=4,
    )
    loop_query = db.query(OpenLoopRecord).filter(
        OpenLoopRecord.person_id == person_id,
        or_(
            OpenLoopRecord.status.in_(OPEN_STATES),
            OpenLoopRecord.dependency_review_required.is_(True),
        ),
    )
    reminder_query = db.query(CareReminder).filter(
        CareReminder.person_id == person_id,
        CareReminder.status == "open",
    )
    # A reminder created for a caregiver-approved registered action is a
    # notification schedule for the same Open Loop responsibility, not a
    # second responsibility. Link it by the exact persisted suggestion ID;
    # never deduplicate by matching titles or similar wording.
    active_loop_ids_for_linking = [str(row[0]) for row in loop_query.with_entities(OpenLoopRecord.id).all()]
    linked_suggestion_ids = ["open_loop_records:" + loop_id for loop_id in active_loop_ids_for_linking]
    linked_reminder_rows = (
        db.query(CareReminder, Action.suggestion_id).join(Action, Action.id == CareReminder.action_id).filter(
            CareReminder.person_id == person_id,
            CareReminder.status == "open",
            Action.person_id == person_id,
            Action.suggestion_id.in_(linked_suggestion_ids or ["__none__"]),
        ).all()
    )
    linked_reminders_by_loop_id = {}
    for linked_reminder, suggestion_id in linked_reminder_rows:
        prefix, separator, linked_loop_id = str(suggestion_id or "").partition(":")
        if prefix == "open_loop_records" and separator and linked_loop_id:
            linked_reminders_by_loop_id.setdefault(linked_loop_id, []).append(linked_reminder)
    linked_reminder_ids = [str(reminder.id) for reminder, _suggestion_id in linked_reminder_rows]
    queue_reminder_query = reminder_query.filter(~CareReminder.id.in_(linked_reminder_ids)) if linked_reminder_ids else reminder_query
    # Canonical appointments are included only while their persisted lifecycle
    # still says scheduled/upcoming/today/rescheduled. A completed or cancelled
    # appointment is never resurrected by this projection.
    appointment_query = db.query(Appointment).filter(
        Appointment.person_id == person_id,
        Appointment.status.in_(("scheduled", "upcoming", "today", "rescheduled", "date_unknown", "overdue")),
    )
    # Daily-care extraction is review work only while the latest persisted
    # analysis for a source event still has caregiver-reviewable candidates.
    # The event itself remains the source of truth; raw AI text is never an obligation.
    capture_analyses = db.query(CaptureAnalysis).filter(
        CaptureAnalysis.person_id == person_id,
    ).order_by(CaptureAnalysis.created_at.desc(), CaptureAnalysis.id.desc()).all()
    evidence_ids = sorted({
        str(row.source_evidence_id) for row in capture_analyses if row.source_evidence_id
    })
    event_ids = sorted({
        str(row.source_event_id) for row in capture_analyses if row.source_event_id
    })
    document_evidence_by_id = {
        str(row.id): row for row in db.query(Evidence).filter(
            Evidence.person_id == person_id,
            Evidence.id.in_(evidence_ids or ["__none__"]),
            document_evidence_predicate(Evidence),
            Evidence.evidence_status.is_(None) | ~Evidence.evidence_status.in_(RETIRED_EVIDENCE_STATUSES),
        ).all()
    }
    daily_events_by_id = {
        str(row.id): row for row in db.query(CareEvent).filter(
            CareEvent.person_id == person_id,
            CareEvent.id.in_(event_ids or ["__none__"]),
            CareEvent.event_type.in_((
                "structured_daily_capture", "quick_daily_checkin", "daily_care_entry",
            )),
            func.lower(CareEvent.status).notin_((
                "invalidated", "superseded", "unparsed_raw", "rejected",
                "withdrawn", "deleted_by_caregiver",
            )),
        ).all()
    }
    daily_care_analyses = []
    document_analyses = []
    seen_daily_events = set()
    seen_document_evidence = set()
    all_document_analysis_evidence_ids = {
        str(row[0]) for row in db.query(CaptureAnalysis.source_evidence_id).filter(
            CaptureAnalysis.person_id == person_id,
            CaptureAnalysis.source_evidence_id.is_not(None),
        ).distinct().all()
    }
    unprocessed_document_evidence = db.query(Evidence).join(
        EvidenceUpload,
        EvidenceUpload.evidence_id == Evidence.id,
    ).filter(
        Evidence.person_id == person_id,
        document_evidence_predicate(Evidence),
        Evidence.evidence_status.is_(None) | ~Evidence.evidence_status.in_(RETIRED_EVIDENCE_STATUSES),
        ~Evidence.id.in_(all_document_analysis_evidence_ids or ["__none__"]),
    ).order_by(Evidence.uploaded_at.desc(), Evidence.id.asc()).all()
    for analysis in capture_analyses:
        source_evidence = document_evidence_by_id.get(str(analysis.source_evidence_id or ""))
        if source_evidence is not None:
            source_key = str(analysis.source_evidence_id)
            if source_key in seen_document_evidence:
                continue
            seen_document_evidence.add(source_key)
            metadata = analysis.candidates if isinstance(analysis.candidates, dict) else {}
            intelligence = metadata.get("document_intelligence")
            if not isinstance(intelligence, dict):
                extraction_state = str(analysis.extraction_status or "unavailable")
                if extraction_state in {"pending", "queued", "processing", "running"}:
                    state = "in_progress"
                    why = "The saved document is still being processed. It is not yet available for caregiver review."
                    missing = []
                elif extraction_state == "available":
                    state = "awaiting_review"
                    why = "The original document is saved. Open the document workflow to inspect extraction and review status."
                    missing = []
                else:
                    state = "blocked_by_missing_information"
                    why = "Document extraction is incomplete or unavailable. Review the original document and retry or record the missing information."
                    missing = ["Readable, complete document extraction is not currently available."]
                document_analyses.append((analysis, 0, state, missing, why))
                continue

            if extraction_state in {"pending", "queued", "processing", "running"}:
                document_analyses.append((analysis, 0, "in_progress", [], "Document extraction is still processing; extracted observations are not yet ready for review."))
                continue
            if extraction_state not in {"available", "partial"}:
                document_analyses.append((analysis, 0, "blocked_by_missing_information", ["The latest document extraction has an unsupported processing state."], "Review the original document and retry extraction; no extracted facts are assumed."))
                continue
            observations = intelligence.get("observations")
            observations = observations if isinstance(observations, list) else []
            visible_indexes = intelligence.get("visible_candidate_indexes")
            if not isinstance(visible_indexes, list):
                visible_indexes = list(range(len(observations)))
            review_events = db.query(DocumentReviewEvent).filter(
                DocumentReviewEvent.person_id == person_id,
                DocumentReviewEvent.analysis_id == analysis.id,
            ).order_by(DocumentReviewEvent.candidate_index.asc(), DocumentReviewEvent.decision_version.asc()).all()
            latest_decisions = {}
            for review_event in review_events:
                latest_decisions[int(review_event.candidate_index)] = str(review_event.decision or "").casefold()
            pending_candidates = []
            for index in visible_indexes:
                if not isinstance(index, int) or index < 0 or index >= len(observations):
                    continue
                candidate = observations[index]
                if not isinstance(candidate, dict):
                    continue
                latest_decision = latest_decisions.get(index)
                if latest_decision in {"accept", "reject"}:
                    continue
                review_status = str(candidate.get("review_status") or "pending_review")
                if review_status == "deferred_by_caregiver":
                    deferred_until = candidate.get("deferred_until")
                    try:
                        deferred_at = datetime.fromisoformat(str(deferred_until).replace("Z", "+00:00"))
                        if deferred_at.tzinfo is None or deferred_at.utcoffset() is None:
                            deferred_at = deferred_at.replace(tzinfo=timezone.utc)
                    except (TypeError, ValueError):
                        deferred_at = now
                    if deferred_at.astimezone(timezone.utc) <= now:
                        pending_candidates.append((index, candidate))
                elif review_status in {"pending_review", "corrected_pending_approval"}:
                    pending_candidates.append((index, candidate))
            overflow = bool(intelligence.get("candidate_overflow"))
            unreadable_pages = intelligence.get("unreadable_page_numbers")
            unreadable_pages = unreadable_pages if isinstance(unreadable_pages, list) else []
            unprocessed_pages = intelligence.get("unprocessed_page_numbers")
            unprocessed_pages = unprocessed_pages if isinstance(unprocessed_pages, list) else []
            if unreadable_pages:
                state = "blocked_by_missing_information"
                missing = [f"Document pages could not be read: {', '.join(str(page) for page in unreadable_pages[:12])}."]
                why = "Some original document pages have no readable extracted text. Review those pages manually; no facts were inferred from them."
            elif pending_candidates or overflow:
                state = "awaiting_review"
                missing = []
                why = f"{len(pending_candidates)} visible extracted observation(s) await caregiver review." + (
                    " More source-backed observations will become available after this group is reviewed." if overflow else ""
                )
            elif unprocessed_pages:
                state = "in_progress"
                missing = []
                why = "Document extraction still has pages waiting to be processed."
            else:
                continue
            document_analyses.append((analysis, len(pending_candidates), state, missing, why))
            continue

        source_event = daily_events_by_id.get(str(analysis.source_event_id or ""))
        if source_event is None:
            continue
        source_key = str(analysis.source_event_id)
        if source_key in seen_daily_events:
            continue
        seen_daily_events.add(source_key)
        extraction_state = str(analysis.extraction_status or "unavailable")
        if extraction_state in {"queued", "processing"}:
            daily_care_analyses.append((
                analysis, source_event, [], "in_progress", [],
                "The saved care update is still being processed. Its extracted observations are not yet ready for review.",
            ))
            continue
        if extraction_state in {"partial", "failed", "unavailable"}:
            daily_care_analyses.append((
                analysis, source_event, [], "blocked_by_missing_information",
                ["The care update could not be fully processed."],
                "Review the original caregiver report. Incomplete extraction must not be treated as accepted care information.",
            ))
            continue
        if extraction_state != "available":
            daily_care_analyses.append((
                analysis, source_event, [], "blocked_by_missing_information",
                ["A recognised, reviewable extraction state is not available."],
                "The latest saved extraction has an unsupported processing state. Review the original caregiver report before relying on any extracted information.",
            ))
            continue
        candidates = analysis.candidates if isinstance(analysis.candidates, dict) else {}
        observations = candidates.get("observations")
        observations = observations if isinstance(observations, list) else []
        pending_candidates = [
            (index, candidate) for index, candidate in enumerate(observations)
            if isinstance(candidate, dict)
            and candidate.get("review_status", "pending_review") in {
                "pending_review", "corrected_pending_approval",
            }
        ]
        if pending_candidates:
            daily_care_analyses.append((
                analysis, source_event, pending_candidates, "awaiting_review", [],
                f"{len(pending_candidates)} extracted observation(s) still require caregiver review before they can be relied on in the care record.",
            ))

    accepted_companion_count = db.query(AIOutputLCRProposal.id).filter(
        AIOutputLCRProposal.person_id == person_id,
        AIOutputLCRProposal.status == "accepted",
        AIOutputLCRProposal.proposal_type == "companion_care_observation",
    ).count()
    companion_review_grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id == caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
        CaregiverAccessGrant.access_scope == "full_record",
    ).first()
    can_review_companion_proposals = evaluate_caregiver_grant(companion_review_grant, "view_conversations").allowed
    can_accept_companion_proposals = can_review_companion_proposals and evaluate_caregiver_grant(companion_review_grant, "add_evidence").allowed
    pending_companion_proposals = (
        db.query(AIOutputLCRProposal).filter(
            AIOutputLCRProposal.person_id == person_id,
            AIOutputLCRProposal.caregiver_id == caregiver_id,
            AIOutputLCRProposal.proposal_type == "companion_care_observation",
            AIOutputLCRProposal.status == "pending_authorization",
        ).order_by(AIOutputLCRProposal.created_at.asc(), AIOutputLCRProposal.id.asc()).all()
        if can_review_companion_proposals else []
    )

    # An incoming shared handoff is actionable only while both the handoff
    # and this caregiver's recipient grant remain pending and unrevoked.
    # Expired/revoked snapshots are not presented as acceptance work.
    incoming_handoff_query = db.query(HandoffRecord, HandoffRecipient).join(
        HandoffRecipient,
        HandoffRecipient.handoff_id == HandoffRecord.id,
    ).filter(
        HandoffRecord.person_id == person_id,
        HandoffRecord.handoff_status.in_(("pending", "accepted")),
        HandoffRecord.revoked_at.is_(None),
        or_(HandoffRecord.expires_at.is_(None), HandoffRecord.expires_at > now),
        HandoffRecipient.recipient_id == caregiver_id,
        HandoffRecipient.access_status.in_(("pending", "accepted")),
        HandoffRecipient.revoked_at.is_(None),
    )
    incoming_handoff_rows = incoming_handoff_query.order_by(
        HandoffRecord.created_at.asc(), HandoffRecord.id.asc(), HandoffRecipient.id.asc(),
    ).all()
    incoming_handoff_ids = sorted({str(handoff.id) for handoff, _recipient in incoming_handoff_rows})
    incoming_recipient_ids = sorted({str(recipient.recipient_id) for _handoff, recipient in incoming_handoff_rows})
    incoming_acknowledgements = db.query(HandoffAcknowledgement.handoff_id, HandoffAcknowledgement.recipient_id).filter(
        HandoffAcknowledgement.person_id == person_id,
        HandoffAcknowledgement.handoff_id.in_(incoming_handoff_ids or ["__none__"]),
        HandoffAcknowledgement.recipient_id.in_(incoming_recipient_ids or ["__none__"]),
    ).all()
    incoming_acknowledged_pairs = {(str(row.handoff_id), str(row.recipient_id)) for row in incoming_acknowledgements}
    incoming_handoffs = [
        (handoff, recipient) for handoff, recipient in incoming_handoff_rows
        if recipient.access_status != "accepted"
        or (str(handoff.id), str(recipient.recipient_id)) not in incoming_acknowledged_pairs
    ]
    outgoing_handoff_rows = db.query(HandoffRecord, HandoffRecipient).join(
        HandoffRecipient,
        HandoffRecipient.handoff_id == HandoffRecord.id,
    ).filter(
        HandoffRecord.person_id == person_id,
        HandoffRecord.created_by == caregiver_id,
        HandoffRecord.handoff_status.in_(("pending", "accepted")),
        HandoffRecord.revoked_at.is_(None),
        or_(HandoffRecord.expires_at.is_(None), HandoffRecord.expires_at > now),
        HandoffRecipient.recipient_id != caregiver_id,
        HandoffRecipient.access_status.in_(("pending", "accepted")),
        HandoffRecipient.revoked_at.is_(None),
    ).order_by(HandoffRecord.created_at.asc(), HandoffRecord.id.asc(), HandoffRecipient.id.asc()).all()
    outgoing_handoff_ids = sorted({str(handoff.id) for handoff, _recipient in outgoing_handoff_rows})
    outgoing_recipient_ids = sorted({str(recipient.recipient_id) for _handoff, recipient in outgoing_handoff_rows})
    active_handoff_recipient_ids = {
        str(row[0]) for row in db.query(CaregiverAccessGrant.caregiver_id).filter(
            CaregiverAccessGrant.person_id == person_id,
            CaregiverAccessGrant.caregiver_id.in_(outgoing_recipient_ids or ["__none__"]),
            CaregiverAccessGrant.status == "active",
            CaregiverAccessGrant.revoked_at.is_(None),
            CaregiverAccessGrant.access_scope == "full_record",
        ).all()
    }
    outgoing_acknowledgements = db.query(HandoffAcknowledgement.handoff_id, HandoffAcknowledgement.recipient_id).filter(
        HandoffAcknowledgement.person_id == person_id,
        HandoffAcknowledgement.handoff_id.in_(outgoing_handoff_ids or ["__none__"]),
        HandoffAcknowledgement.recipient_id.in_(outgoing_recipient_ids or ["__none__"]),
    ).all()
    acknowledged_pairs = {(str(row.handoff_id), str(row.recipient_id)) for row in outgoing_acknowledgements}
    outgoing_handoffs = [
        (handoff, recipient) for handoff, recipient in outgoing_handoff_rows
        if recipient.access_status != "accepted"
        or (str(handoff.id), str(recipient.recipient_id)) not in acknowledged_pairs
    ]

    total_loops = loop_query.count()
    total_reminders = reminder_query.count()
    total_queue_reminders = queue_reminder_query.count()
    total_appointments = appointment_query.count()
    total_daily_care_reviews = len(daily_care_analyses)
    total_document_reviews = len(document_analyses) + len(unprocessed_document_evidence)
    total_companion_reviews = len(pending_companion_proposals)
    total_appointment_outcome_reviews = len(latest_appointment_outcome_proposals)
    total_incoming_handoffs = len(incoming_handoffs)
    total_outgoing_handoffs = len(outgoing_handoffs)
    total_respite_handoffs = len(respite_handoffs)
    total_handoffs = total_incoming_handoffs + total_outgoing_handoffs

    # Fetch enough rows from each source to guarantee the globally sorted
    # page is correct after merging. Immutable creation time + source ID break
    # ties deterministically. Offset is bounded above to constrain work.
    # Assignment-aware states are resolved against the active caregiver
    # permission set below. Fetch all open loops before applying the merged
    # owner-aware sort so pagination cannot hide work behind source-local order.
    loops = loop_query.order_by(
        OpenLoopRecord.created_at.asc(),
        OpenLoopRecord.id.asc(),
    ).all()
    reminder_state_order = case(
        (CareReminder.due_at <= now, 0),
        (and_(CareReminder.due_at >= local_day_start, CareReminder.due_at < local_day_end), 1),
        (CareReminder.due_at <= soon_cutoff, 2),
        else_=7,
    )
    current_reminder_grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id == caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
        CaregiverAccessGrant.access_scope == "full_record",
    ).first()
    can_manage_responsibilities = bool(
        current_reminder_grant
        and "manage_responsibilities" in (current_reminder_grant.permissions or [])
    )
    can_manage_reminders = bool(
        current_reminder_grant
        and "manage_reminders" in (current_reminder_grant.permissions or [])
    )
    can_complete_assigned_reminders = bool(
        current_reminder_grant
        and "complete_assigned_reminders" in (current_reminder_grant.permissions or [])
    )
    can_assign_reminders = bool(can_manage_responsibilities and can_manage_reminders)
    can_update_appointments = bool(
        current_reminder_grant
        and evaluate_caregiver_grant(current_reminder_grant, "correct_records").allowed
    )
    can_review_appointment_outcomes = bool(
        current_reminder_grant
        and evaluate_caregiver_grant(current_reminder_grant, "add_evidence").allowed
    )
    pending_appointment_outcome_rows = (
        db.query(AIOutputLCRProposal).filter(
            AIOutputLCRProposal.person_id == person_id,
            AIOutputLCRProposal.proposal_type == "appointment_workspace_outcome",
            AIOutputLCRProposal.status == "pending_authorization",
        ).order_by(
            AIOutputLCRProposal.created_at.asc(),
            AIOutputLCRProposal.id.asc(),
        ).all()
        if can_review_appointment_outcomes else []
    )
    latest_appointment_outcome_proposals = {}
    for proposal in pending_appointment_outcome_rows:
        proposed = proposal.proposed_change_json if isinstance(proposal.proposed_change_json, dict) else {}
        source_record_id = str(proposed.get("source_record_id") or "")
        candidate_index = proposed.get("candidate_index", proposal.candidate_index)
        if not source_record_id:
            continue
        key = (source_record_id, candidate_index)
        previous = latest_appointment_outcome_proposals.get(key)
        try:
            source_revision = int(proposed.get("source_record_version") or 0)
        except (TypeError, ValueError):
            source_revision = -1
        previous_change = previous.proposed_change_json if previous is not None and isinstance(previous.proposed_change_json, dict) else {}
        try:
            previous_source_revision = int(previous_change.get("source_record_version") or 0)
        except (TypeError, ValueError):
            previous_source_revision = -1
        proposal_order = (source_revision, int(proposal.proposal_version or 1))
        previous_order = (
            previous_source_revision,
            int(previous.proposal_version or 1) if previous is not None else -1,
        )
        if previous is None or proposal_order >= previous_order:
            latest_appointment_outcome_proposals[key] = proposal
    appointment_workspace_ids = sorted({
        key[0] for key in latest_appointment_outcome_proposals
    })
    from app.api.appointment_workspace import _record_out as appointment_workspace_record_out
    appointment_workspace_records = {
        str(row.id): row
        for row in db.query(AppointmentWorkspaceRecord).filter(
            AppointmentWorkspaceRecord.person_id == person_id,
            AppointmentWorkspaceRecord.id.in_(appointment_workspace_ids or ["__none__"]),
        ).all()
    }
    appointment_workspace_versions = {
        record_id: int(row.version_number or 0)
        for record_id, row in appointment_workspace_records.items()
    }
    appointment_workspace_freshness = {
        record_id: appointment_workspace_record_out(row, db).get("source_freshness", {})
        for record_id, row in appointment_workspace_records.items()
    }
    appointment_revision_numbers = sorted({
        int((proposal.proposed_change_json or {}).get("source_record_version"))
        for proposal in latest_appointment_outcome_proposals.values()
        if isinstance(proposal.proposed_change_json, dict)
        and str((proposal.proposed_change_json or {}).get("source_record_version") or "").isdigit()
    })
    appointment_workspace_revision_payloads = {
        (str(row.record_id), int(row.revision_number)): (
            row.payload if isinstance(row.payload, dict) else {}
        )
        for row in db.query(AppointmentWorkspaceRevision).filter(
            AppointmentWorkspaceRevision.person_id == person_id,
            AppointmentWorkspaceRevision.record_id.in_(appointment_workspace_ids or ["__none__"]),
            AppointmentWorkspaceRevision.revision_number.in_(appointment_revision_numbers or [-1]),
        ).all()
    }
    # Reminder ownership also changes its caregiver-facing attention
    # state, so fetch the complete active set before the merged sort.
    reminders = queue_reminder_query.order_by(
        CareReminder.created_at.asc(),
        CareReminder.id.asc(),
    ).all()
    appointment_state_order = case(
        (and_(Appointment.status == "overdue", Appointment.scheduled_at.is_not(None), Appointment.scheduled_at <= now), 0),
        (and_(Appointment.status == "overdue", Appointment.scheduled_date.is_not(None), Appointment.scheduled_date < now_local.date()), 0),
        (Appointment.scheduled_at.is_not(None) & (Appointment.scheduled_at <= now), 3),
        (and_(Appointment.scheduled_at >= local_day_start, Appointment.scheduled_at < local_day_end), 1),
        (Appointment.scheduled_at <= soon_cutoff, 2),
        (Appointment.scheduled_date < now_local.date(), 3),
        (Appointment.scheduled_date == now_local.date(), 1),
        (Appointment.scheduled_date <= (now_local.date() + timedelta(days=7)), 2),
        (Appointment.status == "date_unknown", 5),
        else_=7,
    )
    appointments = appointment_query.order_by(
        appointment_state_order.asc(),
        Appointment.scheduled_at.asc().nullslast(),
        Appointment.scheduled_date.asc().nullslast(),
        Appointment.created_at.asc(),
        Appointment.id.asc(),
    ).limit(candidate_count).all()

    coverage_ranked = db.query(
        CaregiverAppointmentCoverageEvent.id.label("coverage_event_id"),
        func.row_number().over(
            partition_by=(
                CaregiverAppointmentCoverageEvent.appointment_id,
                CaregiverAppointmentCoverageEvent.assigned_caregiver_id,
                CaregiverAppointmentCoverageEvent.coverage_role,
            ),
            order_by=(
                CaregiverAppointmentCoverageEvent.effective_from.desc(),
                CaregiverAppointmentCoverageEvent.recorded_at.desc(),
                CaregiverAppointmentCoverageEvent.id.desc(),
            ),
        ).label("position"),
    ).filter(
        CaregiverAppointmentCoverageEvent.person_id == person_id,
        CaregiverAppointmentCoverageEvent.effective_from <= now,
    ).subquery()
    coverage_base_query = db.query(CaregiverAppointmentCoverageEvent, Appointment).join(
        coverage_ranked,
        CaregiverAppointmentCoverageEvent.id == coverage_ranked.c.coverage_event_id,
    ).join(
        Appointment,
        and_(
            Appointment.id == CaregiverAppointmentCoverageEvent.appointment_id,
            Appointment.person_id == person_id,
        ),
    ).filter(
        coverage_ranked.c.position == 1,
        Appointment.status.notin_(("cancelled", "canceled", "deleted")),
    )
    coverage_relevant_query = coverage_base_query.filter(or_(
        and_(
            CaregiverAppointmentCoverageEvent.assigned_caregiver_id == caregiver_id,
            CaregiverAppointmentCoverageEvent.event_action.in_(("proposed", "accepted")),
        ),
        and_(
            CaregiverAppointmentCoverageEvent.actor_caregiver_id == caregiver_id,
            CaregiverAppointmentCoverageEvent.event_action == "proposed",
        ),
        and_(
            CaregiverAppointmentCoverageEvent.event_action.in_(("declined", "withdrawn")),
            CaregiverAppointmentCoverageEvent.actor_caregiver_id != caregiver_id,
        ),
    ))
    total_coverage_items = coverage_relevant_query.count()
    # Coverage rows are globally sorted after merging with other source types;
    # fetch the full latest-state set so a source-local order cannot hide a
    # higher-priority coverage responsibility on a later queue page.
    coverage_rows = coverage_relevant_query.order_by(
        CaregiverAppointmentCoverageEvent.effective_from.asc(),
        CaregiverAppointmentCoverageEvent.recorded_at.asc(),
        CaregiverAppointmentCoverageEvent.id.asc(),
    ).all()
    coverage_caregiver_ids = sorted({
        str(value)
        for event, _appointment in coverage_rows
        for value in (event.assigned_caregiver_id, event.actor_caregiver_id)
        if value
    })
    coverage_caregiver_names = {
        str(row.id): (row.preferred_name or row.name)
        for row in db.query(Caregiver.id, Caregiver.preferred_name, Caregiver.name).filter(
            Caregiver.person_id == person_id,
            Caregiver.id.in_(coverage_caregiver_ids or ["__none__"]),
        ).all()
    }
    coverage_active_access_ids = {
        str(grant.caregiver_id)
        for grant in db.query(CaregiverAccessGrant).filter(
            CaregiverAccessGrant.person_id == person_id,
            CaregiverAccessGrant.caregiver_id.in_(coverage_caregiver_ids or ["__none__"]),
            CaregiverAccessGrant.status == "active",
            CaregiverAccessGrant.revoked_at.is_(None),
        ).all()
        if evaluate_caregiver_grant(grant, "view_lcr").allowed
    }

    can_manage_handoffs = bool(
        current_reminder_grant
        and evaluate_caregiver_grant(current_reminder_grant, "manage_handoffs").allowed
    )
    respite_current_profile = db.query(CaregiverProfile).filter(
        CaregiverProfile.person_id == person_id,
        CaregiverProfile.session_caregiver_id == caregiver_id,
    ).first()
    respite_handoffs = (
        db.query(CaregiverHandoff).filter(
            CaregiverHandoff.person_id == person_id,
            CaregiverHandoff.handoff_kind == "respite",
            CaregiverHandoff.is_completed.is_(False),
            or_(
                CaregiverHandoff.from_caregiver_id == respite_current_profile.id,
                CaregiverHandoff.to_caregiver_id == respite_current_profile.id,
            ),
        ).order_by(
            CaregiverHandoff.effective_time.asc().nullslast(),
            CaregiverHandoff.created_at.asc(),
            CaregiverHandoff.id.asc(),
        ).all()
        if respite_current_profile is not None else []
    )
    respite_profile_ids = sorted({
        profile_id
        for handoff in respite_handoffs
        for profile_id in (handoff.from_caregiver_id, handoff.to_caregiver_id)
        if profile_id
    })
    respite_profiles = {
        str(profile.id): profile
        for profile in db.query(CaregiverProfile).filter(
            CaregiverProfile.person_id == person_id,
            CaregiverProfile.id.in_(respite_profile_ids or ["__none__"]),
        ).all()
    }
    respite_session_ids = sorted({
        str(profile.session_caregiver_id)
        for profile in respite_profiles.values()
        if profile.session_caregiver_id
    })
    respite_active_access_ids = {
        str(grant.caregiver_id)
        for grant in db.query(CaregiverAccessGrant).filter(
            CaregiverAccessGrant.person_id == person_id,
            CaregiverAccessGrant.caregiver_id.in_(respite_session_ids or ["__none__"]),
            CaregiverAccessGrant.status == "active",
            CaregiverAccessGrant.revoked_at.is_(None),
        ).all()
        if evaluate_caregiver_grant(grant, "view_lcr").allowed
    }

    def as_utc(value):
        if value is None:
            return None
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)

    def due_state(due_at):
        due = as_utc(due_at)
        if due is None:
            return "in_progress"
        if due <= now:
            return "overdue"
        due_local = due.astimezone(display_zone)
        if due_local.date() == now_local.date():
            return "due_today"
        if due_local <= soon_cutoff:
            return "due_soon"
        return "in_progress"

    assigned_ids = {
        str(value)
        for value in (
            [loop.assigned_caregiver_id for loop in loops]
            + [reminder.assigned_to_caregiver_id for reminder in reminders]
            + [
                linked_reminder.assigned_to_caregiver_id
                for linked_rows in linked_reminders_by_loop_id.values()
                for linked_reminder in linked_rows
            ]
        )
        if value
    }
    caregiver_names = {}
    if assigned_ids:
        active_assignees = db.query(
            Caregiver.id,
            Caregiver.preferred_name,
            Caregiver.name,
            CaregiverAccessGrant.permissions,
        ).join(
            CaregiverAccessGrant,
            and_(
                CaregiverAccessGrant.caregiver_id == Caregiver.id,
                CaregiverAccessGrant.person_id == person_id,
                CaregiverAccessGrant.status == "active",
                CaregiverAccessGrant.revoked_at.is_(None),
                CaregiverAccessGrant.access_scope == "full_record",
            ),
        ).filter(
            Caregiver.person_id == person_id,
            Caregiver.id.in_(sorted(assigned_ids)),
        ).all()
        caregiver_names = {
            str(row.id): (row.preferred_name or row.name)
            for row in active_assignees
        }
        caregiver_responsibility_permissions = {
            str(row.id) for row in active_assignees
            if "manage_responsibilities" in (row.permissions or [])
        }
        caregiver_reminder_permissions = {
            str(row.id) for row in active_assignees
            if {"complete_assigned_reminders", "manage_reminders"}.intersection(row.permissions or [])
        }

    recoverable_assignee_ids = {
        str(row[0]) for row in db.query(CaregiverProfile.session_caregiver_id).filter(
            CaregiverProfile.person_id == person_id,
            CaregiverProfile.session_caregiver_id.in_(sorted(assigned_ids) or ["__none__"]),
            CaregiverProfile.session_caregiver_id.is_not(None),
        ).all()
    }

    current_profile = db.query(CaregiverProfile).filter(
        CaregiverProfile.person_id == person_id,
        CaregiverProfile.session_caregiver_id == caregiver_id,
    ).first()
    transfers = []
    total_transfers = 0
    if current_profile is not None:
        active_transfer_state = or_(
            CaregiverResponsibilityTransfer.status == "pending",
            and_(
                CaregiverResponsibilityTransfer.status == "accepted",
                CaregiverResponsibilityTransfer.completed_at.is_(None),
            ),
        )
        incoming_transfer_query = db.query(CaregiverResponsibilityTransfer).filter(
            CaregiverResponsibilityTransfer.person_id == person_id,
            CaregiverResponsibilityTransfer.to_caregiver_profile_id == current_profile.id,
            active_transfer_state,
        )
        outgoing_transfer_query = db.query(CaregiverResponsibilityTransfer).filter(
            CaregiverResponsibilityTransfer.person_id == person_id,
            or_(
                CaregiverResponsibilityTransfer.from_caregiver_profile_id == current_profile.id,
                CaregiverResponsibilityTransfer.created_by_caregiver_id == caregiver_id,
            ),
            active_transfer_state,
        )
        incoming_transfer_count = incoming_transfer_query.count()
        outgoing_transfer_count = outgoing_transfer_query.count()
        total_transfers = incoming_transfer_count + outgoing_transfer_count
        transfer_order = (
            CaregiverResponsibilityTransfer.created_at.asc(),
            CaregiverResponsibilityTransfer.id.asc(),
        )
        outgoing_state_order = case(
            (
                or_(
                    CaregiverResponsibilityTransfer.stale_at.is_not(None),
                    CaregiverResponsibilityTransfer.source_fingerprint.is_(None),
                ),
                3,
            ),
            else_=4,
        )
        # The final merged ordering puts stale outgoing transfers alongside
        # incoming review/acceptance work. Fetch the complete pending transfer
        # set here: source-specific SQL ordering cannot safely emulate the
        # merged state ordering for a bounded page.
        transfers = (
            incoming_transfer_query.order_by(*transfer_order).all()
            + outgoing_transfer_query.order_by(outgoing_state_order.asc(), *transfer_order).all()
        )

    items = []
    for loop in loops:
        missing = [str(value) for value in (loop.missing_information or []) if value]
        if loop.dependency_review_required or loop.outcome_status in {"outcome_reported", "outcome_verified"}:
            state = "awaiting_review"
        elif loop.dependency_blocked:
            state = "blocked_by_dependency"
        elif loop.status == "blocked":
            state = "blocked_by_missing_information" if missing else "awaiting_review"
        elif loop.status == "waiting":
            state = "waiting_for_another_person"
        elif loop.status in {"review_abandoned", "pending_closure_verification"}:
            state = "awaiting_review"
        elif loop.status == "deferred":
            state = due_state(loop.review_at or loop.deadline_at)
        else:
            state = due_state(loop.deadline_at)
        assigned_loop_caregiver_id = str(loop.assigned_caregiver_id) if loop.assigned_caregiver_id else None
        if assigned_loop_caregiver_id and assigned_loop_caregiver_id not in caregiver_responsibility_permissions:
            state = "blocked_by_missing_information"
        elif assigned_loop_caregiver_id and assigned_loop_caregiver_id != str(caregiver_id):
            state = "waiting_for_another_person"
        due = as_utc(loop.deadline_at)
        items.append({
            "id": str(loop.id),
            "source": "open_loop",
            "source_id": str(loop.id),
            "title": loop.title,
            "description": loop.description,
            "why": (
                "The caregiver reported an outcome. Supporting evidence still needs review before this responsibility can be closed."
                if loop.outcome_status == "outcome_reported"
                else "The outcome is verified. Review the source record and close the responsibility if no further work remains."
                if loop.outcome_status == "outcome_verified"
                else loop.consequence_of_delay or loop.description
            ),
            "workflow_status": loop.status,
            "can_manage": can_manage_responsibilities,
            "outcome_status": loop.outcome_status,
            # Queue closure is exposed only after the source workflow has
            # persisted its verified outcome state. Reported responses remain
            # review work until their evidence gate is satisfied.
            "can_close": loop.outcome_status == "outcome_verified",
            "attention_state": state,
            "assigned_caregiver_id": str(loop.assigned_caregiver_id) if loop.assigned_caregiver_id else None,
            "can_delegate": bool(can_manage_responsibilities and loop.assigned_caregiver_id and str(loop.assigned_caregiver_id) == str(caregiver_id)),
            "can_assign": bool(
                can_manage_responsibilities
                and (
                    not loop.assigned_caregiver_id
                    or (
                        str(loop.assigned_caregiver_id) != str(caregiver_id)
                        and str(loop.assigned_caregiver_id) not in caregiver_names
                        and str(loop.assigned_caregiver_id) in recoverable_assignee_ids
                    )
                )
            ),
            "assigned_caregiver_name": caregiver_names.get(str(loop.assigned_caregiver_id)) if loop.assigned_caregiver_id else None,
            "assigned_caregiver_access_active": bool(loop.assigned_caregiver_id and str(loop.assigned_caregiver_id) in caregiver_names),
            "assigned_caregiver_can_manage_responsibilities": bool(loop.assigned_caregiver_id and str(loop.assigned_caregiver_id) in caregiver_responsibility_permissions),
            "assignment_blocked": bool(loop.assigned_caregiver_id and str(loop.assigned_caregiver_id) not in caregiver_responsibility_permissions),
            "ownership_status": "assigned" if loop.assigned_caregiver_id else ("named_owner" if loop.owner_label else "unassigned"),
            "dependency_blocked": bool(loop.dependency_blocked),
            "blocking_reason": "A required earlier step remains unresolved." if loop.dependency_blocked else None,
            "owner_role": loop.owner_role,
            "owner_label": loop.owner_label,
            "due_at": due_display,
            "scheduled_date": scheduled_date.isoformat() if scheduled_date else None,
            "review_at": as_utc(loop.review_at).isoformat() if loop.review_at else None,
            "priority": loop.priority,
            "missing_information": missing,
            "source_type": loop.source_type,
            "source_record_id": loop.source_id,
            "created_at": as_utc(loop.created_at).isoformat() if loop.created_at else None,
            "updated_at": as_utc(loop.updated_at).isoformat() if loop.updated_at else None,
            "version": loop.version,
            "completion_rule": loop.verification_rule,
            "related_reminders": [{
                "id": str(linked_reminder.id),
                "title": linked_reminder.title,
                "due_at": as_utc(linked_reminder.due_at).isoformat() if linked_reminder.due_at else None,
                "assigned_caregiver_id": str(linked_reminder.assigned_to_caregiver_id) if linked_reminder.assigned_to_caregiver_id else None,
                "assigned_caregiver_name": caregiver_names.get(str(linked_reminder.assigned_to_caregiver_id)) if linked_reminder.assigned_to_caregiver_id else None,
                "assigned_caregiver_access_active": bool(linked_reminder.assigned_to_caregiver_id and str(linked_reminder.assigned_to_caregiver_id) in caregiver_names),
                "assigned_caregiver_can_complete": bool(linked_reminder.assigned_to_caregiver_id and str(linked_reminder.assigned_to_caregiver_id) in caregiver_reminder_permissions),
                "assignment_blocked": bool(
                    linked_reminder.assigned_to_caregiver_id
                    and (
                        str(linked_reminder.assigned_to_caregiver_id) not in caregiver_names
                        or str(linked_reminder.assigned_to_caregiver_id) not in caregiver_reminder_permissions
                    )
                ),
                "version": linked_reminder.version,
                "can_dismiss": can_manage_reminders,
            } for linked_reminder in linked_reminders_by_loop_id.get(str(loop.id), [])],
            "review_path": "/workspace/open-loops",
        })

    for reminder in reminders:
        due = as_utc(reminder.due_at)
        reminder_state = due_state(reminder.due_at)
        assigned_reminder_caregiver_id = str(reminder.assigned_to_caregiver_id) if reminder.assigned_to_caregiver_id else None
        if assigned_reminder_caregiver_id and assigned_reminder_caregiver_id not in caregiver_reminder_permissions:
            reminder_state = "blocked_by_missing_information"
        elif assigned_reminder_caregiver_id and assigned_reminder_caregiver_id != str(caregiver_id):
            reminder_state = "waiting_for_another_person"
        items.append({
            "id": str(reminder.id),
            "source": "care_reminder",
            "source_id": str(reminder.id),
            "title": reminder.title,
            "description": reminder.note,
            "why": reminder.note or (
                "No caregiver has accepted ownership. Assign it to an authorised caregiver and wait for explicit acceptance."
                if reminder.assigned_to_caregiver_id is None else None
            ),
            "workflow_status": reminder.status,
            "attention_state": reminder_state,
            # The reminder creator is not implicitly its owner.
            "assigned_caregiver_id": str(reminder.assigned_to_caregiver_id) if reminder.assigned_to_caregiver_id else None,
            "can_assign": can_assign_reminders,
            "can_complete": bool(
                reminder.assigned_to_caregiver_id is not None
                and (
                    (
                        str(reminder.assigned_to_caregiver_id) == str(caregiver_id)
                        and can_complete_assigned_reminders
                    )
                    or can_manage_reminders
                )
            ),
            "can_defer": bool(
                reminder.assigned_to_caregiver_id is not None
                and (
                    (
                        str(reminder.assigned_to_caregiver_id) == str(caregiver_id)
                        and can_complete_assigned_reminders
                    )
                    or can_manage_reminders
                )
            ),
            "can_withdraw": can_manage_reminders,
            "assigned_caregiver_name": caregiver_names.get(str(reminder.assigned_to_caregiver_id)) if reminder.assigned_to_caregiver_id else None,
            "assigned_caregiver_access_active": bool(reminder.assigned_to_caregiver_id and str(reminder.assigned_to_caregiver_id) in caregiver_names),
            "assigned_caregiver_can_complete": bool(reminder.assigned_to_caregiver_id and str(reminder.assigned_to_caregiver_id) in caregiver_reminder_permissions),
            "assignment_blocked": bool(
                reminder.assigned_to_caregiver_id
                and (
                    str(reminder.assigned_to_caregiver_id) not in caregiver_names
                    or str(reminder.assigned_to_caregiver_id) not in caregiver_reminder_permissions
                )
            ),
            "ownership_status": "assigned" if reminder.assigned_to_caregiver_id else "unassigned",
            "dependency_blocked": False,
            "blocking_reason": None,
            "owner_role": None,
            "owner_label": (
                caregiver_names.get(str(reminder.assigned_to_caregiver_id))
                if reminder.assigned_to_caregiver_id else "No caregiver has accepted ownership"
            ),
            "due_at": due.isoformat() if due else None,
            "review_at": None,
            "priority": None,
            "missing_information": [],
            "source_type": "care_reminder",
            "source_record_id": str(reminder.id),
            "created_at": as_utc(reminder.created_at).isoformat() if reminder.created_at else None,
            "updated_at": as_utc(reminder.updated_at).isoformat() if reminder.updated_at else None,
            "version": reminder.version,
            "completion_rule": "Mark the reminder complete with an optional completion note.",
            "review_path": "/workspace/reminders",
        })

    for appointment in appointments:
        due = as_utc(appointment.scheduled_at)
        scheduled_date = appointment.scheduled_date
        booking_status = str(appointment.booking_status or "unverified_legacy")
        # Booking lifecycle is independent from the legacy appointment status.
        # A booking request is waiting on the provider; an unbooked, cancelled,
        # rescheduled, or legacy-unverified booking needs caregiver review.
        if appointment.status == "date_unknown":
            appointment_state = "blocked_by_missing_information"
        elif booking_status == "booking_requested":
            appointment_state = "waiting_for_another_person"
        elif booking_status in {"not_booked", "cancelled", "rescheduled", "unverified_legacy"}:
            appointment_state = "awaiting_review"
        elif due is not None:
            appointment_state = (
                "overdue" if appointment.status == "overdue" and due <= now
                else "awaiting_review" if due <= now
                else due_state(due)
            )
        elif scheduled_date is not None:
            appointment_state = (
                "overdue" if appointment.status == "overdue" and scheduled_date < now_local.date()
                else "awaiting_review" if scheduled_date < now_local.date()
                else "due_today" if scheduled_date == now_local.date()
                else "due_soon" if scheduled_date <= now_local.date() + timedelta(days=7)
                else "in_progress"
            )
        elif appointment.status == "date_unknown":
            appointment_state = "blocked_by_missing_information"
        else:
            appointment_state = "in_progress"
        due_display = due.isoformat() if due else None
        if booking_status == "booking_requested":
            booking_why = "A booking request has been recorded. The provider response is still outstanding; this is not a missed caregiver task."
        elif booking_status == "not_booked":
            booking_why = "The appointment is not booked yet. Review the provider contact and booking instructions in the appointment workflow."
        elif booking_status == "cancelled":
            booking_why = "The booking was cancelled. Review whether the appointment should be rescheduled or closed."
        elif booking_status == "rescheduled":
            booking_why = "The appointment was rescheduled. Review the updated date and booking details before relying on them."
        elif booking_status == "unverified_legacy":
            booking_why = "The saved appointment predates verified booking status. Confirm its booking state before relying on the schedule."
        elif appointment.status == "date_unknown":
            booking_why = "The appointment is recorded without a confirmed date or time. Confirm the schedule in the appointment workflow."
        else:
            booking_why = "The provider booking is confirmed. Review preparation and record or correct the outcome after the visit."
        items.append({
            "id": str(appointment.id),
            "source": "appointment",
            "source_id": str(appointment.id),
            "title": appointment.title,
            "description": appointment.preparation_notes,
            "why": booking_why,
            "workflow_status": appointment.status,
            "booking_status": booking_status,
            "booking_status_reason": appointment.booking_status_reason,
            "can_update_booking": can_update_appointments,
            "attention_state": appointment_state,
            "assigned_caregiver_id": None,
            "assigned_caregiver_name": None,
            "ownership_status": "named_owner" if booking_status == "booking_requested" else "unassigned",
            "dependency_blocked": False,
            "blocking_reason": None,
            "owner_role": "external_provider" if booking_status == "booking_requested" else None,
            "owner_label": (
                appointment.provider or appointment.healthcare_org or "Provider (name not recorded)"
            ) if booking_status == "booking_requested" else None,
            "provider": appointment.provider,
            "healthcare_org": appointment.healthcare_org,
            "location": appointment.location,
            "due_at": due.isoformat() if due else None,
            "review_at": None,
            "priority": None,
            "missing_information": ["Appointment date or time has not been confirmed."] if appointment.status == "date_unknown" else [],
            "source_type": "canonical_appointment",
            "source_record_id": str(appointment.id),
            "created_at": as_utc(appointment.created_at).isoformat() if appointment.created_at else None,
            "updated_at": as_utc(appointment.updated_at).isoformat() if appointment.updated_at else None,
            "version": appointment.revision,
            "completion_rule": "Confirm the appointment schedule or record its outcome through the appointment workflow; this queue does not mark attendance or completion.",
            "review_path": "/workspace/appointments",
        })

    coverage_role_labels = {
        "attend": "Attend the appointment",
        "transport": "Provide transport",
        "preparation": "Help prepare for the appointment",
        "follow_up": "Handle appointment follow-up",
        "supervision": "Provide supervision",
    }
    for respite in respite_handoffs:
        sender_profile = respite_profiles.get(str(respite.from_caregiver_id))
        recipient_profile = respite_profiles.get(str(respite.to_caregiver_id))
        incoming_respite = bool(respite_current_profile and respite.to_caregiver_id == respite_current_profile.id)
        outgoing_respite = bool(respite_current_profile and respite.from_caregiver_id == respite_current_profile.id)
        respite_status = str(getattr(respite.acceptance_status, "value", respite.acceptance_status))
        recipient_session_id = str(recipient_profile.session_caregiver_id) if recipient_profile and recipient_profile.session_caregiver_id else None
        recipient_access_active = bool(recipient_session_id and recipient_session_id in respite_active_access_ids)
        effective_time = as_utc(respite.effective_time)
        duration_hours = int(respite.planned_duration_hours or 0)
        respite_expired = bool(
            effective_time is not None
            and duration_hours > 0
            and effective_time + timedelta(hours=duration_hours) < now
        )
        if incoming_respite and respite_status in {"rejected", "failed"}:
            continue
        if respite_status == "unconfirmed":
            if incoming_respite:
                respite_state = "awaiting_acceptance" if not respite_expired else "awaiting_review"
                respite_why = (
                    f"{sender_profile.name if sender_profile and sender_profile.name else 'A care-team member'} requested {respite.support_scope.replace('_', ' ')} support for {duration_hours} hours. Accept or decline explicitly; the support is not arranged until accepted."
                    if not respite_expired else
                    "This respite request's planned time window has passed. It can no longer be accepted; review whether replacement support is needed."
                )
            else:
                respite_state = "waiting_for_another_person" if recipient_access_active else "blocked_by_dependency"
                respite_why = (
                    f"You requested {respite.support_scope.replace('_', ' ')} respite support from {recipient_profile.name if recipient_profile and recipient_profile.name else 'another caregiver'}. Their explicit acceptance is still outstanding."
                    if recipient_access_active else
                    "The requested caregiver no longer has active care-record access. Review the request and choose an authorised caregiver."
                )
        elif respite_status == "accepted":
            if incoming_respite:
                if respite_expired:
                    respite_state = "awaiting_review"
                    respite_why = "The accepted respite window has passed. Report whether support was delivered or record non-delivery; acceptance alone does not prove it occurred."
                elif effective_time is not None:
                    respite_state = due_state(effective_time) if effective_time > now else "in_progress"
                    respite_why = "You accepted this temporary respite commitment. Record completion or non-delivery after the planned start; acceptance alone does not prove support occurred."
                else:
                    respite_state = "blocked_by_missing_information"
                    respite_why = "The planned respite start time is missing. Review the request before relying on the commitment."
            else:
                respite_state = "waiting_for_another_person"
                respite_why = f"{recipient_profile.name if recipient_profile and recipient_profile.name else 'The receiving caregiver'} accepted the respite request. Their completion or non-delivery report is still outstanding."
        elif respite_status == "rejected":
            respite_state = "awaiting_review"
            respite_why = f"{recipient_profile.name if recipient_profile and recipient_profile.name else 'The receiving caregiver'} declined the respite request. Review and arrange alternative support if it is still needed."
        elif respite_status == "failed":
            respite_state = "awaiting_review"
            respite_why = f"{recipient_profile.name if recipient_profile and recipient_profile.name else 'The receiving caregiver'} reported that the respite support was not delivered. Review the reported reason and decide on follow-up."
        else:
            continue
        can_accept_respite = bool(
            incoming_respite and respite_status == "unconfirmed"
            and not respite_expired and can_manage_handoffs
        )
        can_decline_respite = bool(
            incoming_respite and respite_status == "unconfirmed" and can_manage_handoffs
        )
        can_complete_respite = bool(
            incoming_respite and respite_status == "accepted"
            and effective_time is not None
            and effective_time <= now + timedelta(minutes=5)
            and can_manage_handoffs
        )
        can_report_respite_not_delivered = bool(
            incoming_respite and respite_status == "accepted"
            and effective_time is not None and effective_time <= now
            and not respite.is_completed and can_manage_handoffs
        )
        items.append({
            "id": str(respite.id),
            "source": "respite_handoff",
            "source_id": str(respite.id),
            "title": "Respite support — " + str(respite.support_scope or "other").replace("_", " "),
            "description": f"{duration_hours} planned hours",
            "why": respite_why,
            "workflow_status": respite_status,
            "attention_state": respite_state,
            "assigned_caregiver_id": recipient_session_id,
            "assigned_caregiver_name": recipient_profile.name if recipient_profile else None,
            "assigned_caregiver_access_active": recipient_access_active,
            "can_accept": can_accept_respite,
            "can_decline": can_decline_respite,
            "can_complete_respite": can_complete_respite,
            "can_report_respite_not_delivered": can_report_respite_not_delivered,
            "ownership_status": (
                "pending_acceptance" if incoming_respite and respite_status == "unconfirmed"
                else "waiting_for_acceptance" if outgoing_respite and respite_status == "unconfirmed"
                else "assigned" if respite_status == "accepted"
                else "unassigned"
            ),
            "dependency_blocked": respite_state == "blocked_by_dependency",
            "blocking_reason": respite_why if respite_state == "blocked_by_dependency" else None,
            "owner_role": "caregiver",
            "owner_label": recipient_profile.name if recipient_profile and recipient_profile.name else "Respite recipient",
            "from_caregiver_name": sender_profile.name if sender_profile else None,
            "to_caregiver_name": recipient_profile.name if recipient_profile else None,
            "due_at": effective_time.isoformat() if effective_time else None,
            "review_at": as_utc(respite.created_at).isoformat() if respite.created_at else None,
            "priority": None,
            "missing_information": ["A planned respite start time is required."] if effective_time is None else [],
            "source_type": "respite_handoff",
            "source_record_id": str(respite.id),
            "created_at": as_utc(respite.created_at).isoformat() if respite.created_at else None,
            "updated_at": as_utc(respite.created_at).isoformat() if respite.created_at else None,
            "version": None,
            "completion_rule": "The receiving caregiver must report what support was delivered, or separately report non-delivery. Neither status is independently verified by SolenOS.",
            "review_path": "/workspace/settings#caregiver-adaptation-title",
            "handoff_direction": "incoming" if incoming_respite else "outgoing",
            "planned_duration_hours": duration_hours,
            "support_scope": respite.support_scope,
            "is_expired": respite_expired,
        })

    for coverage_event, coverage_appointment in coverage_rows:
        assigned_id = str(coverage_event.assigned_caregiver_id)
        actor_id = str(coverage_event.actor_caregiver_id or "")
        is_incoming = assigned_id == str(caregiver_id)
        is_outgoing = actor_id == str(caregiver_id) and coverage_event.event_action == "proposed"
        assigned_name = coverage_caregiver_names.get(assigned_id)
        actor_name = coverage_caregiver_names.get(actor_id)
        assigned_access_active = assigned_id in coverage_active_access_ids
        coverage_action = str(coverage_event.event_action or "")
        role_label = coverage_role_labels.get(
            str(coverage_event.coverage_role),
            str(coverage_event.coverage_role).replace("_", " "),
        )
        scheduled_at = as_utc(coverage_appointment.scheduled_at)
        scheduled_date = coverage_appointment.scheduled_date
        if coverage_action == "proposed":
            if is_incoming:
                coverage_state = "awaiting_acceptance"
                coverage_why = (
                    f"{actor_name or 'A care-team member'} asked you to: {role_label.lower()}. "
                    "Accept or decline explicitly. The request is not confirmed coverage until you respond."
                )
            else:
                coverage_state = "waiting_for_another_person" if assigned_access_active else "blocked_by_dependency"
                coverage_why = (
                    f"You asked {assigned_name or 'another caregiver'} to: {role_label.lower()}. "
                    "The responsibility remains unaccepted until they respond."
                    if assigned_access_active else
                    "The proposed caregiver no longer has active care-record access. Review the assignment and choose an authorised caregiver."
                )
        elif coverage_action == "accepted":
            if coverage_appointment.status == "date_unknown":
                coverage_state = "blocked_by_missing_information"
                coverage_why = "You accepted this appointment coverage, but the appointment date or time is not confirmed. Review the appointment schedule before planning the handover."
            elif scheduled_at is not None and scheduled_at <= now:
                coverage_state = "awaiting_review"
                coverage_why = f"You accepted responsibility to: {role_label.lower()}. The appointment time has passed; record whether you completed this coverage."
            elif scheduled_date is not None and scheduled_date < now_local.date():
                coverage_state = "awaiting_review"
                coverage_why = f"You accepted responsibility to: {role_label.lower()}. The planned appointment date has passed; record whether you completed this coverage."
            elif scheduled_at is not None:
                coverage_state = due_state(scheduled_at)
                coverage_why = f"You accepted responsibility to: {role_label.lower()}. Acceptance does not prove the coverage has been completed."
            elif scheduled_date is not None:
                coverage_state = "due_today" if scheduled_date == now_local.date() else "due_soon" if scheduled_date <= now_local.date() + timedelta(days=7) else "in_progress"
                coverage_why = f"You accepted responsibility to: {role_label.lower()}. Acceptance does not prove the coverage has been completed."
            else:
                coverage_state = "blocked_by_missing_information"
                coverage_why = "The appointment schedule is missing. Review it before relying on this coverage assignment."
        elif coverage_action in {"declined", "withdrawn"}:
            coverage_state = "awaiting_review"
            action_word = "declined" if coverage_action == "declined" else "withdrew"
            if coverage_appointment.status == "date_unknown":
                next_step = "The appointment date or time is not confirmed. Review the schedule and decide whether replacement coverage is still needed."
            elif (
                (scheduled_at is not None and scheduled_at <= now)
                or (scheduled_date is not None and scheduled_date < now_local.date())
            ):
                next_step = "The appointment date has passed. Review what happened and record any necessary follow-up; do not assume coverage occurred."
            else:
                next_step = "Review and arrange replacement coverage before the appointment."
            coverage_why = f"{assigned_name or 'The assigned caregiver'} {action_word} the coverage commitment to: {role_label.lower()}. {next_step}"
        coverage_ready_at = (
            (scheduled_at is not None or scheduled_date is not None)
            and (scheduled_at is None or scheduled_at <= now + timedelta(minutes=15))
            and (scheduled_date is None or scheduled_date <= now_local.date())
        )
        can_complete_coverage = bool(
            is_incoming
            and coverage_action == "accepted"
            and coverage_appointment.status != "date_unknown"
            and coverage_ready_at
        )
        items.append({
            "id": str(coverage_event.id),
            "source": "appointment_coverage",
            "source_id": str(coverage_event.id),
            "appointment_id": str(coverage_appointment.id),
            "title": role_label,
            "description": coverage_appointment.title,
            "why": coverage_why,
            "workflow_status": coverage_action,
            "attention_state": coverage_state,
            "assigned_caregiver_id": assigned_id,
            "assigned_caregiver_name": assigned_name,
            "assigned_caregiver_access_active": assigned_access_active,
            "can_accept": bool(is_incoming and coverage_action == "proposed"),
            "can_decline": bool(is_incoming and coverage_action == "proposed"),
            "can_complete_coverage": can_complete_coverage,
            "can_withdraw_coverage": bool(is_incoming and coverage_action in {"proposed", "accepted"}),
            "ownership_status": (
                "pending_acceptance" if is_incoming and coverage_action == "proposed"
                else "waiting_for_acceptance" if is_outgoing
                else "assigned" if is_incoming and coverage_action == "accepted"
                else "unassigned"
            ),
            "dependency_blocked": coverage_state == "blocked_by_dependency",
            "blocking_reason": coverage_why if coverage_state == "blocked_by_dependency" else None,
            "owner_role": "caregiver",
            "owner_label": (
                assigned_name or "Former or unavailable caregiver"
                if coverage_action in {"proposed", "accepted"} else
                "Coverage needs reassignment"
            ),
            "from_caregiver_name": actor_name,
            "to_caregiver_name": assigned_name,
            "due_at": scheduled_at.isoformat() if scheduled_at else None,
            "scheduled_date": scheduled_date.isoformat() if scheduled_date else None,
            "review_at": as_utc(coverage_event.recorded_at).isoformat() if coverage_event.recorded_at else None,
            "priority": None,
            "missing_information": (
                ["Appointment date or time has not been confirmed."]
                if coverage_appointment.status == "date_unknown" else []
            ),
            "source_type": "appointment_coverage",
            "source_record_id": str(coverage_appointment.id),
            "created_at": as_utc(coverage_event.recorded_at).isoformat() if coverage_event.recorded_at else None,
            "updated_at": as_utc(coverage_event.recorded_at).isoformat() if coverage_event.recorded_at else None,
            "version": None,
            "coverage_role": str(coverage_event.coverage_role),
            "completion_rule": "The assigned caregiver must explicitly report completion after the appointment. This remains a caregiver report, not independent verification.",
            "review_path": "/workspace/appointments#appointment-workspace",
            "transfer_direction": "incoming" if is_incoming else "outgoing" if is_outgoing else None,
        })

    for proposal in latest_appointment_outcome_proposals.values():
        proposed = proposal.proposed_change_json if isinstance(proposal.proposed_change_json, dict) else {}
        source_record_id = str(proposed.get("source_record_id") or "")
        source_record_version = proposed.get("source_record_version")
        current_workspace_version = appointment_workspace_versions.get(source_record_id)
        source_freshness = appointment_workspace_freshness.get(source_record_id, {})
        freshness_status = str(source_freshness.get("status") or "unknown")
        try:
            proposal_source_version = int(source_record_version) if source_record_version is not None else None
        except (TypeError, ValueError):
            proposal_source_version = None
        source_revision_payload = appointment_workspace_revision_payloads.get(
            (source_record_id, proposal_source_version)
        ) if proposal_source_version is not None else None
        source_pointer = proposed.get("source_pointer") if isinstance(proposed.get("source_pointer"), dict) else {}
        source_field_name = source_pointer.get("field_name")
        actual_source_text = (
            source_revision_payload.get(source_field_name)
            if source_revision_payload is not None and isinstance(source_field_name, str)
            else None
        )
        proposed_source_quote = proposed.get("source_quote")
        source_text_matches = (
            isinstance(actual_source_text, str)
            and isinstance(proposed_source_quote, str)
            and actual_source_text.strip() == proposed_source_quote.strip()
            and bool(actual_source_text.strip())
        )
        source_is_current = (
            current_workspace_version is not None
            and proposal_source_version is not None
            and proposal_source_version == current_workspace_version
            and freshness_status == "current"
            and source_text_matches
        )
        if current_workspace_version is None:
            state = "blocked_by_missing_information"
            why = "The original appointment workspace could not be found. The proposal remains pending and must not be accepted without its source."
            missing = ["The original appointment workspace is unavailable."]
        elif proposal_source_version != current_workspace_version:
            state = "blocked_by_dependency"
            why = "The appointment workspace changed after this proposal was generated. Review the current appointment and generate a new outcome review before accepting or correcting this proposal."
            missing = ["A current appointment workspace revision is required."]
        elif freshness_status != "current":
            state = "blocked_by_dependency"
            why = (
                "The appointment workspace is marked stale because the linked appointment or care record changed after it was saved. Review the source and regenerate its outcome proposals."
                if freshness_status == "stale"
                else "The appointment workspace could not be confirmed current. Review its source and dependency status before accepting or correcting this proposal."
            )
            missing = ["Current appointment and care-record source freshness has not been confirmed."]
        elif not source_text_matches:
            state = "blocked_by_dependency"
            why = "The proposal no longer matches the exact text in its immutable appointment workspace revision. Review the original note and generate a new outcome proposal before accepting or correcting it."
            missing = ["The original source wording could not be verified against the saved appointment revision."]
        else:
            state = "awaiting_review"
            why = "This is a caregiver-reported appointment outcome candidate. Review the original appointment note and confirm your understanding before accepting or correcting it. Acceptance creates a caregiver-reviewed assertion, not a clinically verified fact."
            missing = []
        candidate_label = str(proposed.get("label") or proposed.get("field") or "appointment outcome")
        items.append({
            "id": str(proposal.id),
            "source": "appointment_outcome_review",
            "source_id": source_record_id,
            "title": "Review appointment outcome — " + candidate_label,
            "description": None,
            "source_quote": str(proposed.get("source_quote") or ""),
            "why": why,
            "workflow_status": str(proposal.status or "pending_authorization"),
            "attention_state": state,
            "assigned_caregiver_id": None,
            "assigned_caregiver_name": None,
            "ownership_status": "unassigned",
            "dependency_blocked": not source_is_current,
            "blocking_reason": why if not source_is_current else None,
            "owner_role": None,
            "owner_label": None,
            "due_at": None,
            "review_at": as_utc(proposal.created_at).isoformat() if proposal.created_at else None,
            "priority": None,
            "missing_information": missing,
            "source_type": "appointment_workspace_outcome",
            "source_record_id": source_record_id,
            "created_at": as_utc(proposal.created_at).isoformat() if proposal.created_at else None,
            "updated_at": as_utc(proposal.created_at).isoformat() if proposal.created_at else None,
            "version": int(proposal.proposal_version or 1),
            "completion_rule": "Review the source revision and confirm understanding before accepting or correcting. Rejection preserves the decision without creating an LCR assertion.",
            "review_path": "/workspace/appointments#appointment-workspace",
            "source_record_version": source_record_version,
            "source_is_current": source_is_current,
            "source_text_matches": source_text_matches,
            "can_review": bool(can_review_appointment_outcomes and source_is_current),
        })

    for analysis, source_event, pending_candidates, review_state, review_missing, review_why in daily_care_analyses:
        items.append({
            "id": str(analysis.id),
            "source": "daily_care_review",
            "source_id": str(analysis.id),
            "title": "Review a saved care update" if review_state == "awaiting_review" else "Care update processing" if review_state == "in_progress" else "Review a care update with incomplete extraction",
            "description": source_event.title,
            "why": review_why,
            "workflow_status": analysis.extraction_status,
            "attention_state": review_state,
            "assigned_caregiver_id": None,
            "assigned_caregiver_name": None,
            "ownership_status": "unassigned",
            "dependency_blocked": False,
            "blocking_reason": None,
            "owner_role": None,
            "owner_label": None,
            "due_at": None,
            "review_at": as_utc(analysis.created_at).isoformat() if analysis.created_at else None,
            "priority": None,
            "missing_information": review_missing,
            "source_type": "daily_care_capture_analysis",
            "source_record_id": str(source_event.id),
            "created_at": as_utc(analysis.created_at).isoformat() if analysis.created_at else None,
            "updated_at": as_utc(analysis.updated_at).isoformat() if analysis.updated_at else None,
            "version": None,
            "completion_rule": "Review extracted observations against the original care update, or resolve the extraction gap in the Daily Care workflow.",
            "review_path": "/workspace/daily-care",
            "pending_candidate_count": len(pending_candidates),
        })

    for analysis, pending_candidate_count, review_state, review_missing, review_why in document_analyses:
        items.append({
            "id": str(analysis.id),
            "source": "document_review",
            "source_id": str(analysis.id),
            "title": "Review information extracted from a document" if review_state == "awaiting_review" else "Document extraction processing" if review_state == "in_progress" else "Review a document extraction gap",
            "description": "An uploaded document has extraction or review work that still needs attention.",
            "why": review_why,
            "workflow_status": analysis.extraction_status,
            "attention_state": review_state,
            "assigned_caregiver_id": None,
            "assigned_caregiver_name": None,
            "ownership_status": "unassigned",
            "dependency_blocked": False,
            "blocking_reason": None,
            "owner_role": None,
            "owner_label": None,
            "due_at": None,
            "review_at": as_utc(analysis.created_at).isoformat() if analysis.created_at else None,
            "priority": None,
            "missing_information": review_missing,
            "source_type": "document_capture_analysis",
            "source_record_id": str(analysis.source_evidence_id),
            "created_at": as_utc(analysis.created_at).isoformat() if analysis.created_at else None,
            "updated_at": as_utc(analysis.updated_at).isoformat() if analysis.updated_at else None,
            "version": None,
            "completion_rule": "Complete extraction or review the extracted observations against the original document and source quotations; accept, correct, or reject each candidate.",
            "review_path": "/workspace/documents",
            "pending_candidate_count": pending_candidate_count,
        })

    for evidence in unprocessed_document_evidence:
        uploaded_at = as_utc(evidence.uploaded_at)
        items.append({
            "id": "unprocessed-document:" + str(evidence.id),
            "source": "document_review",
            "source_id": str(evidence.id),
            "title": "Review a saved document",
            "description": "The original document is saved, but no extraction or review record has been started.",
            "why": "Open the Documents workflow to start source-verified extraction or review the original file. No extracted facts are assumed.",
            "workflow_status": "not_started",
            "attention_state": "awaiting_review",
            "assigned_caregiver_id": None,
            "assigned_caregiver_name": None,
            "ownership_status": "unassigned",
            "dependency_blocked": False,
            "blocking_reason": None,
            "owner_role": None,
            "owner_label": None,
            "due_at": None,
            "review_at": uploaded_at.isoformat() if uploaded_at else None,
            "priority": None,
            "missing_information": [],
            "source_type": "document_upload_without_extraction",
            "source_record_id": str(evidence.id),
            "created_at": uploaded_at.isoformat() if uploaded_at else None,
            "updated_at": None,
            "version": None,
            "completion_rule": "Start extraction and review the original document; do not treat an unreviewed upload as an accepted care fact.",
            "review_path": "/workspace/documents",
            "pending_candidate_count": 0,
        })

    for proposal in pending_companion_proposals:
        proposed_change = proposal.proposed_change_json if isinstance(proposal.proposed_change_json, dict) else {}
        asserted_value = str(proposed_change.get("asserted_value") or "").strip()
        source_quote = str(proposed_change.get("source_quote") or "").strip()
        items.append({
            "id": str(proposal.id),
            "source": "companion_proposal_review",
            "source_id": str(proposal.id),
            "title": "Review a Companion care observation",
            "description": asserted_value or "Companion proposed a care-record observation.",
            "why": "This is a caregiver-reviewable proposal, not an accepted Care Record fact. Review its source wording before deciding.",
            "workflow_status": proposal.status,
            "attention_state": "awaiting_review",
            "assigned_caregiver_id": str(caregiver_id),
            "assigned_caregiver_name": None,
            "ownership_status": "assigned",
            "can_accept": can_accept_companion_proposals,
            "can_correct": can_accept_companion_proposals,
            "can_reject": can_review_companion_proposals,
            "can_withdraw": can_review_companion_proposals,
            "owner_role": "Caregiver reviewer",
            "owner_label": "You — review required",
            "due_at": None,
            "review_at": None,
            "priority": None,
            "missing_information": [],
            "source_type": "companion_care_observation_proposal",
            "source_record_id": str(proposal.id),
            "source_message_id": str(proposal.source_message_id) if proposal.source_message_id else None,
            "source_quote": source_quote or None,
            "created_at": as_utc(proposal.created_at).isoformat() if proposal.created_at else None,
            "updated_at": None,
            "version": proposal.proposal_version,
            "completion_rule": "Accept, correct, reject, or withdraw the proposal in Companion. Acceptance is a separate caregiver decision and is not inferred from this queue.",
            "review_path": "/workspace/companion",
        })

    for handoff, recipient in incoming_handoffs:
        sender = db.query(Caregiver.preferred_name, Caregiver.name).filter(
            Caregiver.id == handoff.created_by,
            Caregiver.person_id == person_id,
        ).first()
        sender_name = (sender.preferred_name or sender.name) if sender else "Another caregiver"
        already_accepted = recipient.access_status == "accepted"
        items.append({
            "id": str(recipient.id),
            "source": "care_handoff",
            "source_id": str(handoff.id),
            "title": "Acknowledge receipt of a care handoff" if already_accepted else "Review an incoming care handoff",
            "description": "Another caregiver shared care information with you.",
            "why": "You accepted this handoff but have not acknowledged receipt." if already_accepted else "Review the shared snapshot and its source freshness before accepting it.",
            "workflow_status": recipient.access_status,
            "attention_state": "awaiting_review" if already_accepted else "awaiting_acceptance",
            "assigned_caregiver_id": str(caregiver_id),
            "assigned_caregiver_name": None,
            "ownership_status": "unassigned" if already_accepted else "pending_acceptance",
            "dependency_blocked": False,
            "blocking_reason": None,
            "owner_role": None,
            "owner_label": "Acknowledgement pending; no care responsibility is transferred by this handoff." if already_accepted else None,
            "from_caregiver_name": sender_name,
            "due_at": None,
            "expires_at": as_utc(handoff.expires_at).isoformat() if handoff.expires_at else None,
            "review_at": None,
            "priority": None,
            "missing_information": [],
            "source_type": "shared_care_handoff",
            "source_record_id": str(handoff.id),
            "created_at": as_utc(handoff.created_at).isoformat() if handoff.created_at else None,
            "updated_at": as_utc(handoff.updated_at).isoformat() if handoff.updated_at else None,
            "version": None,
            "completion_rule": "Review the snapshot, explicitly accept it, then acknowledge receipt. Acknowledgement confirms receipt, not completion of care.",
            "review_path": "/workspace/handoffs",
            "handoff_freshness_check": "performed_when_opened_and_before_acceptance",
            "recipient_id": str(recipient.id),
        })

    for handoff, recipient in outgoing_handoffs:
        recipient_caregiver = db.query(Caregiver.preferred_name, Caregiver.name).filter(
            Caregiver.id == recipient.recipient_id,
            Caregiver.person_id == person_id,
        ).first()
        recipient_name = (
            (recipient_caregiver.preferred_name or recipient_caregiver.name)
            if recipient_caregiver else "The receiving caregiver"
        )
        accepted = recipient.access_status == "accepted"
        recipient_access_active = str(recipient.recipient_id) in active_handoff_recipient_ids
        items.append({
            "id": str(recipient.id),
            "source": "care_handoff",
            "source_id": str(handoff.id),
            "title": "Care handoff shared — awaiting recipient acknowledgement" if accepted else "Care handoff shared — awaiting recipient review",
            "description": "A care summary has been shared with " + recipient_name + ".",
            "why": ("The recipient caregiver no longer has active full-record access. The handoff cannot be accepted until access is restored or a different authorised recipient is chosen." if not recipient_access_active else "The recipient has accepted the shared snapshot but has not acknowledged receipt." if accepted else "The recipient has not yet accepted the shared snapshot."),
            "workflow_status": recipient.access_status,
            "attention_state": "waiting_for_another_person" if recipient_access_active else "blocked_by_dependency",
            "assigned_caregiver_id": str(recipient.recipient_id),
            "assigned_caregiver_name": recipient_name,
            "ownership_status": "waiting_for_acceptance",
            "dependency_blocked": False,
            "blocking_reason": None,
            "owner_role": None,
            "owner_label": recipient_name if recipient_access_active else "Recipient access is not active",
            "from_caregiver_name": None,
            "to_caregiver_name": recipient_name,
            "due_at": None,
            "expires_at": as_utc(handoff.expires_at).isoformat() if handoff.expires_at else None,
            "review_at": None,
            "priority": None,
            "missing_information": [],
            "source_type": "shared_care_handoff",
            "source_record_id": str(handoff.id),
            "created_at": as_utc(handoff.created_at).isoformat() if handoff.created_at else None,
            "updated_at": as_utc(recipient.updated_at or handoff.updated_at).isoformat() if (recipient.updated_at or handoff.updated_at) else None,
            "version": None,
            "completion_rule": "The recipient must explicitly accept and acknowledge receipt; neither action proves that the underlying care was completed.",
            "review_path": "/workspace/handoffs",
            "handoff_freshness_check": "checked_before_recipient_acceptance",
            "recipient_id": str(recipient.recipient_id),
            "recipient_access_active": recipient_access_active,
            "transfer_direction": "outgoing",
        })

    for transfer in transfers:
        incoming = str(transfer.to_caregiver_profile_id) == str(current_profile.id)
        outgoing = (
            str(transfer.from_caregiver_profile_id) == str(current_profile.id)
            or str(transfer.created_by_caregiver_id or "") == str(caregiver_id)
        )
        source_responsibility = db.query(CaregiverResponsibility).filter(
            CaregiverResponsibility.id == transfer.source_responsibility_id,
            CaregiverResponsibility.person_id == person_id,
        ).first()
        from_profile = db.query(CaregiverProfile).filter(
            CaregiverProfile.id == transfer.from_caregiver_profile_id,
            CaregiverProfile.person_id == person_id,
        ).first()
        to_profile = db.query(CaregiverProfile).filter(
            CaregiverProfile.id == transfer.to_caregiver_profile_id,
            CaregiverProfile.person_id == person_id,
        ).first()
        responsibility_title = (
            source_responsibility.responsibility_type
            if source_responsibility is not None
            else "Care responsibility"
        )
        # A transfer is stale if its own source snapshot is invalid OR the
        # linked responsibility has changed since the proposal was created.
        # Keep this base state before checking linked records; do not overwrite
        # a version mismatch after detecting it.
        is_stale = bool(transfer.stale_at) or source_responsibility is None or not transfer.source_fingerprint
        if transfer.related_record_type == "care_reminder" and transfer.related_record_id:
            linked_reminder = db.query(CareReminder).filter(
                CareReminder.id == transfer.related_record_id,
                CareReminder.person_id == person_id,
            ).first()
            if linked_reminder is None:
                is_stale = True
            else:
                responsibility_title = linked_reminder.title
                if _related_record_version_is_stale(transfer.source_snapshot, linked_reminder.version):
                    is_stale = True
        elif transfer.related_record_type == "open_loop" and transfer.related_record_id:
            linked_loop = db.query(OpenLoopRecord).filter(
                OpenLoopRecord.id == transfer.related_record_id,
                OpenLoopRecord.person_id == person_id,
            ).first()
            if linked_loop is None:
                is_stale = True
            else:
                responsibility_title = linked_loop.title
                if _related_record_version_is_stale(transfer.source_snapshot, linked_loop.version):
                    is_stale = True
        target_session_id = str(to_profile.session_caregiver_id) if to_profile and to_profile.session_caregiver_id else None
        target_access_active = bool(target_session_id and db.query(CaregiverAccessGrant.id).filter(
            CaregiverAccessGrant.person_id == person_id,
            CaregiverAccessGrant.caregiver_id == target_session_id,
            CaregiverAccessGrant.status == "active",
            CaregiverAccessGrant.revoked_at.is_(None),
            CaregiverAccessGrant.access_scope == "full_record",
        ).first())
        items.append({
            "id": str(transfer.id),
            "source": "responsibility_transfer",
            "source_id": str(transfer.id),
            "title": responsibility_title,
            "description": transfer.reason,
            "why": (
                "You accepted this responsibility transfer. Record completion of the handover so the sender can see that the operational transition is finished."
                if incoming and transfer.status == "accepted"
                else transfer.reason or (
                    "A caregiver has proposed transferring this responsibility. "
                    "The receiving caregiver must explicitly accept or decline."
                )
            ),
            "workflow_status": transfer.status,
            "can_accept": bool(incoming and transfer.status == "pending" and not is_stale and target_access_active and can_manage_responsibilities),
            "can_decline": bool(incoming and transfer.status == "pending" and not is_stale and target_access_active and can_manage_responsibilities),
            "can_complete_transfer": bool(incoming and transfer.status == "accepted" and transfer.accepted_by_caregiver_id == caregiver_id and transfer.completed_at is None and not is_stale and target_access_active and can_manage_responsibilities),
            "recipient_access_active": target_access_active,
            "attention_state": "awaiting_review" if is_stale else (
                "blocked_by_dependency" if outgoing and not target_access_active
                else "awaiting_acceptance" if incoming and transfer.status == "pending"
                else "in_progress" if incoming and transfer.status == "accepted"
                else "waiting_for_another_person"
            ),
            "assigned_caregiver_id": (
                str(to_profile.session_caregiver_id)
                if to_profile and to_profile.session_caregiver_id else None
            ),
            "assigned_caregiver_name": to_profile.name if to_profile else None,
            "ownership_status": (
                "assigned" if transfer.status == "accepted"
                else "pending_acceptance" if incoming else "waiting_for_acceptance"
            ),
            "owner_role": None,
            "owner_label": to_profile.name if to_profile else None,
            "from_caregiver_name": from_profile.name if from_profile else "Previous caregiver",
            "to_caregiver_name": to_profile.name if to_profile else "Caregiver",
            "due_at": None,
            "review_at": None,
            "priority": None,
            "missing_information": [],
            "dependency_blocked": False,
            "blocking_reason": (
                transfer.stale_reason or "This transfer needs review because its original responsibility may have changed."
            ) if is_stale else (
                "The receiving caregiver no longer has active full-record access. Restore access or create a new transfer after reviewing the assignment."
                if outgoing and not target_access_active else None
            ),
            "source_type": "caregiver_responsibility_transfer",
            "source_record_id": str(transfer.source_responsibility_id),
            "created_at": as_utc(transfer.created_at).isoformat() if transfer.created_at else None,
            "updated_at": as_utc(transfer.accepted_at or transfer.rejected_at or transfer.created_at).isoformat() if (transfer.accepted_at or transfer.rejected_at or transfer.created_at) else None,
            "version": None,
            "completion_rule": "Acceptance records the ownership change. The receiving caregiver must separately document completion of the handover; this does not complete the underlying care action.",
            "review_path": "/workspace/settings",
            "transfer_direction": "incoming" if incoming else "outgoing",
            "transfer_reason": transfer.reason,
            "transfer_related_record_type": transfer.related_record_type,
            "transfer_source_current": not is_stale,
        })

    def sort_key(item):
        due = (item.get("review_at") or item["due_at"]) if item.get("workflow_status") == "deferred" else item["due_at"]
        created = item["created_at"] or ""
        # Administrative ordering only: persisted deadlines/state and explicit
        # priority already persisted by the Open Loop lifecycle. This is not a clinical urgency calculation.
        state_order = {
            "overdue": 0,
            "due_today": 1,
            "due_soon": 2,
            "awaiting_review": 3,
            "waiting_for_another_person": 4,
            "awaiting_acceptance": 3,
            "blocked_by_missing_information": 5,
            "blocked_by_dependency": 6,
            "in_progress": 7,
        }
        item_priority_order = {"critical": 0, "high": 1, "normal": 2, "low": 3}
        return (
            state_order.get(item["attention_state"], 8),
            due is None,
            due or "",
            item_priority_order.get(item.get("priority"), 4),
            created,
            item["source"],
            item["id"],
        )

    items.sort(key=sort_key)
    page = items[offset:offset + limit]
    total = total_loops + total_queue_reminders + total_appointments + total_daily_care_reviews + total_document_reviews + total_companion_reviews + total_appointment_outcome_reviews + total_coverage_items + total_respite_handoffs + total_transfers + total_handoffs

    return {
        "items": page,
        "limit": limit,
        "offset": offset,
        "count": total,
        "has_more": offset + len(page) < total,
        "sources": {
            "open_loops": {"status": "available", "count": total_loops},
            "care_reminders": {"status": "available", "count": total_reminders, "represented_via_open_loops": len(linked_reminder_ids)},
            "responsibility_transfers": {
                "status": "available" if current_profile is not None else "unavailable",
                "count": total_transfers if current_profile is not None else None,
            },
            "appointment_follow_ups": {
                "status": "covered_via_open_loops",
                "count": loop_query.filter(OpenLoopRecord.source_type == "appointment_workspace_follow_up").count(),
            },
            "daily_care": {"status": "partially_available", "count": total_daily_care_reviews, "basis": "latest persisted analysis per active daily-care event with review, processing, or extraction-recovery work", "limitation": "Other actionable follow-ups must be persisted as Open Loops; ordinary care updates are not promoted to tasks."},
            "appointments": {"status": "available", "count": total_appointments, "basis": "scheduled timestamps, date-only appointments, and date-unknown records; no time is inferred"},
            "documents": {"status": "available", "count": total_document_reviews, "basis": "active uploaded document evidence without extraction plus latest persisted extraction/review state per evidence record"},
            "handoffs": {"status": "available", "count": total_handoffs, "incoming_count": total_incoming_handoffs, "outgoing_count": total_outgoing_handoffs},
            "accepted_companion_proposals": {"status": "covered_via_lcr", "count": accepted_companion_count, "limitation": "Accepted observations are persisted LCR assertions, not automatically actionable responsibilities. Any resulting follow-up must be represented by an Open Loop."},
            "companion_proposal_reviews": {"status": "available" if can_review_companion_proposals else "restricted", "count": total_companion_reviews if can_review_companion_proposals else None, "limitation": "Pending Companion observations require caregiver review and are never treated as accepted LCR facts." if can_review_companion_proposals else "This caregiver does not have conversation-review permission; Companion proposals are not exposed in this queue."},
            "appointment_outcome_reviews": {"status": "available" if can_review_appointment_outcomes else "restricted", "count": total_appointment_outcome_reviews if can_review_appointment_outcomes else None, "limitation": "Pending appointment outcome proposals require source-revision review; stale proposals remain visible but cannot be accepted until regenerated." if can_review_appointment_outcomes else "This caregiver does not have add-evidence permission; appointment outcome proposals are not exposed in this queue."},
            "appointment_coverage": {"status": "available", "count": total_coverage_items, "basis": "latest persisted coverage event per appointment, caregiver and coverage role; declined or withdrawn coverage remains visible for reassignment"},
            "respite_handoffs": {"status": "available", "count": total_respite_handoffs, "basis": "persisted respite request, acceptance, rejection, non-delivery and completion lifecycle"},
        },
        "generated_at": now.isoformat(),
        "display_timezone": caregiver_timezone,
        "timezone_configured": timezone_configured,
        "ordering": "attention_state_then_due_at_then_explicit_priority_then_created_at_source_id",
        "clinical_urgency_assessed": False,
    }


@router.get("/{loop_id}")
def get_loop(loop_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    loop = _get_scoped(db, person_id, caregiver_id, loop_id)
    deps = db.query(OpenLoopDependency).filter(
        OpenLoopDependency.dependent_id == loop.id, OpenLoopDependency.removed_at.is_(None)).all()
    blockers = []
    for dep in deps:
        prerequisite = _get_person_scoped(db, person_id, dep.prerequisite_id)
        if dep.mandatory and (prerequisite.status != "closed" or prerequisite.dependency_review_required):
            blockers.append({
                "id": prerequisite.id, "title": prerequisite.title,
                "status": prerequisite.status,
                "dependency_review_required": bool(prerequisite.dependency_review_required),
            })
    loop._mandatory_blockers = blockers
    loop_payload = _snapshot(loop)
    loop_payload.update(_healthcare_source_evidence_state(db, person_id, loop))
    return {"loop": loop_payload, "history": [
        {"id": e.id, "event_type": e.event_type, "before_state": e.before_state, "after_state": e.after_state,
         "evidence": e.evidence, "actor": e.actor, "created_at": e.created_at}
        for e in db.query(OpenLoopEvent).filter(OpenLoopEvent.loop_id == loop.id).order_by(OpenLoopEvent.created_at.asc()).limit(500).all()
    ], "dependencies": [{"prerequisite_id": d.prerequisite_id, "mandatory": d.mandatory} for d in deps]}


@router.patch("/{loop_id}")
def update_loop(loop_id: str, payload: LoopUpdate, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_responsibilities")
    # Serialize all state-changing edits with dependency graph transitions so
    # an update cannot validate against a prerequisite that is reopening.
    _lock_dependency_graph(db, person_id)
    loop = _get_scoped(db, person_id, caregiver_id, loop_id, for_update=True)
    replay = _replay_event(db, person_id, caregiver_id, loop_id, "updated", payload.idempotency_key, payload)
    if replay is not None:
        return replay
    if (
        payload.status is not None
        or payload.expected_version is not None
        or "assigned_caregiver_id" in payload.model_fields_set
    ):
        _require_expected_version(loop, payload.expected_version)
    before = _snapshot(loop)
    changes = payload.model_dump(exclude_unset=True)
    changes.pop("expected_version", None)
    evidence = changes.pop("evidence", [])
    _validate_source_evidence_references(db, person_id, evidence)
    key = changes.pop("idempotency_key", None)
    reason = changes.pop("reason", None)
    requested_status = changes.pop("status", None)
    if requested_status:
        if requested_status not in ALL_STATES: raise HTTPException(status_code=422, detail="Invalid lifecycle status")
        if requested_status == "deferred" and not (changes.get("review_at") or loop.review_at):
            raise HTTPException(status_code=422, detail="Deferral requires a timezone-aware review time so the system can resume it")
        if loop.status in TERMINAL_STATES:
            raise HTTPException(status_code=409, detail="Terminal loops must use the explicit reopening endpoint")
        if requested_status in {"closed", "cancelled"}:
            raise HTTPException(status_code=409, detail="Use the closure-verification or cancellation endpoint")
        if requested_status == "deferred" and not (changes.get("deferred_reason") or loop.deferred_reason):
            raise HTTPException(status_code=422, detail="Deferral requires an auditable reason")
        if requested_status == "blocked":
            # A caregiver/source-review block is distinct from a dependency
            # block, even when the record also has dependency edges.
            loop.dependency_blocked = False
        else:
            mandatory_edges = db.query(OpenLoopDependency).filter(
                OpenLoopDependency.person_id == person_id,
                OpenLoopDependency.dependent_id == loop.id,
                OpenLoopDependency.removed_at.is_(None),
                OpenLoopDependency.mandatory.is_(True),
            ).all()
            unresolved_prerequisite = any(
                (
                    _get_person_scoped(db, person_id, edge.prerequisite_id).status != "closed"
                    or _get_person_scoped(db, person_id, edge.prerequisite_id).dependency_review_required
                )
                for edge in mandatory_edges
            )
            if unresolved_prerequisite:
                raise HTTPException(status_code=409, detail="A mandatory prerequisite is still open. This matter cannot be moved out of blocked status yet.")
            loop.dependency_blocked = False
        loop.status = requested_status
    if "assigned_caregiver_id" in changes:
        _validate_assigned_caregiver(db, person_id, changes["assigned_caregiver_id"])
        if changes["assigned_caregiver_id"] and str(changes["assigned_caregiver_id"]) != str(caregiver_id):
            raise HTTPException(
                status_code=409,
                detail="Direct assignment to another caregiver is not permitted. Use the explicit assignment-acceptance workflow.",
            )
    if "deadline_at" in changes:
        deadline = _utc(changes["deadline_at"])
        if deadline and not (changes.get("deadline_source") or loop.deadline_source):
            raise HTTPException(status_code=422, detail="A deadline requires an explicit source")
        loop.deadline_at = deadline
    if "review_at" in changes:
        loop.review_at = _utc(changes.pop("review_at"))
    if changes.get("deadline_source") is not None and changes["deadline_source"] not in {"explicit_user", "recorded_commitment", "system_policy"}:
        raise HTTPException(status_code=422, detail="Invalid deadline source")
    for field, value in changes.items():
        if field != "deadline_at":
            setattr(loop, field, value)
    if "assigned_caregiver_id" in changes:
        existing_context = db.query(OpenLoopIntelligence).filter(
            OpenLoopIntelligence.person_id == person_id,
            OpenLoopIntelligence.loop_id == loop.id,
        ).with_for_update().first()
        if existing_context is not None:
            seed_task_context_contract(
                db,
                loop=loop,
                caregiver_id=caregiver_id,
                context_refs=[],
                expectations=list(existing_context.expectations or []),
                context_note=existing_context.context_note or "",
                change_reason=(
                    "Caregiver explicitly accepted ownership of this open responsibility."
                    if changes["assigned_caregiver_id"] == caregiver_id
                    else "The open responsibility was explicitly returned to the unassigned queue."
                ),
                owner_caregiver_id=caregiver_id if changes["assigned_caregiver_id"] == caregiver_id else None,
                clear_owner=changes["assigned_caregiver_id"] is None,
            )
    if requested_status == "deferred" and not reason and not loop.deferred_reason:
        raise HTTPException(status_code=422, detail="Deferral reason is required")
    if requested_status == "deferred" and reason:
        loop.deferred_reason = reason
    if requested_status == "review_abandoned" and not reason:
        raise HTTPException(status_code=422, detail="Abandonment review requires a reason")
    if requested_status == "review_abandoned":
        loop.inactive_since = loop.updated_at
    if reason:
        evidence = [*evidence, {"kind": "human_reason", "text": reason}]
    _reassess(db, loop)
    _audit(db, loop, "updated", before, evidence, key)
    db.commit()
    db.refresh(loop)
    return _snapshot(loop)


@router.post("/{loop_id}/delegate", status_code=201)
def delegate_open_loop(loop_id: str, payload: LoopDelegate, request: Request, db: Session = Depends(get_db)):
    """Create an explicit, recipient-accepted transfer for an assigned open loop."""
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_responsibilities")
    _lock_dependency_graph(db, person_id)
    loop = _get_scoped(db, person_id, caregiver_id, loop_id, for_update=True)
    existing_event = db.query(OpenLoopEvent).filter(
        OpenLoopEvent.person_id == person_id,
        OpenLoopEvent.idempotency_key == payload.idempotency_key,
    ).first()
    request_fingerprint = _request_fingerprint({
        "loop_id": loop.id,
        "to_caregiver_id": payload.to_caregiver_id,
        "reason": payload.reason.strip(),
        "expected_version": payload.expected_version,
    })
    if existing_event is not None:
        prior_fingerprint = (existing_event.after_state or {}).get("request_fingerprint")
        if existing_event.event_type != "delegation_requested" or prior_fingerprint != request_fingerprint:
            raise HTTPException(status_code=409, detail="This idempotency key was already used for a different follow-up action.")
        prior_transfer_id = (existing_event.after_state or {}).get("transfer_id")
        prior_transfer = db.query(CaregiverResponsibilityTransfer).filter(
            CaregiverResponsibilityTransfer.id == prior_transfer_id,
            CaregiverResponsibilityTransfer.person_id == person_id,
        ).first()
        if prior_transfer is None:
            raise HTTPException(status_code=409, detail="The original delegation request could not be recovered.")
        return {"id": prior_transfer.id, "status": prior_transfer.status, "related_record_type": "open_loop", "related_record_id": loop.id, "idempotent_replay": True}
    _require_expected_version(loop, payload.expected_version)
    if loop.status in TERMINAL_STATES:
        raise HTTPException(status_code=409, detail="A closed or cancelled follow-up cannot be delegated.")
    unassigned_proposal = loop.assigned_caregiver_id is None
    stale_assignment_recovery = False
    assigned_owner_id = str(loop.assigned_caregiver_id or "")
    if not unassigned_proposal and assigned_owner_id != str(caregiver_id):
        active_owner_grant = db.query(CaregiverAccessGrant.id).filter(
            CaregiverAccessGrant.person_id == person_id,
            CaregiverAccessGrant.caregiver_id == assigned_owner_id,
            CaregiverAccessGrant.status == "active",
            CaregiverAccessGrant.revoked_at.is_(None),
            CaregiverAccessGrant.access_scope == "full_record",
        ).first()
        if active_owner_grant is not None:
            raise HTTPException(status_code=409, detail="The assigned caregiver still has active full-record access. Ask that caregiver to delegate, or review their access before changing ownership.")
        stale_assignment_recovery = True
    if str(payload.to_caregiver_id) == str(caregiver_id):
        raise HTTPException(status_code=422, detail="Choose another authorised caregiver.")


    current_profile = db.query(CaregiverProfile).filter(
        CaregiverProfile.person_id == person_id,
        CaregiverProfile.session_caregiver_id == caregiver_id,
    ).first()
    target = db.query(CaregiverProfile).filter(
        CaregiverProfile.person_id == person_id,
        CaregiverProfile.session_caregiver_id == payload.to_caregiver_id,
    ).first()
    if current_profile is None or target is None:
        raise HTTPException(status_code=404, detail="The current or receiving caregiver profile was not found.")
    from_profile = current_profile
    if stale_assignment_recovery:
        from_profile = db.query(CaregiverProfile).filter(
            CaregiverProfile.person_id == person_id,
            CaregiverProfile.session_caregiver_id == assigned_owner_id,
        ).first()
        if from_profile is None:
            raise HTTPException(status_code=409, detail="The previous caregiver assignment has no recoverable ownership profile. Review the responsibility before reassigning it.")
    target_grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id == payload.to_caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
        CaregiverAccessGrant.access_scope == "full_record",
    ).first()
    if target_grant is None:
        raise HTTPException(status_code=403, detail="The receiving caregiver does not have active full-record access.")
    require_caregiver_permission(db, person_id, payload.to_caregiver_id, "view_lcr")
    require_caregiver_permission(db, person_id, payload.to_caregiver_id, "manage_responsibilities")
    pending = db.query(CaregiverResponsibilityTransfer).filter(
        CaregiverResponsibilityTransfer.person_id == person_id,
        CaregiverResponsibilityTransfer.related_record_type == "open_loop",
        CaregiverResponsibilityTransfer.related_record_id == loop.id,
        CaregiverResponsibilityTransfer.status == "pending",
    ).first()
    if pending is not None:
        raise HTTPException(status_code=409, detail="This follow-up already has a delegation awaiting acceptance.")
    now = datetime.now(timezone.utc)
    source_provenance = (
        f"Unassigned open-loop assignment proposal {loop.id}; proposer attribution only."
        if unassigned_proposal
        else (
            f"Recovery delegation from stale caregiver assignment on open loop {loop.id}; "
            f"requested by caregiver {caregiver_id}; no completion is implied."
            if stale_assignment_recovery
            else f"Delegation source is the explicitly assigned open loop {loop.id}; no completion is implied."
        )
    )
    source_status = ResponsibilityStatus.UNASSIGNED if unassigned_proposal else ResponsibilityStatus.ACTIVE
    source_assignment = (
        "unassigned_open_loop_proposal" if unassigned_proposal
        else "open_loop_stale_assignment_recovery" if stale_assignment_recovery
        else "open_loop_delegation"
    )
    source = db.query(CaregiverResponsibility).filter(
        CaregiverResponsibility.person_id == person_id,
        CaregiverResponsibility.caregiver_id == from_profile.id,
        CaregiverResponsibility.assignment_source == source_assignment,
        CaregiverResponsibility.provenance == source_provenance,
        CaregiverResponsibility.status == source_status,
    ).with_for_update().first()
    if source is None:
        source = CaregiverResponsibility(
            person_id=person_id,
            caregiver_id=from_profile.id,
            responsibility_type=loop.loop_type,
            scope=f"{loop.title}\\n{loop.description}",
            effective_start=now,
            status=source_status,
            acceptance_status=(
                ResponsibilityAcceptanceStatus.UNCONFIRMED
                if unassigned_proposal else ResponsibilityAcceptanceStatus.UNKNOWN
            ),
            assignment_source=source_assignment,
            is_joint=False,
            provenance=source_provenance,
        )
        db.add(source)
        db.flush()

    def normalized(value):
        if value is None:
            return None
        enum_value = getattr(value, "value", None)
        if enum_value is not None:
            return str(enum_value)
        if hasattr(value, "isoformat"):
            return value.isoformat()
        return value

    snapshot_fields = (
        "id", "person_id", "caregiver_id", "responsibility_type", "scope",
        "effective_start", "effective_end", "status", "acceptance_status",
        "assignment_source", "is_joint", "joint_with_caregiver_id",
        "schedule_pattern", "provenance", "version", "updated_at",
    )
    source_snapshot = {field: normalized(getattr(source, field, None)) for field in snapshot_fields}
    source_fingerprint = hashlib.sha256(json.dumps(
        source_snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")).hexdigest()
    source_snapshot["related_record_version"] = int(loop.version or 1)
    transfer = CaregiverResponsibilityTransfer(
        person_id=person_id,
        source_responsibility_id=source.id,
        from_caregiver_profile_id=from_profile.id,
        to_caregiver_profile_id=target.id,
        created_by_caregiver_id=caregiver_id,
        related_record_type="open_loop",
        related_record_id=loop.id,
        reason=payload.reason.strip(),
        status="pending",
        source_snapshot=source_snapshot,
        source_fingerprint=source_fingerprint,
    )
    db.add(transfer)
    db.flush()
    before = _snapshot(loop)
    db.add(OpenLoopEvent(
        loop_id=loop.id,
        person_id=person_id,
        caregiver_id=caregiver_id,
        event_type="delegation_requested",
        before_state=before,
        after_state={
            "transfer_id": transfer.id,
            "from_caregiver_id": from_profile.session_caregiver_id,
            "requested_by_caregiver_id": caregiver_id,
            "to_caregiver_id": payload.to_caregiver_id,
            "status": "pending_acceptance",
            "request_fingerprint": request_fingerprint,
        },
        evidence=[{"type": "caregiver_responsibility_transfer", "transfer_id": transfer.id}],
        idempotency_key=payload.idempotency_key,
        actor=caregiver_id,
    ))
    db.commit()
    return {
        "id": transfer.id,
        "status": transfer.status,
        "related_record_type": "open_loop",
        "related_record_id": loop.id,
        "to_caregiver_id": payload.to_caregiver_id,
        "idempotent_replay": False,
    }


@router.post("/{loop_id}/responses")
def record_response(loop_id: str, payload: EvidenceAction, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_responsibilities")
    loop = _get_scoped(db, person_id, caregiver_id, loop_id, for_update=True)
    replay = _replay_event(db, person_id, caregiver_id, loop_id, "response_recorded", payload.idempotency_key, payload)
    if replay is not None:
        return replay
    if payload.expected_version is not None:
        _require_expected_version(loop, payload.expected_version)
    if loop.loop_type not in {"awaiting_response", "professional_input", "follow_up"}:
        raise HTTPException(status_code=409, detail="This loop type does not accept a response event")
    _validate_source_evidence_references(db, person_id, payload.evidence, required=loop.loop_type == "professional_input")
    if loop.loop_type == "professional_input":
        # Import lazily: database.py registers the Open Loop ORM during startup,
        # while app.models.care imports database.Base. A module-level import here
        # creates a care -> database -> open_loops -> care circular import.
        from app.models.care import Evidence

        if not payload.evidence:
            raise HTTPException(status_code=422, detail="Professional input requires source evidence; caregiver text alone cannot establish it")
        evidence_ids = {
            str(item.get("evidence_id", "")).strip()
            for item in payload.evidence
            if isinstance(item, dict) and str(item.get("evidence_id", "")).strip()
        }
        if not evidence_ids:
            raise HTTPException(
                status_code=422,
                detail="Professional input must reference an existing care-record evidence ID; caregiver notes alone are not source evidence",
            )
        verified_ids = {
            row.id for row in db.query(Evidence).filter(
                Evidence.person_id == person_id,
                Evidence.id.in_(evidence_ids),
                Evidence.evidence_status.is_(None) | ~Evidence.evidence_status.in_(RETIRED_EVIDENCE_STATUSES),
            ).all()
        }
        if verified_ids != evidence_ids:
            # Do not reveal whether an unrecognized evidence ID belongs to another person.
            raise HTTPException(status_code=404, detail="Referenced source evidence was not found in this care record")
    before = _snapshot(loop)
    response_outcome = payload.response_outcome or "response_received"
    recorded_response = {
        "text": payload.text,
        "evidence": payload.evidence,
        "response_outcome": response_outcome,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "reported_by": "session_caregiver",
        "independently_verified": False,
    }
    loop.response_evidence = [*(loop.response_evidence or []), recorded_response]
    loop.last_contact_at = datetime.now(timezone.utc)
    if response_outcome == "callback_promised":
        # A callback promise is an intermediate reported response, not a completed
        # follow-up or confirmed appointment. Keep the same loop waiting on the
        # external party and preserve the caregiver's report as its provenance.
        loop.status = "waiting"
    else:
        loop.status = "open"
    _reassess(db, loop)
    _audit(db, loop, "response_recorded", before, payload.evidence, payload.idempotency_key)
    db.commit()
    db.refresh(loop)
    return _snapshot(loop)


@router.post("/{loop_id}/actions")
def record_action(loop_id: str, payload: EvidenceAction, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_responsibilities")
    loop = _get_scoped(db, person_id, caregiver_id, loop_id, for_update=True)
    replay = _replay_event(db, person_id, caregiver_id, loop_id, "action_recorded", payload.idempotency_key, payload)
    if replay is not None:
        return replay
    if payload.expected_version is not None:
        _require_expected_version(loop, payload.expected_version)
    _validate_source_evidence_references(db, person_id, payload.evidence)
    before = _snapshot(loop)
    loop.action_evidence = [*(loop.action_evidence or []), {"text": payload.text, "evidence": payload.evidence, "recorded_at": datetime.now(timezone.utc).isoformat()}]
    _reassess(db, loop)
    _audit(db, loop, "action_recorded", before, payload.evidence, payload.idempotency_key)
    try:
        db.commit()
    except IntegrityError:
        # Another request may commit this idempotency key after the first replay
        # lookup. Roll back the losing mutation and return the committed winner.
        db.rollback()
        if payload.idempotency_key:
            replay = _replay_event(
                db, person_id, caregiver_id, loop_id,
                "action_recorded", payload.idempotency_key, payload,
            )
            if replay is not None:
                return replay
        raise HTTPException(
            status_code=409,
            detail="Concurrent Open Loop mutation conflicted; retry with the same idempotency key",
        )
    db.refresh(loop)
    return _snapshot(loop)


@router.post("/{loop_id}/reconcile")
def reconcile_contradiction(loop_id: str, payload: EvidenceAction, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_responsibilities")
    loop = _get_scoped(db, person_id, caregiver_id, loop_id, for_update=True)
    replay = _replay_event(db, person_id, caregiver_id, loop_id, "contradiction_reconciled", payload.idempotency_key, payload)
    if replay is not None:
        return replay
    if payload.expected_version is not None:
        _require_expected_version(loop, payload.expected_version)
    if loop.loop_type != "contradiction":
        raise HTTPException(status_code=409, detail="Only contradiction loops can be reconciled")
    if not payload.evidence:
        raise HTTPException(status_code=422, detail="Reconciliation requires supporting evidence")
    _validate_source_evidence_references(db, person_id, payload.evidence, required=True)
    before = _snapshot(loop)
    reconciliation = {
        "kind": "explicit_reconciliation",
        "decision": payload.text,
        "evidence": payload.evidence,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "verification_basis": "caregiver_attestation_with_persisted_source_link",
        "semantic_grounding_status": "not_automatically_verified",
        "interpretation_limit": "Persisted source linkage and caregiver review do not automatically establish semantic entailment or prove which account is true.",
    }
    loop.outcome_evidence = [*(loop.outcome_evidence or []), reconciliation]
    loop.outcome_status = "outcome_reported"
    _audit(db, loop, "contradiction_reconciled", before, payload.evidence, payload.idempotency_key)
    db.commit()
    db.refresh(loop)
    return _snapshot(loop)

@router.post("/{loop_id}/outcomes")
def record_outcome(loop_id: str, payload: EvidenceAction, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_responsibilities")
    loop = _get_scoped(db, person_id, caregiver_id, loop_id, for_update=True)
    replay = _replay_event(db, person_id, caregiver_id, loop_id, "outcome_reported", payload.idempotency_key, payload)
    if replay is not None:
        return replay
    if payload.expected_version is not None:
        _require_expected_version(loop, payload.expected_version)
    _validate_source_evidence_references(db, person_id, payload.evidence)
    before = _snapshot(loop)
    loop.outcome_evidence = [*(loop.outcome_evidence or []), {"text": payload.text, "evidence": payload.evidence, "recorded_at": datetime.now(timezone.utc).isoformat()}]
    loop.outcome_status = "outcome_reported"
    _audit(db, loop, "outcome_reported", before, payload.evidence, payload.idempotency_key)
    db.commit()
    db.refresh(loop)
    return _snapshot(loop)


@router.post("/{loop_id}/verify-outcome")
def verify_outcome(loop_id: str, payload: EvidenceAction, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_responsibilities")
    loop = _get_scoped(db, person_id, caregiver_id, loop_id, for_update=True)
    replay = _replay_event(db, person_id, caregiver_id, loop_id, "outcome_attested", payload.idempotency_key, payload)
    if replay is not None:
        return replay
    if payload.expected_version is not None:
        _require_expected_version(loop, payload.expected_version)
    if not payload.evidence or not (loop.verification_rule or payload.verification_rule):
        raise HTTPException(status_code=409, detail="Outcome verification requires source evidence and an explicit verification rule")
    _validate_source_evidence_references(db, person_id, payload.evidence, required=True)
    before = _snapshot(loop)
    loop.verification_rule = loop.verification_rule or payload.verification_rule
    loop.outcome_evidence = [*(loop.outcome_evidence or []), {
        "text": payload.text,
        "evidence": payload.evidence,
        "verification_rule": loop.verification_rule,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "verification_basis": "caregiver_attestation_with_persisted_source_link",
        "semantic_grounding_status": "not_automatically_verified",
        "interpretation_limit": "Persisted source linkage verifies record existence and scope; it does not automatically establish semantic entailment, prove which account is true, or establish that an action caused the outcome.",
    }]
    loop.outcome_status = "outcome_reported"
    _audit(
        db, loop, "outcome_attested", before, payload.evidence, payload.idempotency_key,
        event_context={"submitted_verification_rule": payload.verification_rule},
    )
    db.commit()
    db.refresh(loop)
    return _snapshot(loop)


@router.post("/{loop_id}/corroborate-outcome")
def corroborate_outcome(loop_id: str, payload: EvidenceAction, request: Request, db: Session = Depends(get_db)):
    """Record a caregiver-reviewed independent source relationship for an outcome.

    This verifies that an explicit, same-person, pair-level lineage assessment exists.
    It does not infer semantic entailment, truth, or causation from source linkage.
    """
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_responsibilities")
    loop = _get_scoped(db, person_id, caregiver_id, loop_id, for_update=True)
    replay = _replay_event(db, person_id, caregiver_id, loop_id, "outcome_corroborated", payload.idempotency_key, payload)
    if replay is not None:
        return replay
    if payload.expected_version is not None:
        _require_expected_version(loop, payload.expected_version)
    if not payload.verification_rule and not loop.verification_rule:
        raise HTTPException(status_code=409, detail="Outcome corroboration requires an explicit verification rule")
    evidence_ids = _validate_source_evidence_references(db, person_id, payload.evidence, required=True)
    if len(evidence_ids) != 2:
        raise HTTPException(status_code=422, detail="Independent corroboration requires exactly two distinct persisted source evidence IDs")
    from app.models.care_continuity import EvidenceSourceRelationship
    a, b = sorted(evidence_ids)
    pair_relationships = db.query(EvidenceSourceRelationship).filter(
        EvidenceSourceRelationship.person_id == person_id,
        EvidenceSourceRelationship.scope_type == "evidence_pair",
        EvidenceSourceRelationship.scope_id == "",
        or_(
            and_(EvidenceSourceRelationship.source_evidence_id == a, EvidenceSourceRelationship.related_evidence_id == b),
            and_(EvidenceSourceRelationship.source_evidence_id == b, EvidenceSourceRelationship.related_evidence_id == a),
        ),
    ).all()
    # The explicit review row is not the whole provenance boundary. Check the
    # bounded same-person parent/source/transfer/document lineage as well.
    from app.services.evidence_lineage import build_evidence_lineage, load_evidence_lineage_scope
    lineage_scope = load_evidence_lineage_scope(
        db, person_id, [a, b], max_depth=12, max_nodes=250, max_relationships=450,
    )
    loaded_lineage_ids = {
        str(getattr(item, "id", "") or "")
        for item in lineage_scope.get("evidence_rows", [])
    }
    if (
        lineage_scope.get("unavailable")
        or lineage_scope.get("truncated")
        or lineage_scope.get("has_more")
        or not {a, b}.issubset(loaded_lineage_ids)
    ):
        raise HTTPException(
            status_code=409,
            detail="The source history could not be checked completely. Independent corroboration remains unverified.",
        )
    lineage_by_id, lineage_independence = build_evidence_lineage(
        lineage_scope["evidence_rows"],
        lineage_scope["relationships"],
        [a, b],
    )
    same_persisted_origin = bool(
        lineage_by_id.get(a) and lineage_by_id.get(a) == lineage_by_id.get(b)
    )
    pair_independence_conflict = (
        lineage_independence.get(a) == "independence_conflict"
        and lineage_independence.get(b) == "independence_conflict"
    )
    shared_origin_statuses = {"shared_origin", "copied_or_same_origin", "dependent", "not_independent"}
    shared_origin_types = {"same_origin", "copied_from", "forwarded_from", "derived_from"}
    has_shared_origin_review = same_persisted_origin or pair_independence_conflict or any(
        str(item.source_independence_status or "").strip().casefold() in shared_origin_statuses
        or str(item.relationship_type or "").strip().casefold().replace("-", "_").replace(" ", "_") in shared_origin_types
        or item.origin_group_key is not None
        for item in pair_relationships
    )
    independent_reviews = [
        item for item in pair_relationships
        if str(item.relationship_type or "").strip().casefold() in {"corroborates", "independently_corroborates"}
        and str(item.source_independence_status or "").strip().casefold()
            in {"independent", "independent_source", "independently_observed"}
        and item.origin_group_key is None
    ]
    if has_shared_origin_review and independent_reviews:
        raise HTTPException(
            status_code=409,
            detail="Source reviews disagree about whether these reports are independent. Review the source relationship before verifying this outcome.",
        )
    if has_shared_origin_review:
        raise HTTPException(
            status_code=409,
            detail="These sources share an original source and cannot be counted as independent corroboration.",
        )
    relationship = independent_reviews[0] if independent_reviews else None
    if relationship is None:
        raise HTTPException(status_code=409, detail="No caregiver-reviewed independent corroboration relationship exists for these two sources")
    before = _snapshot(loop)
    loop.verification_rule = loop.verification_rule or payload.verification_rule
    loop.outcome_evidence = [*(loop.outcome_evidence or []), {
        "kind": "independent_source_corroboration_assessment",
        "text": payload.text,
        "evidence": payload.evidence,
        "verification_rule": loop.verification_rule,
        "source_relationship_id": relationship.id,
        "source_independence_status": relationship.source_independence_status,
        "assessment_basis": "persisted_caregiver_reviewed_independent_evidence_pair",
        "semantic_grounding_status": "not_automatically_verified",
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "interpretation_limit": "The care record contains a caregiver-reviewed independent-source relationship for this pair. This does not automatically establish that either source semantically entails the outcome, that either source is true, or that an action caused the outcome.",
    }]
    loop.outcome_status = "outcome_verified"
    _audit(
        db, loop, "outcome_corroborated", before, payload.evidence, payload.idempotency_key,
        event_context={"submitted_verification_rule": payload.verification_rule},
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        replay = _replay_event(db, person_id, caregiver_id, loop_id, "outcome_corroborated", payload.idempotency_key, payload)
        if replay is not None:
            return replay
        raise HTTPException(status_code=409, detail="Concurrent outcome corroboration conflicted; retry with the same idempotency key")
    db.refresh(loop)
    return _snapshot(loop)


@router.post("/{loop_id}/close")
def close_loop(loop_id: str, payload: EvidenceAction, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_responsibilities")
    _lock_dependency_graph(db, person_id)
    loop = _get_scoped(db, person_id, caregiver_id, loop_id, for_update=True)
    replay = _replay_event(db, person_id, caregiver_id, loop_id, "closure_verified", payload.idempotency_key, payload)
    if replay is not None:
        return {"accepted": True, "verification": "verified", "loop": replay}
    _require_expected_version(loop, payload.expected_version)
    if loop.status in TERMINAL_STATES:
        raise HTTPException(status_code=409, detail="Loop is already terminal")
    # When a caregiver has configured a Task + Context + Expectations contract,
    # closure must satisfy that contract. Existing legacy loops remain operable
    # while the framework is adopted; configured expectations are never bypassed.
    intelligence = db.query(OpenLoopIntelligence).filter(
        OpenLoopIntelligence.person_id == person_id,
        OpenLoopIntelligence.loop_id == loop.id,
    ).with_for_update().first()
    if intelligence is not None:
        expectations = intelligence.expectations or []
        # The generic default is a continuity contract, not a clinical target.
        # It can be satisfied only by the caregiver's explicit verified outcome
        # transition plus persisted, current source evidence supplied at closure.
        if (
            len(expectations) == 1
            and isinstance(expectations[0], dict)
            and expectations[0].get("system_default") is True
        ):
            has_recorded_response = loop.loop_type in {"professional_input", "awaiting_response"} and bool(loop.response_evidence)
            if loop.outcome_status != "outcome_verified" and not has_recorded_response:
                raise HTTPException(
                    status_code=409,
                    detail="Record and verify the actual outcome before closing this responsibility.",
                )
            default_evidence_ids = _validate_source_evidence_references(
                db, person_id, payload.evidence, required=False,
            )
            for response in loop.response_evidence or []:
                if not isinstance(response, dict):
                    continue
                for source in response.get("evidence") or []:
                    if isinstance(source, dict) and isinstance(source.get("evidence_id"), str):
                        default_evidence_ids.add(source["evidence_id"].strip())
            for action in loop.action_evidence or []:
                if not isinstance(action, dict):
                    continue
                for source in action.get("evidence") or []:
                    if isinstance(source, dict) and isinstance(source.get("evidence_id"), str):
                        default_evidence_ids.add(source["evidence_id"].strip())
            for outcome in loop.outcome_evidence or []:
                if not isinstance(outcome, dict):
                    continue
                for source in outcome.get("evidence") or []:
                    if isinstance(source, dict) and isinstance(source.get("evidence_id"), str):
                        default_evidence_ids.add(source["evidence_id"].strip())
            if not default_evidence_ids:
                raise HTTPException(
                    status_code=409,
                    detail="This responsibility needs a saved care-record source supporting the recorded action or outcome before closure.",
                )
            default_evidence_ids = _validate_source_evidence_references(
                db, person_id,
                [{"evidence_id": evidence_id} for evidence_id in sorted(default_evidence_ids)],
                required=True,
            )
            default_rows = db.query(Evidence).filter(
                Evidence.person_id == person_id,
                Evidence.id.in_(sorted(default_evidence_ids)),
            ).all()
            if any(
                str(source.evidence_status or "active").casefold() in RETIRED_EVIDENCE_STATUSES
                for source in default_rows
            ):
                raise HTTPException(status_code=409, detail="A retired source cannot support this responsibility's outcome.")
            default_reviews = db.query(EvidenceReviewRecord).filter(
                EvidenceReviewRecord.person_id == person_id,
                EvidenceReviewRecord.evidence_id.in_(sorted(default_evidence_ids)),
                EvidenceReviewRecord.review_type.in_(("quality", "reliability")),
            ).all()
            if blocked_by_latest_source_reviews(default_reviews, default_evidence_ids):
                raise HTTPException(status_code=409, detail="A source supporting this responsibility has an adverse latest review.")
            verified_expectation = {
                key: value for key, value in expectations[0].items()
                if key != "system_default"
            }
            verified_expectation.update({
                "status": "satisfied",
                "evidence_ids": sorted(default_evidence_ids),
                "rationale": None,
            })
            intelligence.expectations = [verified_expectation]
            intelligence.revision += 1
            intelligence.updated_at = datetime.now(timezone.utc)
            db.add(OpenLoopIntelligenceRevision(
                person_id=person_id,
                loop_id=loop.id,
                intelligence_id=intelligence.id,
                caregiver_id=caregiver_id,
                revision=intelligence.revision,
                change_reason="Caregiver explicitly verified the responsibility outcome with current saved care-record evidence.",
                snapshot={
                    "task_statement": intelligence.task_statement,
                    "context_note": intelligence.context_note,
                    "context_refs": intelligence.context_refs or [],
                    "expectations": intelligence.expectations,
                    "owner_caregiver_id": intelligence.owner_caregiver_id,
                    "due_at": intelligence.due_at.isoformat() if intelligence.due_at else None,
                    "revision": intelligence.revision,
                },
                created_at=intelligence.updated_at,
            ))
            db.flush()
            expectations = intelligence.expectations
        supported = [
            item for item in expectations
            if isinstance(item, dict)
            and item.get("status") == "satisfied"
            and isinstance(item.get("evidence_ids"), list)
            and bool(item.get("evidence_ids"))
        ]
        unresolved = [
            item for item in expectations
            if not isinstance(item, dict)
            or item.get("status") not in {"satisfied", "not_applicable"}
        ]
        if not expectations or not supported or unresolved:
            raise HTTPException(
                status_code=409,
                detail="The intended outcome is not yet supported by the saved care-record evidence. Review the outstanding expectations before closing this care matter.",
            )
        for expectation in supported:
            evidence_ids = [str(value) for value in expectation.get("evidence_ids", [])]
            _validate_source_evidence_references(
                db, person_id,
                [{"evidence_id": evidence_id} for evidence_id in evidence_ids],
                required=True,
            )
            supporting_rows = db.query(Evidence).filter(
                Evidence.person_id == person_id,
                Evidence.id.in_(evidence_ids),
            ).all()
            if any(
                str(source.evidence_status or "active").casefold() in RETIRED_EVIDENCE_STATUSES
                for source in supporting_rows
            ):
                raise HTTPException(
                    status_code=409,
                    detail="A source supporting this outcome is no longer available. Review the current care record before closing.",
                )
            supporting_reviews = db.query(EvidenceReviewRecord).filter(
                EvidenceReviewRecord.person_id == person_id,
                EvidenceReviewRecord.evidence_id.in_(evidence_ids),
                EvidenceReviewRecord.review_type.in_(("quality", "reliability")),
            ).all()
            if blocked_by_latest_source_reviews(supporting_reviews, evidence_ids):
                raise HTTPException(
                    status_code=409,
                    detail="A source supporting this outcome has an adverse latest review. Replace it with current supporting evidence before closing.",
                )
    blockers = db.query(OpenLoopDependency).filter(
        OpenLoopDependency.dependent_id == loop.id, OpenLoopDependency.removed_at.is_(None),
        OpenLoopDependency.mandatory.is_(True)).all()
    for dep in blockers:
        prerequisite = _get_person_scoped(db, person_id, dep.prerequisite_id)
        if prerequisite.status != "closed" or prerequisite.dependency_review_required:
            raise HTTPException(status_code=409, detail="A mandatory prerequisite must be verified closed and not awaiting dependency review; cancellation does not satisfy dependencies")
    if not payload.evidence:
        raise HTTPException(status_code=409, detail="Closure requires evidence")
    _validate_source_evidence_references(db, person_id, payload.evidence)
    if loop.loop_type in {"awaiting_response", "professional_input"} and not loop.response_evidence:
        raise HTTPException(status_code=409, detail="A response must be recorded before closure")
    if loop.loop_type == "professional_input" and not any(
        isinstance(item, dict) and any(
            isinstance(source, dict) and source.get("evidence_id")
            for source in (item.get("evidence") or [])
        )
        for item in (loop.response_evidence or [])
    ):
        raise HTTPException(status_code=409, detail="Professional input has not been substantiated by an existing care-record source")
    if loop.loop_type == "missing_information" and (loop.missing_information or loop.outcome_status != "outcome_verified"):
        raise HTTPException(status_code=409, detail="Required information must be obtained, validated, and recorded as a verified outcome")
    has_recorded_reconciliation = any(
        isinstance(item, dict) and item.get("kind") == "explicit_reconciliation"
        for item in (loop.outcome_evidence or [])
    )
    if loop.loop_type == "contradiction" and (
        loop.outcome_status != "outcome_verified" or not has_recorded_reconciliation
    ):
        raise HTTPException(
            status_code=409,
            detail="Contradiction closure requires a previously recorded, verified reconciliation and closure evidence",
        )
    if loop.outcome_status != "outcome_verified" and loop.loop_type in {"pending_action", "pending_decision", "deferred_decision", "unconfirmed_outcome", "follow_up", "unresolved_concern", "missing_information", "contradiction"}:
        raise HTTPException(status_code=409, detail="This loop requires a verified outcome before closure")
    before = _snapshot(loop)
    loop.status = "closed"
    loop.dependency_blocked = False
    loop.dependency_review_required = False
    loop.closure_evidence = payload.evidence
    loop.closure_result = "verified"
    loop.closure_actor = "session_caregiver"
    loop.closed_at = datetime.now(timezone.utc)
    _reassess(db, loop)

    # Reconcile the complete downstream graph in this same transaction.
    _reconcile_dependency_descendants(db, person_id, caregiver_id, loop.id)

    _audit(
        db, loop, "closure_verified", before, payload.evidence, payload.idempotency_key,
        event_context={"closure_note": payload.text},
    )
    db.commit()
    db.refresh(loop)
    return {"accepted": True, "verification": "verified", "loop": _snapshot(loop)}


@router.post("/{loop_id}/cancel")
def cancel_loop(loop_id: str, payload: EvidenceAction, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_responsibilities")
    _lock_dependency_graph(db, person_id)
    loop = _get_scoped(db, person_id, caregiver_id, loop_id, for_update=True)
    replay = _replay_event(db, person_id, caregiver_id, loop_id, "cancelled", payload.idempotency_key, payload)
    if replay is not None:
        return {"accepted": True, "verification": "cancelled_not_resolved", "loop": replay}
    _require_expected_version(loop, payload.expected_version)
    if loop.status in TERMINAL_STATES:
        raise HTTPException(status_code=409, detail="Loop is already terminal")
    if not payload.text.strip():
        raise HTTPException(status_code=422, detail="A cancellation reason is required")
    _validate_source_evidence_references(db, person_id, payload.evidence)
    had_dependency_review = loop.dependency_review_required
    dependency_review_cleared = False
    if had_dependency_review and has_unresolved_care_dependency_reassessment(
        db,
        person_id=person_id,
        dependent_type="open_loop_record",
        dependent_id=loop.id,
    ):
        try:
            # Cancellation is an explicit rejection of this still-active
            # responsibility after its source changed. Supersede the stale
            # consumer review so it cannot remain in the caregiver's open view.
            review_result = record_care_dependency_reassessment_review(
                db,
                person_id=person_id,
                dependent_type="open_loop_record",
                dependent_id=loop.id,
                caregiver_id=caregiver_id,
                review_outcome="reviewed_rejected",
                review_rationale=payload.text,
                refresh_prerequisite_revision_vector=True,
            )
            dependency_review_cleared = review_result.get("status") != "no_pending_reassessment"
        except Exception as exc:
            raise HTTPException(
                status_code=409,
                detail="The care information behind this responsibility changed again. Refresh the care record before cancelling it.",
            ) from exc
    before = _snapshot(loop)
    loop.status = "cancelled"
    loop.dependency_blocked = False
    loop.dependency_review_required = False
    loop.cancellation_reason = payload.text
    loop.closure_result = "cancelled_not_resolved"
    loop.closure_actor = "session_caregiver"
    loop.closed_at = datetime.now(timezone.utc)
    _reassess(db, loop)
    _audit(
        db, loop, "cancelled", before, payload.evidence, payload.idempotency_key,
        event_context={
            "cancelled_not_resolved": True,
            "dependency_review_was_required": had_dependency_review,
            "dependency_review_cleared": dependency_review_cleared,
        },
    )
    _reconcile_dependency_descendants(db, person_id, caregiver_id, loop.id)
    db.commit()
    db.refresh(loop)
    return {"accepted": True, "verification": "cancelled_not_resolved", "loop": _snapshot(loop)}


@router.post("/{loop_id}/reopen")
def reopen_loop(loop_id: str, payload: EvidenceAction, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_responsibilities")
    _lock_dependency_graph(db, person_id)
    loop = _get_scoped(db, person_id, caregiver_id, loop_id, for_update=True)
    replay = _replay_event(db, person_id, caregiver_id, loop_id, "reopened", payload.idempotency_key, payload)
    if replay is not None:
        return replay
    _require_expected_version(loop, payload.expected_version)
    if loop.status not in TERMINAL_STATES:
        raise HTTPException(status_code=409, detail="Only closed or cancelled loops can be reopened")
    latest_lifecycle_event = db.query(OpenLoopEvent).filter(
        OpenLoopEvent.person_id == person_id,
        OpenLoopEvent.loop_id == loop.id,
    ).order_by(
        OpenLoopEvent.created_at.desc(),
        OpenLoopEvent.id.desc(),
    ).first()
    latest_event_context = (
        latest_lifecycle_event.after_state.get("event_context", {})
        if latest_lifecycle_event is not None and isinstance(latest_lifecycle_event.after_state, dict)
        else {}
    )
    if loop.dependency_review_required or (
        latest_lifecycle_event is not None
        and latest_lifecycle_event.event_type == "cancelled"
        and isinstance(latest_event_context, dict)
        and latest_event_context.get("dependency_review_was_required") is True
    ):
        raise HTTPException(
            status_code=409,
            detail="This responsibility was cancelled after its care information changed. Create a new responsibility from the current care record instead of reopening the outdated one.",
        )
    before = _snapshot(loop)
    loop.status = "open"
    loop.dependency_blocked = False
    loop.dependency_review_required = False
    loop.closed_at = None
    loop.closure_result = "reopened"
    loop.closure_evidence = [*(loop.closure_evidence or []), {"reopen_reason": payload.text, "evidence": payload.evidence}]
    _reassess(db, loop)
    _audit(db, loop, "reopened", before, payload.evidence, payload.idempotency_key)
    _reconcile_dependency_descendants(db, person_id, caregiver_id, loop.id)
    db.commit()
    db.refresh(loop)
    return _snapshot(loop)


@router.post("/{loop_id}/review-dependency")
def review_dependency_completion(
    loop_id: str,
    payload: EvidenceAction,
    request: Request,
    db: Session = Depends(get_db),
):
    """Record a caregiver review after linked care information has changed.

    Closed items retain their completion-specific prerequisite checks. Active
    items can be reviewed without being forced through completion semantics.
    """
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_responsibilities")
    _lock_dependency_graph(db, person_id)
    loop = _get_scoped(db, person_id, caregiver_id, loop_id, for_update=True)
    replay = _replay_event(db, person_id, caregiver_id, loop_id, "dependency_review_confirmed", payload.idempotency_key, payload)
    if replay is not None:
        return {"reviewed": True, "loop": replay}
    _require_expected_version(loop, payload.expected_version)
    if not loop.dependency_review_required:
        raise HTTPException(status_code=409, detail="This care responsibility is not waiting for dependency review.")
    if loop.status in TERMINAL_STATES and loop.status != "closed":
        raise HTTPException(status_code=409, detail="A cancelled responsibility does not need completion review.")
    if not payload.text.strip():
        raise HTTPException(status_code=422, detail="Describe what you checked before confirming this care responsibility.")
    # A closed item must still prove that every mandatory prerequisite is
    # verified closed. An open/blocked/deferred item is reviewed as an active
    # responsibility; it must not be forced through completion-only rules.
    if loop.status == "closed":
        mandatory_edges = db.query(OpenLoopDependency).filter(
            OpenLoopDependency.person_id == person_id,
            OpenLoopDependency.dependent_id == loop.id,
            OpenLoopDependency.removed_at.is_(None),
            OpenLoopDependency.mandatory.is_(True),
        ).all()
        for edge in mandatory_edges:
            prerequisite = _get_person_scoped(db, person_id, edge.prerequisite_id)
            if prerequisite.status != "closed" or prerequisite.dependency_review_required:
                raise HTTPException(
                    status_code=409,
                    detail="A prerequisite is still open or needs review. Resolve it before confirming this completion.",
                )
    _validate_source_evidence_references(db, person_id, payload.evidence)
    if has_unresolved_care_dependency_reassessment(
        db,
        person_id=person_id,
        dependent_type="open_loop_record",
        dependent_id=loop.id,
    ):
        try:
            record_care_dependency_reassessment_review(
                db,
                person_id=person_id,
                dependent_type="open_loop_record",
                dependent_id=loop.id,
                caregiver_id=caregiver_id,
                review_outcome="reviewed_current",
                review_rationale=payload.text,
                refresh_prerequisite_revision_vector=True,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=409,
                detail="The care information this responsibility depends on changed again. Recheck the latest care record before confirming it.",
            ) from exc
    before = _snapshot(loop)
    loop.dependency_review_required = False
    review_evidence = [{
        "kind": "human_dependency_review",
        "text": payload.text.strip(),
        "evidence": payload.evidence,
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
    }]
    _reassess(db, loop)
    _audit(
        db, loop, "dependency_review_confirmed", before, review_evidence,
        payload.idempotency_key,
        event_context={
            "dependency_review_required": False,
            "caregiver_confirmed_completion_remains_valid": loop.status == "closed",
            "caregiver_confirmed_open_responsibility_remains_valid": loop.status != "closed",
        },
    )
    _reconcile_dependency_descendants(db, person_id, caregiver_id, loop.id)
    db.commit()
    db.refresh(loop)
    return {"reviewed": True, "loop": _snapshot(loop)}


@router.post("/{loop_id}/dependencies")
def add_dependency(loop_id: str, payload: DependencyInput, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_responsibilities")
    _lock_dependency_graph(db, person_id)
    dependent = _get_scoped(db, person_id, caregiver_id, loop_id, for_update=True)
    prerequisite = _get_person_scoped(db, person_id, payload.prerequisite_id, for_update=True)
    if dependent.id == prerequisite.id:
        raise HTTPException(status_code=422, detail="A loop cannot depend on itself")
    if dependent.status in TERMINAL_STATES:
        raise HTTPException(status_code=409, detail="Cannot add a dependency to a terminal loop")
    # Adding prerequisite -> dependent is invalid if dependent already reaches prerequisite.
    frontier, seen = [dependent.id], set()
    while frontier:
        node = frontier.pop()
        if node == prerequisite.id:
            raise HTTPException(status_code=409, detail="Dependency would create a cycle")
        if node in seen: continue
        seen.add(node)
        outgoing = db.query(OpenLoopDependency).filter(
            OpenLoopDependency.prerequisite_id == node, OpenLoopDependency.removed_at.is_(None)).all()
        frontier.extend(edge.dependent_id for edge in outgoing)
    existing = db.query(OpenLoopDependency).filter(
        OpenLoopDependency.prerequisite_id == prerequisite.id,
        OpenLoopDependency.dependent_id == dependent.id,
        OpenLoopDependency.removed_at.is_(None)).first()
    if existing:
        return {"id": existing.id, "already_exists": True}
    db.add(OpenLoopDependency(person_id=person_id, caregiver_id=caregiver_id,
                              prerequisite_id=prerequisite.id, dependent_id=dependent.id, mandatory=payload.mandatory))
    before = _snapshot(dependent)
    dependency_blocked = bool(
        payload.mandatory
        and (prerequisite.status != "closed" or prerequisite.dependency_review_required)
        and dependent.status == "open"
    )
    dependency_managed_block = dependency_blocked or (
        dependent.status == "blocked" and _last_dependency_engine_transition(db, dependent)
    )
    if dependency_blocked:
        dependent.status = "blocked"
        dependent.dependency_blocked = True
    _reassess(db, dependent)
    _audit(
        db, dependent, "dependency_added", before, [{"prerequisite_id": prerequisite.id}],
        event_context={
            "coordination_dependency_managed": dependency_managed_block,
            "mandatory": payload.mandatory,
            "prerequisite_status_at_link": prerequisite.status,
        },
    )
    db.flush()
    _reconcile_dependency_descendants(db, person_id, caregiver_id, dependent.id)
    db.commit()
    return {"accepted": True, "prerequisite_id": prerequisite.id, "dependent_id": dependent.id, "blocked": dependent.status == "blocked"}


@router.get("/{loop_id}/occurrences")
def list_occurrences(
    loop_id: str,
    request: Request,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    loop = _get_scoped(db, person_id, caregiver_id, loop_id)
    rows = db.query(OpenLoopOccurrence).filter(
        OpenLoopOccurrence.loop_id == loop.id,
        OpenLoopOccurrence.person_id == person_id,
    ).order_by(
        # Paginate by immutable server creation time, not caregiver-supplied
        # event time, so a backdated occurrence cannot shift later pages.
        OpenLoopOccurrence.created_at.asc(),
        OpenLoopOccurrence.id.asc(),
    ).offset(offset).limit(limit).all()
    return [{
        "id": row.id, "loop_id": row.loop_id, "source_type": row.source_type,
        "source_id": row.source_id, "source_fingerprint": row.source_fingerprint,
        "evidence": row.evidence, "occurred_at": row.occurred_at.isoformat(),
        "created_at": row.created_at.isoformat(),
    } for row in rows]


@router.get("/{loop_id}/history")
def loop_history(
    loop_id: str,
    request: Request,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    loop = _get_scoped(db, person_id, caregiver_id, loop_id)
    events = db.query(OpenLoopEvent).filter(
        OpenLoopEvent.loop_id == loop.id, OpenLoopEvent.person_id == person_id,
    ).order_by(
        OpenLoopEvent.created_at.asc(),
        OpenLoopEvent.id.asc(),
    ).offset(offset).limit(limit).all()
    return [{"id": e.id, "event_type": e.event_type, "before_state": e.before_state, "after_state": e.after_state,
             "evidence": e.evidence, "actor": e.actor, "created_at": e.created_at} for e in events]


@router.post("/reassess")
def reassess_open_loops(
    request: Request,
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_responsibilities")
    _lock_dependency_graph(db, person_id)
    # Coordination belongs to the care record, not to the caregiver who
    # originally created an item. Include items created by other authorized
    # caregivers, assigned items, and appointment-derived commitments.
    # Stable ordering plus row locks prevents concurrent reassessments from
    # evaluating stale dependency state or taking locks in inconsistent order.
    loop_query = db.query(OpenLoopRecord).filter(
        OpenLoopRecord.person_id == person_id,
        OpenLoopRecord.status.notin_(TERMINAL_STATES),
    ).order_by(OpenLoopRecord.id.asc())
    if db.get_bind().dialect.name == "postgresql":
        loop_query = loop_query.with_for_update().populate_existing()
    loops = loop_query.offset(offset).limit(501).all()
    has_more = len(loops) > 500
    loops = loops[:500]
    changed = []
    for loop in loops:
        before = _snapshot(loop)
        # Recompute blocking from current mandatory prerequisites.
        deps = db.query(OpenLoopDependency).filter(
            OpenLoopDependency.dependent_id == loop.id, OpenLoopDependency.removed_at.is_(None),
            OpenLoopDependency.mandatory.is_(True)).all()
        unresolved = any(
            (
                _get_person_scoped(db, person_id, dep.prerequisite_id).status != "closed"
                or _get_person_scoped(db, person_id, dep.prerequisite_id).dependency_review_required
            )
            for dep in deps
        )
        if unresolved and loop.status == "open":
            loop.status = "blocked"
            loop.dependency_blocked = True
        elif (
            not unresolved
            and loop.status == "blocked"
            and _last_dependency_engine_transition(db, loop)
            and not loop.missing_information
            and loop.loop_type != "contradiction"
        ):
            loop.status = "open"
            loop.dependency_blocked = False
        _reassess(db, loop)
        after = _snapshot(loop)
        state_changed = (
            before["status"] != after["status"]
            or before["priority"] != after["priority"]
            or before["priority_reasons"] != after["priority_reasons"]
        )
        # Every explicit reassessment is recorded, even when the decision is
        # unchanged. This makes "nothing changed" an auditable result rather
        # than an invisible operation.
        as_of = datetime.now(timezone.utc)
        deadline = loop.deadline_at
        deadline_utc = (
            deadline.replace(tzinfo=timezone.utc)
            if deadline is not None and deadline.tzinfo is None
            else deadline.astimezone(timezone.utc) if deadline is not None else None
        )
        _audit(db, loop, "reassessed", before, [{
            "as_of": as_of.isoformat(),
            "state_changed": state_changed,
            "deadline_passed": bool(deadline_utc and deadline_utc <= as_of),
            "deadline_within_24_hours": bool(
                deadline_utc and as_of < deadline_utc <= as_of + timedelta(hours=24)
            ),
            "completion_inferred": False,
        }])
        if state_changed:
            changed.append(loop.id)
    db.commit()
    return {
        "scanned": len(loops),
        "changed_ids": changed,
        "audited_count": len(loops),
        "has_more": has_more,
        "offset": offset,
        "next_offset": offset + len(loops) if has_more else None,
        "scope": "all_nonterminal_open_loops_for_person",
        "as_of": datetime.now(timezone.utc),
    }


logger = logging.getLogger(__name__)
ABANDONMENT_INACTIVITY_DAYS = 30
OPEN_LOOP_MAINTENANCE_INTERVAL_SECONDS = 900


def _reopen_due_deferred_loops(db: Session, now: datetime) -> int:
    """Wake deferred work without bypassing its persisted prerequisites."""
    due_filter = or_(
        and_(
            OpenLoopRecord.review_at.is_not(None),
            OpenLoopRecord.review_at <= now,
        ),
        and_(
            OpenLoopRecord.deadline_at.is_not(None),
            OpenLoopRecord.deadline_at <= now,
        ),
    )
    person_ids = [
        row[0] for row in db.query(OpenLoopRecord.person_id).filter(
            OpenLoopRecord.status == "deferred", due_filter,
        ).distinct().order_by(OpenLoopRecord.person_id.asc()).all()
    ]
    reopened = 0
    for person_id in person_ids:
        # Preserve the same lock order as dependency creation and lifecycle
        # transitions: person graph lock first, then individual loop rows.
        _lock_dependency_graph(db, person_id)
        rows = db.query(OpenLoopRecord).filter(
            OpenLoopRecord.person_id == person_id,
            OpenLoopRecord.status == "deferred",
            due_filter,
        ).order_by(
            OpenLoopRecord.deadline_at.asc().nullslast(),
            OpenLoopRecord.review_at.asc().nullslast(),
            OpenLoopRecord.id.asc(),
        ).with_for_update().all()
        for loop in rows:
            before = _snapshot(loop)
            mandatory_edges = db.query(OpenLoopDependency).filter(
                OpenLoopDependency.person_id == person_id,
                OpenLoopDependency.dependent_id == loop.id,
                OpenLoopDependency.removed_at.is_(None),
                OpenLoopDependency.mandatory.is_(True),
            ).all()
            unresolved_ids = []
            for edge in mandatory_edges:
                prerequisite = _get_person_scoped(db, person_id, edge.prerequisite_id)
                if prerequisite.status != "closed" or prerequisite.dependency_review_required:
                    unresolved_ids.append(prerequisite.id)
            if unresolved_ids:
                loop.status = "blocked"
                loop.dependency_blocked = True
            else:
                loop.status = "open"
                loop.dependency_blocked = False
            loop.review_at = None
            # Recompute priority against the current clock and persisted commitments.
            _reassess(db, loop, now=now)
            loop.updated_at = now
            _audit(
                db, loop,
                "deferred_review_due_blocked" if unresolved_ids else "deferred_review_due",
                before,
                [{
                    "review_due_at": before.get("review_at"),
                    "deadline_due": bool(
                        loop.deadline_at
                        and (
                            loop.deadline_at.replace(tzinfo=timezone.utc)
                            if loop.deadline_at.tzinfo is None
                            else loop.deadline_at
                        ) <= now
                    ),
                    "reopened_at": now.isoformat(),
                    "deferred_reason_retained": bool(loop.deferred_reason),
                    "unresolved_prerequisite_ids": unresolved_ids,
                    "completion_inferred": False,
                }],
                actor="solenos_reconciliation",
                event_context={
                    "coordination_dependency_managed": bool(unresolved_ids),
                    "reopened_due_to_review_time": True,
                },
            )
            _reconcile_dependency_descendants(db, person_id, loop.caregiver_id, loop.id)
            reopened += 1
    return reopened


async def open_loop_maintenance_loop():
    """Recover due work immediately at startup, then reassess on the normal interval."""
    while True:
        db = SessionLocal()
        try:
            now = datetime.now(timezone.utc)
            cutoff = now - timedelta(days=ABANDONMENT_INACTIVITY_DAYS)
            # The database is the queue: this scan recovers deferred follow-ups
            # whose review time elapsed while the process was stopped.
            reopened_due = _reopen_due_deferred_loops(db, now)
            rows = db.query(OpenLoopRecord).filter(
                OpenLoopRecord.status.in_(OPEN_STATES),
            ).order_by(
                OpenLoopRecord.deadline_at.asc().nullslast(),
                OpenLoopRecord.updated_at.asc(),
            ).all()
            changed = 0
            for loop in rows:
                before = _snapshot(loop)
                prior_update = loop.updated_at
                prior_version = loop.version
                prior_priority = loop.priority
                prior_reasons = list(loop.priority_reasons or [])

                if (
                    loop.status in {"open", "waiting"}
                    and prior_update is not None
                    and (prior_update.replace(tzinfo=timezone.utc) if prior_update.tzinfo is None else prior_update) <= cutoff
                ):
                    loop.status = "review_abandoned"
                    loop.inactive_since = prior_update.replace(tzinfo=timezone.utc) if prior_update.tzinfo is None else prior_update

                _reassess(db, loop)
                state_changed = (
                    before["status"] != loop.status
                    or prior_priority != loop.priority
                    or prior_reasons != list(loop.priority_reasons or [])
                )
                if state_changed:
                    _audit(
                        db, loop, "automatically_reassessed", before,
                        [{
                            "as_of": now.isoformat(),
                            "deadline_passed": bool(
                                loop.deadline_at
                                and (loop.deadline_at.replace(tzinfo=timezone.utc) if loop.deadline_at.tzinfo is None else loop.deadline_at) <= now
                            ),
                            "completion_inferred": False,
                        }],
                        actor="solenos_reconciliation",
                    )
                    changed += 1
                else:
                    # Avoid rewriting rows or incrementing versions when the
                    # scheduled assessment finds no meaningful state change.
                    loop.updated_at = prior_update
                    loop.version = prior_version

            if changed or reopened_due:
                db.commit()
            else:
                db.rollback()
        except Exception:
            db.rollback()
            logger.exception("Open-loop maintenance failed; it will retry on the next interval")
        finally:
            db.close()
        await asyncio.sleep(OPEN_LOOP_MAINTENANCE_INTERVAL_SECONDS)
