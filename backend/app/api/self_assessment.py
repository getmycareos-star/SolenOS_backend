"""Caregiver-scoped read access to persisted self-assessment snapshots."""
from datetime import datetime, timedelta, timezone
from contextlib import contextmanager
import hashlib
import json
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy.orm import Session
from sqlalchemy import or_, text
from sqlalchemy.exc import IntegrityError, OperationalError
from app.core.database import get_db
from app.api.collaboration import _scope
from app.models.self_assessment import (
    SelfAssessmentSnapshot, SelfAssessmentInvalidationEvent, SelfAssessmentRun,
    QualityEngineEvidence,
)
from app.services.quality_engine_evidence import (
    verify_github_actions_oidc_token, validate_quality_evidence_envelope,
)
from app.models.care_continuity import CareStateRevision
from app.models.caregiver_adaptation import CaregiverAdaptationProfile, CaregiverAdaptationEvent
from app.models.caregiver_workflow_baseline import CaregiverWorkflowBaseline
from app.models.collaboration import ConsentRecord
from app.models.learning_system import ProductUsageEvent, LearningAggregate, LearningImprovement, LearningChangeExecution
from app.models.learning_decision import LearningDecision
from app.api.learning_system import _learning_reviewer, _audit_learning_review
from app.services.self_assessment import (
    CAPABILITY_REGISTRY, ENGINE_VERSION, REGISTRY_VERSION,
    assess_capability_registry, collect_lcr_capability_evidence,
    persist_assessment_snapshot, SOURCE_CAPABILITY_DEPENDENCIES,
    merge_incremental_capability_evidence,
)

router = APIRouter(prefix="/self-assessment", tags=["self-assessment"])


def _mark_assessment_run_failed(db: Session, run_id: str, error_code: str) -> None:
    """Persist a safe failure code; never store exception text or care content."""
    try:
        run = db.query(SelfAssessmentRun).filter(SelfAssessmentRun.id == run_id).one_or_none()
        if run is None:
            return
        failed_at = db.execute(text("SELECT clock_timestamp()")).scalar_one()
        run.status = "failed"
        run.failed_at = failed_at
        run.updated_at = failed_at
        run.error_code = str(error_code)[:120]
        db.commit()
    except Exception:
        db.rollback()
        # A still-running row is recoverable after the stale-run threshold.
        return


@router.post("/quality-evidence", status_code=201)
def ingest_quality_engine_evidence(
    payload: dict,
    authorization: str = Header(default="", alias="Authorization"),
    db: Session = Depends(get_db),
):
    """Persist exact-main CI evidence authenticated by GitHub Actions OIDC."""
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="A valid GitHub Actions OIDC token is required")
    try:
        claims = verify_github_actions_oidc_token(token.strip())
        artifact, manifest, artifact_digest = validate_quality_evidence_envelope(payload, claims)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="Quality evidence authentication or validation failed") from exc

    if db.get_bind().dialect.name != "postgresql":
        raise HTTPException(status_code=503, detail="Quality evidence storage requires PostgreSQL")
    db.execute(text("SELECT set_config('app.quality_evidence_ingestion', 'true', true)"))
    source_run_id = str(int(artifact["workflow_run_id"]))
    existing = db.query(QualityEngineEvidence).filter(
        QualityEngineEvidence.commit_sha == artifact["commit_sha"],
        QualityEngineEvidence.source_workflow_run_id == source_run_id,
    ).one_or_none()
    if existing is not None:
        if existing.artifact_sha256 != artifact_digest:
            raise HTTPException(status_code=409, detail="This exact workflow run already has different quality evidence")
        return {
            "status": "already_ingested",
            "id": existing.id,
            "commit_sha": existing.commit_sha,
            "source_workflow_run_id": existing.source_workflow_run_id,
            "artifact_sha256": existing.artifact_sha256,
            "ingested_at": existing.ingested_at,
        }

    row = QualityEngineEvidence(
        commit_sha=artifact["commit_sha"],
        repository=artifact["repository"],
        source_workflow_run_id=source_run_id,
        source_workflow_run_url=artifact["workflow_run_url"],
        certification_workflow_run_id=str(manifest["ingestion_run_id"]),
        certification_workflow_run_url=manifest["ingestion_run_url"],
        workflow_ref=manifest["workflow_ref"],
        artifact_sha256=artifact_digest,
        artifact=artifact,
        certification_manifest=manifest,
        gate_result="passed",
        quality_test_result="passed",
    )
    db.add(row)
    try:
        db.commit()
        # SET LOCAL is cleared by commit; restore the narrowly scoped RLS
        # capability for the read-back in this new transaction.
        db.execute(text("SELECT set_config('app.quality_evidence_ingestion', 'true', true)"))
        db.refresh(row)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Quality evidence for this exact workflow run already exists") from exc
    return {
        "status": "ingested",
        "id": row.id,
        "commit_sha": row.commit_sha,
        "source_workflow_run_id": row.source_workflow_run_id,
        "artifact_sha256": row.artifact_sha256,
        "ingested_at": row.ingested_at,
    }


