"""Caregiver-safe Today activity, using persisted care records only."""
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import or_, text
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.evidence_status import RETIRED_EVIDENCE_STATUSES
from app.models.care import CareEvent, Correction, Evidence
from app.models.collaboration import EvidenceUpload
from app.models.open_loop import OpenLoopRecord
from app.models.workspace_activity import CaregiverWorkspaceVisit
from app.services.caregiver_permissions import (
    caregiver_has_permission,
    require_request_caregiver_permission,
)
from app.services.document_access import document_evidence_predicate

router = APIRouter(prefix="/workspace-activity", tags=["workspace activity"])


class WorkspaceVisitRequest(BaseModel):
    visit_id: UUID


def _iso(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _record_time(value):
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _lock_caregiver_scope(db: Session, person_id: str, caregiver_id: str) -> None:
    """Serialize visit opens/acknowledgements without upgrading the auth row lock."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:scope_key, 0))"),
            {"scope_key": f"{person_id}:{caregiver_id}"},
        )


def _require_scope(request: Request, db: Session):
    grant = require_request_caregiver_permission(request, db, "view_lcr")
    person_id = str(request.state.scoped_person_id)
    caregiver_id = str(request.state.scoped_caregiver_id)
    _lock_caregiver_scope(db, person_id, caregiver_id)
    return grant, person_id, caregiver_id


@router.post("/open")
def open_today_workspace(
    payload: WorkspaceVisitRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """Return activity since the last confirmed visit and stage this visit.

    The last-seen boundary is not advanced until the browser acknowledges that
    it received the activity response. Failed requests can therefore repeat
    activity, but cannot silently hide it.
    """
    grant, person_id, caregiver_id = _require_scope(request, db)
    visit_id = str(payload.visit_id)

    visit = (
        db.query(CaregiverWorkspaceVisit)
        .filter(
            CaregiverWorkspaceVisit.person_id == person_id,
            CaregiverWorkspaceVisit.caregiver_id == caregiver_id,
        )
        .with_for_update()
        .first()
    )
    now = (
        db.execute(text("SELECT clock_timestamp()")).scalar_one()
        if db.get_bind().dialect.name == "postgresql"
        else datetime.now(timezone.utc)
    )

    if visit is None:
        visit = CaregiverWorkspaceVisit(
            person_id=person_id,
            caregiver_id=caregiver_id,
            first_visit_at=now,
            pending_visit_id=visit_id,
            pending_visit_at=now,
        )
        db.add(visit)
        db.flush()
    elif (
        visit.pending_visit_id != visit_id
        and visit.last_confirmed_visit_id != visit_id
    ):
        visit.pending_visit_id = visit_id
        visit.pending_visit_at = now
        db.flush()

    since = _record_time(
        visit.last_confirmed_visit_at or visit.first_visit_at
    )
    first_visit = visit.last_confirmed_visit_at is None
    already_confirmed = visit.last_confirmed_visit_id == visit_id
    activity = []
    documents_visible = caregiver_has_permission(grant, "view_documents")

    events = [] if already_confirmed else (
        db.query(CareEvent)
        .filter(
            CareEvent.person_id == person_id,
            CareEvent.recorded_at > since,
            CareEvent.status.notin_(("deleted", "retracted", "superseded")),
        )
        .order_by(CareEvent.recorded_at.desc(), CareEvent.id.desc())
        .limit(21)
        .all()
    )
    for event in events:
        activity.append({
            "type": "care_update",
            "id": str(event.id),
            "title": event.title,
            "recorded_at": _iso(event.recorded_at),
        })

    completed_corrections = [] if already_confirmed else (
        db.query(Correction)
        .filter(
            Correction.person_id == person_id,
            Correction.target_type.in_(("care_event", "care_assertion")),
            Correction.processing_status == "completed",
            or_(
                Correction.created_at > since,
                Correction.processed_at > since,
            ),
        )
        .order_by(
            Correction.processed_at.desc(),
            Correction.created_at.desc(),
            Correction.id.desc(),
        )
        .limit(21)
        .all()
    )
    for correction in completed_corrections:
        activity.append({
            "type": "care_update_corrected",
            "id": str(correction.id),
            "title": "A care update was corrected",
            "recorded_at": _iso(correction.processed_at or correction.created_at),
        })

    if documents_visible and not already_confirmed:
        documents = (
            db.query(Evidence, EvidenceUpload)
            .join(EvidenceUpload, EvidenceUpload.evidence_id == Evidence.id)
            .filter(
                Evidence.person_id == person_id,
                document_evidence_predicate(Evidence),
                Evidence.uploaded_at > since,
                or_(
                    Evidence.evidence_status.is_(None),
                    Evidence.evidence_status.notin_(RETIRED_EVIDENCE_STATUSES),
                ),
            )
            .order_by(Evidence.uploaded_at.desc(), Evidence.id.desc())
            .limit(21)
            .all()
        )
        for evidence, upload in documents:
            activity.append({
                "type": "document_added",
                "id": str(evidence.id),
                "title": upload.filename,
                "recorded_at": _iso(evidence.uploaded_at),
            })

    activity.sort(
        key=lambda item: (item["recorded_at"] or "", item["id"]),
        reverse=True,
    )

    # Only follow-ups changed since the same boundary are shown here. Older
    # unresolved items remain in the existing Needs attention workflow.
    follow_ups = [] if already_confirmed else (
        db.query(OpenLoopRecord)
        .filter(
            OpenLoopRecord.person_id == person_id,
            or_(
                OpenLoopRecord.caregiver_id == caregiver_id,
                OpenLoopRecord.assigned_caregiver_id == caregiver_id,
                OpenLoopRecord.source_type == "appointment_workspace_follow_up",
            ),
            or_(
                OpenLoopRecord.status.in_((
                    "open", "waiting", "deferred", "blocked",
                    "review_abandoned", "pending_closure_verification",
                )),
                OpenLoopRecord.dependency_review_required.is_(True),
            ),
            or_(
                OpenLoopRecord.created_at > since,
                OpenLoopRecord.updated_at > since,
            ),
        )
        .order_by(
            OpenLoopRecord.updated_at.desc(),
            OpenLoopRecord.created_at.desc(),
            OpenLoopRecord.id.asc(),
        )
        .limit(5)
        .all()
    )

    activity_truncated = len(activity) > 20
    opened_at = _iso(visit.pending_visit_at or visit.last_confirmed_visit_at)
    requires_acknowledgement = visit.pending_visit_id == visit_id
    db.commit()

    return {
        "visit_id": visit_id,
        "opened_at": opened_at,
        "previous_visit_at": _iso(since),
        "first_visit": first_visit,
        "activity": activity[:20],
        "activity_truncated": activity_truncated,
        "follow_ups": [
            {
                "id": str(loop.id),
                "title": loop.title,
                "status": loop.status,
                "review_at": _iso(loop.review_at),
                "deadline_at": _iso(loop.deadline_at),
            }
            for loop in follow_ups
        ],
        "activity_complete": documents_visible and not activity_truncated,
        "documents_visible": documents_visible,
        "requires_acknowledgement": requires_acknowledgement,
    }


@router.post("/acknowledge")
def acknowledge_today_activity(
    payload: WorkspaceVisitRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """Advance this caregiver's last-seen boundary after the browser received it."""
    _, person_id, caregiver_id = _require_scope(request, db)
    visit_id = str(payload.visit_id)

    visit = (
        db.query(CaregiverWorkspaceVisit)
        .filter(
            CaregiverWorkspaceVisit.person_id == person_id,
            CaregiverWorkspaceVisit.caregiver_id == caregiver_id,
        )
        .with_for_update()
        .first()
    )
    if visit is None:
        raise HTTPException(status_code=409, detail="There is no visit to confirm.")

    if visit.last_confirmed_visit_id == visit_id:
        db.commit()
        return {"acknowledged": True, "visit_id": visit_id}

    if visit.pending_visit_id != visit_id or visit.pending_visit_at is None:
        raise HTTPException(status_code=409, detail="This visit is no longer waiting to be confirmed.")

    visit.last_confirmed_visit_id = visit_id
    visit.last_confirmed_visit_at = visit.pending_visit_at
    visit.pending_visit_id = None
    visit.pending_visit_at = None
    db.flush()
    db.commit()
    return {"acknowledged": True, "visit_id": visit_id}
