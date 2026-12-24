"""Caregiver-safe Today activity, using persisted care records only."""
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import or_, text
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.care import CareEvent, Correction, Evidence
from app.models.collaboration import EvidenceUpload
from app.models.open_loop import OpenLoopRecord
from app.models.workspace_activity import CaregiverWorkspaceVisit
from app.services.caregiver_permissions import caregiver_has_permission, require_request_caregiver_permission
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


@router.post("/open")
def open_today_workspace(
    payload: WorkspaceVisitRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """Return activity since this caregiver's previous visit, then save this visit.

    A client retry with the same visit_id returns the original boundary rather
    than advancing it again. The visit UUID never supplies caregiver identity.
    """
    grant = require_request_caregiver_permission(request, db, "view_lcr")
    person_id = str(request.state.scoped_person_id)
    caregiver_id = str(request.state.scoped_caregiver_id)
    visit_id = str(payload.visit_id)

    # Serialize visit creation without upgrading the shared membership lock
    # acquired by the authorization check. The transaction-scoped advisory lock
    # also covers the first visit, when no visit row exists yet.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:scope_key, 0))"),
            {"scope_key": f"{person_id}:{caregiver_id}"},
        )

    visit = (
        db.query(CaregiverWorkspaceVisit)
        .filter(
            CaregiverWorkspaceVisit.person_id == person_id,
            CaregiverWorkspaceVisit.caregiver_id == caregiver_id,
        )
        .with_for_update()
        .first()
    )
    now = db.execute(text("SELECT clock_timestamp()")).scalar_one() if db.get_bind().dialect.name == "postgresql" else datetime.now(timezone.utc)
    if visit is None:
        visit = CaregiverWorkspaceVisit(
            person_id=person_id,
            caregiver_id=caregiver_id,
            last_visit_id=visit_id,
            previous_visit_at=None,
            last_visit_at=now,
        )
        db.add(visit)
        db.flush()
    elif visit.last_visit_id != visit_id:
        visit.previous_visit_at = visit.last_visit_at
        visit.last_visit_at = now
        visit.last_visit_id = visit_id
        db.flush()

    since = _record_time(visit.previous_visit_at)
    first_visit = since is None
    activity = []
    documents_visible = caregiver_has_permission(grant, "view_documents")

    # First visit establishes a baseline. We deliberately do not invent a
    # "recent" window or imply that older records are newly added.
    if since is not None:
        events = (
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
                "href": "/workspace/care-continuity",
            })

        completed_corrections = (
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
            .order_by(Correction.processed_at.desc(), Correction.created_at.desc(), Correction.id.desc())
            .limit(21)
            .all()
        )
        for correction in completed_corrections:
            activity.append({
                "type": "care_update_corrected",
                "id": str(correction.id),
                "title": "A care update was corrected",
                "recorded_at": _iso(correction.processed_at or correction.created_at),
                "href": "/workspace/care-continuity",
            })

        documents = []
        if documents_visible:
            documents = (
                db.query(Evidence, EvidenceUpload)
                .join(EvidenceUpload, EvidenceUpload.evidence_id == Evidence.id)
                .filter(
                    Evidence.person_id == person_id,
                    document_evidence_predicate(Evidence),
                    Evidence.uploaded_at > since,
                    Evidence.evidence_status.is_distinct_from("deleted_by_caregiver"),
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
                    "href": "/workspace/documents",
                })

    activity.sort(key=lambda item: (item["recorded_at"] or "", item["id"]), reverse=True)

    # Open follow-ups are current care-work items, not fabricated "new events".
    # Respect the existing ownership/assignment rules used by the Open Loops API.
    follow_ups = []
    if since is not None:
        follow_up_query = db.query(OpenLoopRecord).filter(
            OpenLoopRecord.person_id == person_id,
            or_(
                OpenLoopRecord.caregiver_id == caregiver_id,
                OpenLoopRecord.assigned_caregiver_id == caregiver_id,
                OpenLoopRecord.source_type == "appointment_workspace_follow_up",
            ),
            or_(
                OpenLoopRecord.status.in_(("open", "waiting", "deferred", "blocked", "review_abandoned", "pending_closure_verification")),
                OpenLoopRecord.dependency_review_required.is_(True),
            ),
            or_(
                OpenLoopRecord.created_at > since,
                OpenLoopRecord.updated_at > since,
            ),
        )
        follow_ups = follow_up_query.order_by(
            OpenLoopRecord.updated_at.desc(), OpenLoopRecord.created_at.desc(), OpenLoopRecord.id.asc()
        ).limit(5).all()

    activity_truncated = len(activity) > 20

    opened_at = _iso(visit.last_visit_at)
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
                "href": "/workspace/open-loops",
            }
            for loop in follow_ups
        ],
        "activity_complete": documents_visible and not activity_truncated,
        "documents_visible": documents_visible,
    }