@router.get("/quality-evidence/latest")
def get_latest_quality_engine_evidence(
    reviewer_id: str = Depends(_learning_reviewer),
    db: Session = Depends(get_db),
):
    """Read system-level exact-main QA evidence; never join it to a care recipient."""
    if db.get_bind().dialect.name != "postgresql":
        raise HTTPException(status_code=503, detail="Quality evidence storage requires PostgreSQL")
    db.execute(text("SELECT set_config('app.quality_evidence_reviewer', 'true', true)"))
    row = db.query(QualityEngineEvidence).order_by(
        QualityEngineEvidence.ingested_at.desc(),
        QualityEngineEvidence.id.desc(),
    ).first()
    if row is None:
        response = {
            "status": "unknown",
            "reason": "no_quality_engine_evidence_ingested",
            "evidence": None,
        }
        audit_target_id = "latest"
        audit_metadata = {"available": False, "commit_sha": None, "source_workflow_run_id": None}
    else:
        response = {
            "status": "verified_workflow_evidence",
            "commit_sha": row.commit_sha,
            "repository": row.repository,
            "source_workflow_run_id": row.source_workflow_run_id,
            "source_workflow_run_url": row.source_workflow_run_url,
            "certification_workflow_run_id": row.certification_workflow_run_id,
            "certification_workflow_run_url": row.certification_workflow_run_url,
            "workflow_ref": row.workflow_ref,
            "artifact_sha256": row.artifact_sha256,
            "gate_result": row.gate_result,
            "quality_test_result": row.quality_test_result,
            "ingested_at": row.ingested_at,
            "artifact": row.artifact,
            "certification_manifest": row.certification_manifest,
            "capability": {
                "key": "autonomous_quality_assurance",
                "status": "partial",
                "exists": True,
                "integrated": True,
                "reliably_operational": False,
                "clinical_validity_established": False,
                "evidence": [{
                    "source": "github_actions_quality_engine",
                    "ref": f"workflow_run:{row.source_workflow_run_id}",
                    "observed_at": row.ingested_at.isoformat() if row.ingested_at else None,
                    "revision": row.commit_sha,
                    "artifact_sha256": row.artifact_sha256,
                }],
                "dimensions": {
                    "contract_coverage": {
                        "status": "partial",
                        "contract_count": (
                            row.artifact.get("quality_test_evidence", {}).get("contract_count", 0)
                            if isinstance(row.artifact, dict) else 0
                        ),
                        "mapped_node_count": (
                            row.artifact.get("quality_test_evidence", {}).get("mapped_node_count", 0)
                            if isinstance(row.artifact, dict) else 0
                        ),
                        "reason": "passing_mapped_contract_tests_do_not_prove_all_failure_modes_are_covered",
                    },
                    "latest_test_run": {
                        "status": "partial",
                        "gate_result": row.gate_result,
                        "quality_test_result": row.quality_test_result,
                        "required_workflow_count": len(row.certification_manifest.get("workflow_runs", [])),
                        "exact_commit_sha": row.commit_sha,
                        "reason": "workflow_success_is_software_evidence_not_independent_clinical_validation",
                    },
                },
            },
            "scope": "system_level_software_quality_not_clinical_validity",
        }
        audit_target_id = str(row.id)
        audit_metadata = {
            "available": True,
            "commit_sha": row.commit_sha,
            "source_workflow_run_id": row.source_workflow_run_id,
        }

    _audit_learning_review(
        db, reviewer_id, "self_assessment.quality_evidence_accessed",
        "quality_engine_evidence", audit_target_id, audit_metadata,
    )
    db.commit()
    return response


