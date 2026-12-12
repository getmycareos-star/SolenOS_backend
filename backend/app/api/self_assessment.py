"""Caregiver-scoped read access to persisted self-assessment snapshots."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.models.self_assessment import SelfAssessmentSnapshot
from app.services.self_assessment import CAPABILITY_REGISTRY, ENGINE_VERSION, REGISTRY_VERSION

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
    return {
        "id": row.id,
        "status": row.status,
        "engine_version": row.engine_version,
        "registry_version": row.registry_version,
        "fingerprint": row.fingerprint,
        "assessed_at": row.assessed_at,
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
