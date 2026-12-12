"""Caregiver-scoped read access to persisted self-assessment snapshots."""
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.models.self_assessment import SelfAssessmentSnapshot
from app.models.care_continuity import CareStateRevision
from app.models.caregiver_adaptation import CaregiverAdaptationProfile, CaregiverAdaptationEvent
from app.services.self_assessment import (
    CAPABILITY_REGISTRY, ENGINE_VERSION, REGISTRY_VERSION,
    assess_capability_registry, collect_lcr_capability_evidence,
    persist_assessment_snapshot,
)

router = APIRouter(prefix="/self-assessment", tags=["self-assessment"])


@router.get("/registry")
def get_registry():
    return {
        "engine_version": ENGINE_VERSION,
        "registry_version": REGISTRY_VERSION,
        "capabilities": [
            {"key": key, "existing_system": owner, "required_dimensions": list(dimensions)}
            for key, owner, dimensions in CAPABILITY_REGISTRY
        ],
        "count": len(CAPABILITY_REGISTRY),
    }


@router.get("/latest")
def get_latest_assessment(db: Session = Depends(get_db)):
    person_id = db.info.get("scal_person_id")
    caregiver_id = db.info.get("scal_caregiver_id")
    if not person_id or not caregiver_id:
        raise HTTPException(status_code=401, detail="A scoped caregiver session is required")
    row = (
        db.query(SelfAssessmentSnapshot)
        .filter(
            SelfAssessmentSnapshot.person_id == str(person_id),
            SelfAssessmentSnapshot.caregiver_id == str(caregiver_id),
        )
        .order_by(SelfAssessmentSnapshot.created_at.desc())
        .first()
    )
    if row is None:
        return {"status": "unknown", "reason": "no_assessment_snapshot_exists", "assessment": None}
    stale_reasons = []
    latest_revision = (
        db.query(CareStateRevision)
        .filter(CareStateRevision.person_id == str(person_id))
        .order_by(CareStateRevision.changed_at.desc(), CareStateRevision.id.desc())
        .first()
    )
    if latest_revision is not None and latest_revision.changed_at > row.assessed_at:
        stale_reasons.append("care_state_revision_after_assessment")
    adaptation_profile = db.query(CaregiverAdaptationProfile).filter(
        CaregiverAdaptationProfile.person_id == str(person_id),
        CaregiverAdaptationProfile.caregiver_id == str(caregiver_id),
    ).one_or_none()
    if adaptation_profile is not None and adaptation_profile.updated_at > row.assessed_at:
        stale_reasons.append("caregiver_adaptation_profile_changed_after_assessment")
    latest_adaptation_event = db.query(CaregiverAdaptationEvent).filter(
        CaregiverAdaptationEvent.person_id == str(person_id),
        CaregiverAdaptationEvent.caregiver_id == str(caregiver_id),
    ).order_by(CaregiverAdaptationEvent.recorded_at.desc(), CaregiverAdaptationEvent.id.desc()).first()
    if latest_adaptation_event is not None and latest_adaptation_event.recorded_at > row.assessed_at:
        stale_reasons.append("caregiver_adaptation_event_after_assessment")
    freshness = {
        "status": "stale" if stale_reasons else "fresh",
        "checked_at": datetime.now(timezone.utc),
        "reasons": stale_reasons,
        "invalidation_source": "care_state_revisions_and_caregiver_adaptation_events",
    }
    return {
        "id": row.id,
        "status": row.status,
        "engine_version": row.engine_version,
        "registry_version": row.registry_version,
        "fingerprint": row.fingerprint,
        "assessed_at": row.assessed_at,
        "freshness": freshness,
        "assessment": row.assessment,
    }


@router.get("/history")
def get_assessment_history(limit: int = 20, db: Session = Depends(get_db)):
    person_id = db.info.get("scal_person_id")
    caregiver_id = db.info.get("scal_caregiver_id")
    if not person_id or not caregiver_id:
        raise HTTPException(status_code=401, detail="A scoped caregiver session is required")
    bounded_limit = max(1, min(int(limit), 100))
    rows = (
        db.query(SelfAssessmentSnapshot)
        .filter(
            SelfAssessmentSnapshot.person_id == str(person_id),
            SelfAssessmentSnapshot.caregiver_id == str(caregiver_id),
        )
        .order_by(SelfAssessmentSnapshot.created_at.desc())
        .limit(bounded_limit)
        .all()
    )
    return {"items": [
        {"id": row.id, "status": row.status, "fingerprint": row.fingerprint,
         "engine_version": row.engine_version, "assessed_at": row.assessed_at}
        for row in rows
    ]}



@router.post("/run")
def run_self_assessment(
    as_of: datetime | None = None,
    db: Session = Depends(get_db),
):
    """Build and persist a read-only assessment from real PostgreSQL evidence."""
    person_id = db.info.get("scal_person_id")
    caregiver_id = db.info.get("scal_caregiver_id")
    if not person_id or not caregiver_id:
        raise HTTPException(status_code=401, detail="A scoped caregiver session is required")
    try:
        assessed_at = as_of or datetime.now(timezone.utc)
        if assessed_at.tzinfo is None:
            assessed_at = assessed_at.replace(tzinfo=timezone.utc)
        assessed_at = assessed_at.astimezone(timezone.utc)
        if assessed_at > datetime.now(timezone.utc):
            raise HTTPException(status_code=422, detail="Assessment time cannot be in the future")
        evidence, metrics, evidence_context = collect_lcr_capability_evidence(
            db, person_id=str(person_id), caregiver_id=str(caregiver_id),
            as_of=assessed_at,
        )
        source_revision = evidence_context.get("source_revision")
        assessment = assess_capability_registry(
            evidence, source_revision=source_revision, as_of=assessed_at,
            quality_metrics=metrics, evidence_context=evidence_context,
        )
        snapshot = persist_assessment_snapshot(
            db, person_id=str(person_id), caregiver_id=str(caregiver_id),
            assessment=assessment,
        )
        db.commit()
    except PermissionError as exc:
        db.rollback()
        raise HTTPException(status_code=403, detail="Assessment scope does not match the authorized care space") from exc
    except RuntimeError as exc:
        db.rollback()
        if str(exc) == "self_assessment_requires_postgresql":
            raise HTTPException(status_code=503, detail="Self-assessment requires PostgreSQL") from exc
        raise
    except Exception:
        db.rollback()
        raise
    return {
        "id": snapshot.id,
        "status": snapshot.status,
        "engine_version": snapshot.engine_version,
        "registry_version": snapshot.registry_version,
        "fingerprint": snapshot.fingerprint,
        "assessed_at": snapshot.assessed_at,
        "assessment": snapshot.assessment,
    }