@router.get("/registry")
def get_registry(
    reviewer_id: str = Depends(_learning_reviewer),
    db: Session = Depends(get_db),
):
    """Expose internal capability definitions only to an audited learning reviewer."""
    _audit_learning_review(
        db, reviewer_id, "self_assessment.registry_accessed",
        "capability", "registry",
        {"capability_count": len(CAPABILITY_REGISTRY), "registry_version": REGISTRY_VERSION},
    )
    db.commit()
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
def get_latest_assessment(request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db, required_permission="view_lcr")
    row = (
        db.query(SelfAssessmentSnapshot)
        .filter(
            SelfAssessmentSnapshot.person_id == str(person_id),
            SelfAssessmentSnapshot.caregiver_id == str(caregiver_id),
        )
        .order_by(SelfAssessmentSnapshot.created_at.desc(), SelfAssessmentSnapshot.id.desc())
        .first()
    )
    if row is None:
        return {"status": "unknown", "reason": "no_assessment_snapshot_exists", "assessment": None}
    stale_reasons = []
    latest_invalidation_event = db.query(SelfAssessmentInvalidationEvent).filter(
        SelfAssessmentInvalidationEvent.person_id == str(person_id),
        or_(
            SelfAssessmentInvalidationEvent.caregiver_id.is_(None),
            SelfAssessmentInvalidationEvent.caregiver_id == str(caregiver_id),
        ),
    ).order_by(
        SelfAssessmentInvalidationEvent.occurred_at.desc(),
        SelfAssessmentInvalidationEvent.id.desc(),
    ).first()
    if latest_invalidation_event is not None and latest_invalidation_event.occurred_at > row.assessed_at:
        stale_reasons.append("persisted_dependency_invalidation_event")
    if row.invalidated_at is not None:
        stale_reasons.append(row.invalidation_reason or "persisted_invalidation_event")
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
    latest_baseline = db.query(CaregiverWorkflowBaseline).filter(
        CaregiverWorkflowBaseline.person_id == str(person_id),
        CaregiverWorkflowBaseline.caregiver_id == str(caregiver_id),
    ).order_by(CaregiverWorkflowBaseline.recorded_at.desc(), CaregiverWorkflowBaseline.id.desc()).first()
    if latest_baseline is not None and latest_baseline.recorded_at > row.assessed_at:
        stale_reasons.append("caregiver_workflow_baseline_after_assessment")
    consent = db.query(ConsentRecord).filter_by(
        person_id=str(person_id), caregiver_id=str(caregiver_id),
    ).first()
    if consent is not None and consent.updated_at is not None and consent.updated_at > row.assessed_at:
        stale_reasons.append("caregiver_consent_changed_after_assessment")
    experience = (row.assessment.get("evidence_context") or {}).get("caregiver_experience_measurement") or {}
    if experience.get("learning_consent_active") is True:
        latest_usage = db.query(ProductUsageEvent).filter(
            ProductUsageEvent.person_id == str(person_id),
            ProductUsageEvent.caregiver_id == str(caregiver_id),
        ).order_by(ProductUsageEvent.received_at.desc(), ProductUsageEvent.id.desc()).first()
        if latest_usage is not None and latest_usage.received_at > row.assessed_at:
            stale_reasons.append("consented_product_usage_after_assessment")
    freshness = {
        "status": "stale" if stale_reasons else "fresh",
        "checked_at": datetime.now(timezone.utc),
        "invalidated_at": row.invalidated_at,
        "reasons": sorted(set(stale_reasons)),
        "invalidation_source": "postgresql_event_triggers_and_scoped_revision_cursors",
        "latest_invalidation_event": ({
            "source_table": latest_invalidation_event.source_table,
            "change_kind": latest_invalidation_event.change_kind,
            "occurred_at": latest_invalidation_event.occurred_at,
            "scope": "shared" if latest_invalidation_event.caregiver_id is None else "caregiver",
        } if latest_invalidation_event is not None else None),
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
def get_assessment_history(request: Request, limit: int = 20, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db, required_permission="view_lcr")
    bounded_limit = max(1, min(int(limit), 100))
    rows = (
        db.query(SelfAssessmentSnapshot)
        .filter(
            SelfAssessmentSnapshot.person_id == str(person_id),
            SelfAssessmentSnapshot.caregiver_id == str(caregiver_id),
        )
        .order_by(SelfAssessmentSnapshot.created_at.desc(), SelfAssessmentSnapshot.id.desc())
        .limit(bounded_limit)
        .all()
    )
    latest_event = db.query(SelfAssessmentInvalidationEvent).filter(
        SelfAssessmentInvalidationEvent.person_id == str(person_id),
        or_(
            SelfAssessmentInvalidationEvent.caregiver_id.is_(None),
            SelfAssessmentInvalidationEvent.caregiver_id == str(caregiver_id),
        ),
    ).order_by(
        SelfAssessmentInvalidationEvent.occurred_at.desc(),
        SelfAssessmentInvalidationEvent.id.desc(),
    ).first()
    return {"items": [
        {
            "id": row.id,
            "status": row.status,
            "fingerprint": row.fingerprint,
            "engine_version": row.engine_version,
            "assessed_at": row.assessed_at,
            "invalidated_at": row.invalidated_at,
            "invalidation_reason": row.invalidation_reason,
            "freshness": "stale" if (
                row.invalidated_at is not None
                or (latest_event is not None and latest_event.occurred_at > row.assessed_at)
            ) else "fresh",
        }
        for row in rows
    ]}



@contextmanager
def _assessment_person_lock(db: Session, person_id: str):
    """Serialize assessment snapshots against committed source mutations for one person."""
    connection = db.get_bind().connect()
    locked = False
    try:
        try:
            connection.execute(text("SET LOCAL lock_timeout = '60s'"))
            connection.execute(
                text("SELECT pg_advisory_lock(hashtext(:person_id), 0)"),
                {"person_id": str(person_id)},
            )
            connection.commit()
            locked = True
        except OperationalError as exc:
            connection.rollback()
            raise HTTPException(
                status_code=409,
                detail={"code": "self_assessment_dependency_lock_timeout", "retry_after_seconds": 30},
            ) from exc
        yield
    finally:
        if locked:
            try:
                connection.execute(
                    text("SELECT pg_advisory_unlock(hashtext(:person_id), 0)"),
                    {"person_id": str(person_id)},
                )
                connection.commit()
            except Exception:
                connection.rollback()
        connection.close()


@router.post("/run")
def run_self_assessment(
    request: Request,
    force_full: bool = False,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: Session = Depends(get_db),
):
    """Build and persist a read-only assessment from real PostgreSQL evidence."""
    person_id, caregiver_id = _scope(request, db, required_permission="view_lcr")
    if db.get_bind().dialect.name != "postgresql":
        raise HTTPException(status_code=503, detail="Self-assessment requires PostgreSQL")
    with _assessment_person_lock(db, str(person_id)):
        return _run_self_assessment_locked(
            str(person_id), str(caregiver_id), force_full, idempotency_key, db,
        )


def _run_self_assessment_locked(
    person_id: str,
    caregiver_id: str,
    force_full: bool,
    idempotency_key: str | None,
    db: Session,
):
    supplied_idempotency_key = idempotency_key.strip() if isinstance(idempotency_key, str) else None
    if force_full and not supplied_idempotency_key:
        raise HTTPException(
            status_code=400,
            detail="Idempotency-Key header is required for a forced full rebuild",
        )
    if supplied_idempotency_key and len(supplied_idempotency_key) > 128:
        raise HTTPException(status_code=422, detail="Idempotency-Key must be 128 characters or fewer")
    latest_snapshot = (
        db.query(SelfAssessmentSnapshot)
        .filter(
            SelfAssessmentSnapshot.person_id == str(person_id),
            SelfAssessmentSnapshot.caregiver_id == str(caregiver_id),
        )
        .order_by(SelfAssessmentSnapshot.created_at.desc(), SelfAssessmentSnapshot.id.desc())
        .first()
    )
    latest_event = db.query(SelfAssessmentInvalidationEvent).filter(
        SelfAssessmentInvalidationEvent.person_id == str(person_id),
        or_(
            SelfAssessmentInvalidationEvent.caregiver_id.is_(None),
            SelfAssessmentInvalidationEvent.caregiver_id == str(caregiver_id),
        ),
    ).order_by(
        SelfAssessmentInvalidationEvent.occurred_at.desc(),
        SelfAssessmentInvalidationEvent.id.desc(),
    ).first()
    run_started_at = db.execute(text("SELECT clock_timestamp()")).scalar_one()
    stale_before = run_started_at - timedelta(hours=2)
    stale_runs = db.query(SelfAssessmentRun).filter(
        SelfAssessmentRun.person_id == str(person_id),
        SelfAssessmentRun.caregiver_id == str(caregiver_id),
        SelfAssessmentRun.status == "running",
        SelfAssessmentRun.started_at < stale_before,
    ).all()
    for stale_run in stale_runs:
        stale_run.status = "failed"
        stale_run.failed_at = run_started_at
        stale_run.error_code = "stale_running_attempt_recovered"
        stale_run.updated_at = run_started_at

    run_key_material = {
        "person_id": str(person_id),
        "caregiver_id": str(caregiver_id),
        "force_full": bool(force_full),
        "caller_idempotency_key": supplied_idempotency_key if force_full else None,
        "latest_snapshot_id": None if force_full else (str(latest_snapshot.id) if latest_snapshot else None),
        "latest_invalidation_event_id": None if force_full else (str(latest_event.id) if latest_event else None),
        "engine_version": ENGINE_VERSION,
        "registry_version": REGISTRY_VERSION,
    }
    run_idempotency_key = hashlib.sha256(
        json.dumps(run_key_material, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    run = db.query(SelfAssessmentRun).filter(
        SelfAssessmentRun.person_id == str(person_id),
        SelfAssessmentRun.caregiver_id == str(caregiver_id),
        SelfAssessmentRun.idempotency_key == run_idempotency_key,
    ).with_for_update().first()
    if run is not None and run.status == "completed" and run.snapshot_id:
        completed_snapshot = db.query(SelfAssessmentSnapshot).filter(
            SelfAssessmentSnapshot.id == run.snapshot_id,
            SelfAssessmentSnapshot.person_id == str(person_id),
            SelfAssessmentSnapshot.caregiver_id == str(caregiver_id),
        ).first()
        if completed_snapshot is not None:
            db.commit()
            return {
                "id": completed_snapshot.id,
                "status": completed_snapshot.status,
                "engine_version": completed_snapshot.engine_version,
                "registry_version": completed_snapshot.registry_version,
                "fingerprint": completed_snapshot.fingerprint,
                "assessed_at": completed_snapshot.assessed_at,
                "assessment": completed_snapshot.assessment,
                "refresh": {
                    "mode": "incremental_noop",
                    "reason": "idempotent_completed_run_reused",
                    "reused_snapshot": True,
                    "affected_capabilities": [],
                    "source_event_count": 0,
                },
                "run": {
                    "id": run.id,
                    "status": run.status,
                    "attempt_count": run.attempt_count,
                    "idempotency_key": run.idempotency_key,
                },
            }
    if run is not None and run.status == "running":
        db.commit()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "self_assessment_run_in_progress",
                "run_id": run.id,
                "retry_after_seconds": 30,
            },
        )
    if run is None:
        run = SelfAssessmentRun(
            person_id=str(person_id),
            caregiver_id=str(caregiver_id),
            idempotency_key=run_idempotency_key,
            status="running",
            attempt_count=1,
            force_full=bool(force_full),
            engine_version=ENGINE_VERSION,
            registry_version=REGISTRY_VERSION,
            source_event_cursor=str(latest_event.id) if latest_event else None,
            started_at=run_started_at,
            updated_at=run_started_at,
        )
        db.add(run)
    else:
        run.status = "running"
        run.attempt_count = int(run.attempt_count or 0) + 1
        run.force_full = bool(force_full)
        run.engine_version = ENGINE_VERSION
        run.registry_version = REGISTRY_VERSION
        run.source_event_cursor = str(latest_event.id) if latest_event else None
        run.started_at = run_started_at
        run.completed_at = None
        run.failed_at = None
        run.error_code = None
        run.snapshot_id = None
        run.updated_at = run_started_at
    try:
        db.flush()
        run_id = str(run.id)
        run_attempt_count = int(run.attempt_count)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail={"code": "self_assessment_run_already_in_progress", "retry_after_seconds": 30},
        ) from exc

    dependencies_unchanged = (
        latest_snapshot is not None
        and latest_snapshot.engine_version == ENGINE_VERSION
        and latest_snapshot.registry_version == REGISTRY_VERSION
        and latest_snapshot.invalidated_at is None
        and (
            latest_event is None
            or latest_event.occurred_at <= latest_snapshot.assessed_at
        )
    )
    if dependencies_unchanged and not force_full:
        completed_at = db.execute(text("SELECT clock_timestamp()")).scalar_one()
        run_record = db.query(SelfAssessmentRun).filter(SelfAssessmentRun.id == run_id).one()
        run_record.status = "completed"
        run_record.snapshot_id = latest_snapshot.id
        run_record.completed_at = completed_at
        run_record.failed_at = None
        run_record.error_code = None
        run_record.updated_at = completed_at
        db.commit()
        return {
            "id": latest_snapshot.id,
            "status": latest_snapshot.status,
            "engine_version": latest_snapshot.engine_version,
            "registry_version": latest_snapshot.registry_version,
            "fingerprint": latest_snapshot.fingerprint,
            "assessed_at": latest_snapshot.assessed_at,
            "assessment": latest_snapshot.assessment,
            "refresh": {
                "mode": "incremental_noop",
                "reason": "no_dependency_events_since_last_snapshot",
                "reused_snapshot": True,
                "affected_capabilities": [],
                "source_event_count": 0,
            },
            "run": {
                "id": str(run_record.id),
                "status": run_record.status,
                "attempt_count": int(run_record.attempt_count or 0),
                "idempotency_key": run_record.idempotency_key,
            },
        }
    source_events = []
    if latest_snapshot is not None:
        source_events = db.query(SelfAssessmentInvalidationEvent).filter(
            SelfAssessmentInvalidationEvent.person_id == str(person_id),
            or_(
                SelfAssessmentInvalidationEvent.caregiver_id.is_(None),
                SelfAssessmentInvalidationEvent.caregiver_id == str(caregiver_id),
            ),
            SelfAssessmentInvalidationEvent.occurred_at > latest_snapshot.assessed_at,
        ).order_by(
            SelfAssessmentInvalidationEvent.occurred_at.asc(),
            SelfAssessmentInvalidationEvent.id.asc(),
        ).limit(501).all()
    source_tables = sorted({event.source_table for event in source_events})
    affected = {
        capability
        for source_table in source_tables
        for capability in SOURCE_CAPABILITY_DEPENDENCIES.get(source_table, ())
    }
    all_capabilities = [item[0] for item in CAPABILITY_REGISTRY]
    dependency_unknown = any(
        source_table not in SOURCE_CAPABILITY_DEPENDENCIES
        for source_table in source_tables
    )
    engine_registry_changed = (
        latest_snapshot is not None
        and (
            latest_snapshot.engine_version != ENGINE_VERSION
            or latest_snapshot.registry_version != REGISTRY_VERSION
        )
    )
    full_rebuild = (
        latest_snapshot is None or force_full or engine_registry_changed
        or len(source_events) > 500 or dependency_unknown or not affected
    )
    if full_rebuild:
        affected_capabilities = all_capabilities
    else:
        affected_capabilities = sorted(affected)
    refresh_mode = "full_rebuild" if full_rebuild else "incremental_recompute"
    try:
        assessed_at = db.execute(text("SELECT clock_timestamp()")).scalar_one()
        evidence, metrics, evidence_context = collect_lcr_capability_evidence(
            db, person_id=str(person_id), caregiver_id=str(caregiver_id),
            as_of=assessed_at,
        )
        if not full_rebuild and latest_snapshot is not None:
            evidence = merge_incremental_capability_evidence(
                latest_snapshot.assessment, evidence, affected_capabilities,
            )
        evidence_context["refresh_scope"] = {
            "mode": refresh_mode,
            "affected_capabilities": affected_capabilities,
            "source_tables": source_tables,
            "source_event_count": len(source_events),
            "source_event_scan_truncated": len(source_events) > 500,
            "dependency_mapping_unknown": dependency_unknown,
            "events": [{
                "id": str(event.id),
                "source_table": event.source_table,
                "source_record_id": event.source_record_id,
                "change_kind": event.change_kind,
                "occurred_at": event.occurred_at.isoformat(),
                "scope": "shared" if event.caregiver_id is None else "caregiver",
            } for event in source_events[:500]],
        }
        source_revision = evidence_context.get("source_revision")
        assessment = assess_capability_registry(
            evidence, source_revision=source_revision, as_of=assessed_at,
            quality_metrics=metrics, evidence_context=evidence_context,
        )
        snapshot = persist_assessment_snapshot(
            db, person_id=str(person_id), caregiver_id=str(caregiver_id),
            assessment=assessment,
        )
        completed_at = db.execute(text("SELECT clock_timestamp()")).scalar_one()
        run_record = db.query(SelfAssessmentRun).filter(SelfAssessmentRun.id == run_id).one()
        run_record.status = "completed"
        run_record.snapshot_id = snapshot.id
        run_record.completed_at = completed_at
        run_record.failed_at = None
        run_record.error_code = None
        run_record.updated_at = completed_at
        db.commit()
    except PermissionError as exc:
        db.rollback()
        _mark_assessment_run_failed(db, run_id, "assessment_scope_mismatch")
        raise HTTPException(status_code=403, detail="Assessment scope does not match the authorized care space") from exc
    except RuntimeError as exc:
        db.rollback()
        _mark_assessment_run_failed(db, run_id, "postgresql_required" if str(exc) == "self_assessment_requires_postgresql" else "runtime_error")
        if str(exc) == "self_assessment_requires_postgresql":
            raise HTTPException(status_code=503, detail="Self-assessment requires PostgreSQL") from exc
        raise
    except Exception as exc:
        db.rollback()
        _mark_assessment_run_failed(db, run_id, type(exc).__name__)
        raise
    return {
        "id": snapshot.id,
        "status": snapshot.status,
        "engine_version": snapshot.engine_version,
        "registry_version": snapshot.registry_version,
        "fingerprint": snapshot.fingerprint,
        "assessed_at": snapshot.assessed_at,
        "assessment": snapshot.assessment,
        "refresh": {
            "mode": refresh_mode,
            "reason": (
                "forced_rebuild" if force_full else
                "initial_assessment" if latest_snapshot is None else
                "engine_or_registry_version_changed" if engine_registry_changed else
                "dependency_events_recomputed" if refresh_mode == "incremental_recompute" else
                "unknown_or_wide_dependency_change"
            ),
            "reused_snapshot": False,
            "affected_capabilities": affected_capabilities,
            "source_event_count": len(source_events),
        },
        "run": {
            "id": run_id,
            "status": "completed",
            "attempt_count": run_attempt_count,
            "idempotency_key": run_idempotency_key,
        },
    }


@router.get("/runs")
def get_assessment_runs(
    request: Request,
    limit: int = 50,
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _scope(request, db, required_permission="view_lcr")
    bounded_limit = max(1, min(int(limit), 100))
    rows = db.query(SelfAssessmentRun).filter(
        SelfAssessmentRun.person_id == str(person_id),
        SelfAssessmentRun.caregiver_id == str(caregiver_id),
    ).order_by(
        SelfAssessmentRun.created_at.desc(),
        SelfAssessmentRun.id.desc(),
    ).limit(bounded_limit).all()
    return {
        "items": [{
            "id": row.id,
            "status": row.status,
            "attempt_count": row.attempt_count,
            "force_full": row.force_full,
            "engine_version": row.engine_version,
            "registry_version": row.registry_version,
            "source_event_cursor": row.source_event_cursor,
            "snapshot_id": row.snapshot_id,
            "started_at": row.started_at,
            "completed_at": row.completed_at,
            "failed_at": row.failed_at,
            "error_code": row.error_code,
            "created_at": row.created_at,
        } for row in rows],
    }


@router.get("/strategic-evolution")
def get_strategic_evolution_evidence(
    reviewer_id: str = Depends(_learning_reviewer),
    db: Session = Depends(get_db),
):
    """Connect the system-level capability to the existing k-anonymous learning and governed experiment pipeline.

    This operator-only view never joins individual caregiver records. It accepts
    only eligible aggregates meeting the existing distinct-subject threshold.
    """
    as_of = db.execute(text("SELECT clock_timestamp()")).scalar_one()
    eligible_aggregates = db.query(LearningAggregate).filter(
        LearningAggregate.distinct_people >= 5,
        LearningAggregate.minimum_subject_threshold >= 5,
        LearningAggregate.window_end >= as_of - timedelta(days=90),
    )
    decision_rows = db.query(LearningDecision, LearningAggregate).join(
        LearningAggregate, LearningAggregate.id == LearningDecision.aggregate_id,
    ).filter(
        LearningAggregate.distinct_people >= 5,
        LearningAggregate.minimum_subject_threshold >= 5,
        LearningAggregate.window_end >= as_of - timedelta(days=90),
    ).order_by(
        LearningDecision.created_at.desc(), LearningDecision.id.desc(),
    ).limit(201).all()
    decisions_truncated = len(decision_rows) > 200
    decisions = decision_rows[:200]
    improvement_rows = db.query(LearningImprovement, LearningAggregate).join(
        LearningAggregate, LearningAggregate.id == LearningImprovement.aggregate_id,
    ).filter(
        LearningAggregate.distinct_people >= 5,
        LearningAggregate.minimum_subject_threshold >= 5,
        LearningAggregate.window_end >= as_of - timedelta(days=90),
    ).order_by(
        LearningImprovement.updated_at.desc(), LearningImprovement.id.desc(),
    ).limit(201).all()
    improvements_truncated = len(improvement_rows) > 200
    improvements = improvement_rows[:200]
    execution_rows = db.query(LearningChangeExecution, LearningImprovement, LearningAggregate).join(
        LearningImprovement, LearningImprovement.id == LearningChangeExecution.improvement_id,
    ).join(
        LearningAggregate, LearningAggregate.id == LearningImprovement.aggregate_id,
    ).filter(
        LearningAggregate.distinct_people >= 5,
        LearningAggregate.minimum_subject_threshold >= 5,
        LearningAggregate.window_end >= as_of - timedelta(days=90),
    ).order_by(
        LearningChangeExecution.updated_at.desc(), LearningChangeExecution.id.desc(),
    ).limit(201).all()
    executions_truncated = len(execution_rows) > 200
    executions = execution_rows[:200]

    evidence = []
    for decision, aggregate in decisions:
        evidence.append({
            "source": "learning_decisions",
            "ref": str(decision.id),
            "observed_at": decision.updated_at.isoformat(),
            "revision": str(decision.algorithm_version),
        })
    for improvement, aggregate in improvements:
        evidence.append({
            "source": "learning_improvements",
            "ref": str(improvement.id),
            "observed_at": (improvement.verified_at or improvement.updated_at).isoformat(),
            "revision": str(improvement.status),
        })
    for execution, improvement, aggregate in executions:
        evidence.append({
            "source": "learning_change_executions",
            "ref": str(execution.id),
            "observed_at": (execution.release_recorded_at or execution.updated_at).isoformat(),
            "revision": str(execution.release_status),
        })

    verified = [
        improvement for improvement, aggregate in improvements
        if improvement.status == "verified"
        and improvement.verified_at is not None
        and isinstance(improvement.verification_evidence, dict)
        and bool(improvement.verification_evidence)
    ]
    recurring = [
        decision for decision, aggregate in decisions
        if decision.status not in {"stale", "rejected"}
    ]
    source_revision = _digest({
        "decisions": [(str(row.id), row.updated_at.isoformat()) for row, _ in decisions],
        "improvements": [(str(row.id), row.updated_at.isoformat(), row.status) for row, _ in improvements],
        "executions": [(str(row.id), row.updated_at.isoformat(), row.release_status) for row, _, _ in executions],
    })
    capability = {
        "key": "strategic_capability_evolution",
        "status": "partial" if evidence else "insufficient_evidence",
        "exists": True,
        "integrated": bool(decisions or improvements),
        "adequate_evidence": bool(evidence),
        "reliably_operational": False,
        "demonstrated_improvement": bool(verified),
        "evidence": evidence,
        "source_revision": source_revision,
        "assessed_at": as_of.isoformat(),
        "dimensions": {
            "recurring_weaknesses": {
                "status": "partial" if recurring else "insufficient_evidence",
                "evidence_count": len(recurring),
                "sources": ["learning_decisions", "learning_aggregates"],
                "reasons": ["k_anonymous_eligible_learning_decisions_found"] if recurring else ["no_recent_eligible_learning_decisions"],
            },
            "verified_experiments": {
                "status": "partial" if verified else "insufficient_evidence",
                "evidence_count": len(verified),
                "sources": ["learning_improvements", "learning_change_executions"],
                "reasons": ["human_verified_experiment_evidence_found"] if verified else ["no_verified_experiment_evidence_in_eligible_population"],
            },
        },
        "limitations": [
            "only k_anonymous_aggregates_with_at_least_five_distinct_people_are_included",
            "a verified experiment is not proof of production deployment or universal benefit",
            "decision_and_experiment_evidence_is_capped_at_two_hundred_rows_per_type",
            "caregiver_level records are never joined into this system_level assessment",
        ],
        "counts": {
            "eligible_aggregate_count": eligible_aggregates.count(),
            "decision_sample_count": len(decisions),
            "decision_sample_truncated": decisions_truncated,
            "improvement_sample_count": len(improvements),
            "improvement_sample_truncated": improvements_truncated,
            "verified_improvement_sample_count": len(verified),
            "change_execution_sample_count": len(executions),
            "change_execution_sample_truncated": executions_truncated,
        },
    }
    _audit_learning_review(
        db, reviewer_id, "self_assessment.strategic_evolution_accessed",
        "capability", "strategic_capability_evolution",
        {"decision_sample_count": len(decisions), "improvement_sample_count": len(improvements), "verified_sample_count": len(verified)},
    )
    db.commit()
    return {
        "engine_version": ENGINE_VERSION,
        "registry_version": REGISTRY_VERSION,
        "assessment_scope": "system_level_k_anonymous_product_learning",
        "as_of": as_of.isoformat(),
        "capability": capability,
    }
