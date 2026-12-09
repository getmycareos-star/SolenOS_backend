"""Reviewer API for evidence assessment, prioritization and decision governance."""
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.learning_decision import LearningDecision
from app.models.learning_system import LearningAggregate, LearningImprovement
from app.services.learning_decision_engine import assess_learning_decisions, ALGORITHM_VERSION
from app.services.learning_experiments import baseline_hash, design_gaps
from app.api.learning_system import (
    _learning_reviewer, _learning_reviewer_writer, _audit_learning_review,
    _safe_learning_text, _safe_metrics, ImprovementCreateInput, _apply_design,
)

router = APIRouter(prefix="/learning/decisions", tags=["improvement-decisions"])


class DecisionDisposition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str
    decision_note: str = Field(min_length=8, max_length=500)

    @field_validator("status")
    @classmethod
    def valid_status(cls, value):
        if value not in {"accepted", "deferred", "rejected"}:
            raise ValueError("Unsupported decision disposition")
        return value


def _decision_payload(row: LearningDecision):
    return {
        "id": row.id,
        "aggregate_id": row.aggregate_id,
        "algorithm_version": row.algorithm_version,
        "priority_score": row.priority_score,
        "priority_band": row.priority_band,
        "weakness_type": row.weakness_type,
        "evidence_quality": row.evidence_quality,
        "impact_assessment": row.impact_assessment,
        "strategy_options": row.strategy_options,
        "dimensions": row.dimensions,
        "evidence_snapshot": row.evidence_snapshot,
        "evidence_gaps": row.evidence_gaps,
        "recommendation": row.recommendation,
        "status": row.status,
        "decision_note": row.decision_note,
        "reviewer_id": row.reviewer_id,
        "reviewed_at": row.reviewed_at,
        "improvement_id": row.improvement_id,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


@router.post("/assess")
def run_decision_assessment(
    reviewer_id: str = Depends(_learning_reviewer_writer),
    db: Session = Depends(get_db),
):
    """Recompute current decision candidates from eligible k-anonymous aggregates."""
    try:
        counts = assess_learning_decisions(db)
        _audit_learning_review(
            db, reviewer_id, "learning.decisions_assessed", "learning_decision",
            ALGORITHM_VERSION, counts,
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"algorithm_version": ALGORITHM_VERSION, **counts}


@router.get("")
def list_decisions(
    status: str = "all",
    limit: int = 100,
    reviewer_id: str = Depends(_learning_reviewer),
    db: Session = Depends(get_db),
):
    allowed = {"all", "candidate", "accepted", "deferred", "rejected", "proposal_created", "stale"}
    if status not in allowed:
        raise HTTPException(status_code=422, detail="Unsupported decision status filter.")
    limit = max(1, min(int(limit), 200))
    query = db.query(LearningDecision)
    if status != "all":
        query = query.filter(LearningDecision.status == status)
    rows = query.order_by(
        LearningDecision.priority_score.desc(),
        LearningDecision.created_at.desc(),
    ).limit(limit).all()
    _audit_learning_review(
        db, reviewer_id, "learning.decisions_accessed", "learning_decision", "list",
        {"returned": len(rows), "status_filter": status},
    )
    db.commit()
    return {
        "reviewer_id": reviewer_id,
        "algorithm_version": ALGORITHM_VERSION,
        "decisions": [_decision_payload(row) for row in rows],
    }


@router.patch("/{decision_id}")
def set_decision_disposition(
    decision_id: str,
    payload: DecisionDisposition,
    reviewer_id: str = Depends(_learning_reviewer_writer),
    db: Session = Depends(get_db),
):
    row = db.query(LearningDecision).filter(
        LearningDecision.id == decision_id,
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Improvement decision was not found.")
    aggregate = db.query(LearningAggregate).filter(
        LearningAggregate.id == row.aggregate_id,
        LearningAggregate.distinct_people >= 5,
        LearningAggregate.minimum_subject_threshold >= 5,
    ).with_for_update().first()
    row = db.query(LearningDecision).filter(
        LearningDecision.id == decision_id,
    ).with_for_update().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Improvement decision was not found.")
    if row.status != "candidate":
        raise HTTPException(status_code=409, detail="Only a current undecided candidate can receive a reviewer disposition.")
    snapshot = row.evidence_snapshot or {}
    if aggregate is None or aggregate.window_end < datetime.now(timezone.utc) - timedelta(days=30) or (
        int(snapshot.get("event_count", -1)) != aggregate.event_count
        or int(snapshot.get("distinct_people", -1)) != aggregate.distinct_people
        or snapshot.get("window_start") != aggregate.window_start.date().isoformat()
        or snapshot.get("window_end") != aggregate.window_end.date().isoformat()
        or row.population_digest != aggregate.subject_population_digest
    ):
        raise HTTPException(status_code=409, detail="The source evidence changed or expired; reassess before deciding.")
    note = _safe_learning_text(payload.decision_note, "Decision note")
    if not note:
        raise HTTPException(status_code=422, detail="A decision rationale is required.")
    row.status = payload.status
    row.decision_note = note
    row.reviewer_id = reviewer_id
    row.reviewed_at = datetime.now(timezone.utc)
    _audit_learning_review(
        db, reviewer_id, "learning.decision_disposition_set", "learning_decision", row.id,
        {"status": row.status, "priority_score": row.priority_score, "weakness_type": row.weakness_type},
    )
    db.commit()
    return _decision_payload(row)


@router.post("/{decision_id}/proposal", status_code=201)
def create_proposal_from_decision(
    decision_id: str,
    payload: ImprovementCreateInput,
    reviewer_id: str = Depends(_learning_reviewer_writer),
    db: Session = Depends(get_db),
):
    """Convert an accepted decision into a normal governed experiment proposal."""
    decision = db.query(LearningDecision).filter(
        LearningDecision.id == decision_id,
    ).first()
    if decision is None:
        raise HTTPException(status_code=404, detail="Improvement decision was not found.")
    if decision.status != "accepted":
        raise HTTPException(status_code=409, detail="Only an accepted decision can become an improvement proposal.")
    if decision.improvement_id:
        raise HTTPException(status_code=409, detail="This decision already has an improvement proposal.")
    if payload.aggregate_id != decision.aggregate_id:
        raise HTTPException(status_code=422, detail="Proposal aggregate must match the accepted decision evidence.")
    aggregate = db.query(LearningAggregate).filter(
        LearningAggregate.id == decision.aggregate_id,
        LearningAggregate.distinct_people >= 5,
        LearningAggregate.minimum_subject_threshold >= 5,
        LearningAggregate.window_end >= datetime.now(timezone.utc) - timedelta(days=30),
    ).with_for_update().first()
    if aggregate is None:
        raise HTTPException(status_code=409, detail="The source aggregate is no longer eligible or has expired.")
    decision = db.query(LearningDecision).filter(
        LearningDecision.id == decision_id,
    ).with_for_update().first()
    if decision is None:
        raise HTTPException(status_code=404, detail="Improvement decision was not found.")
    if decision.status != "accepted" or decision.improvement_id:
        raise HTTPException(status_code=409, detail="The decision changed before proposal creation.")
    snapshot = decision.evidence_snapshot or {}
    if (
        int(snapshot.get("event_count", -1)) != aggregate.event_count
        or int(snapshot.get("distinct_people", -1)) != aggregate.distinct_people
        or snapshot.get("window_start") != aggregate.window_start.date().isoformat()
        or snapshot.get("window_end") != aggregate.window_end.date().isoformat()
        or decision.population_digest != aggregate.subject_population_digest
    ):
        raise HTTPException(status_code=409, detail="The evidence population changed; reassess before proposing an intervention.")
    if not payload.success_criteria or not payload.baseline_metrics:
        raise HTTPException(status_code=422, detail="A proposal requires explicit success criteria and baseline metrics.")

    baseline = _safe_metrics(payload.baseline_metrics)
    baseline["source_event_count"] = aggregate.event_count
    baseline["source_distinct_people"] = aggregate.distinct_people
    title = _safe_learning_text(payload.title, "Proposal title")
    hypothesis = _safe_learning_text(payload.hypothesis, "Proposal hypothesis")
    if not title or not hypothesis:
        raise HTTPException(status_code=422, detail="Proposal title and hypothesis are required.")
    improvement = LearningImprovement(
        aggregate_id=aggregate.id,
        title=title,
        hypothesis=hypothesis,
        status="proposed",
        success_criteria=_safe_metrics(payload.success_criteria),
        baseline_metrics=baseline,
        baseline_sha256=baseline_hash(aggregate.fingerprint, baseline),
        result_metrics={},
        reviewer_id=reviewer_id,
        cohort={},
        guardrails={},
        stop_conditions={},
        evaluation_plan={},
        verification_evidence={},
    )
    _apply_design(improvement, payload)
    db.add(improvement)
    db.flush()
    decision.status = "proposal_created"
    decision.improvement_id = improvement.id
    decision.reviewer_id = reviewer_id
    decision.reviewed_at = datetime.now(timezone.utc)
    _audit_learning_review(
        db, reviewer_id, "learning.improvement_proposed_from_decision",
        "learning_decision", decision.id,
        {"improvement_id": improvement.id, "aggregate_id": aggregate.id},
    )
    _audit_learning_review(
        db, reviewer_id, "learning.improvement_proposed",
        "learning_improvement", improvement.id,
        {"aggregate_id": aggregate.id, "status": "proposed", "source_decision_id": decision.id},
    )
    db.commit()
    return {
        "id": improvement.id,
        "status": improvement.status,
        "aggregate_id": improvement.aggregate_id,
        "source_decision_id": decision.id,
        "baseline_sha256": improvement.baseline_sha256,
        "design_gaps": design_gaps(improvement),
    }



@router.get("/memory")
def list_improvement_memory(
    weakness_type: str | None = None,
    limit: int = 50,
    reviewer_id: str = Depends(_learning_reviewer),
    db: Session = Depends(get_db),
):
    """Return prior interventions and measured outcomes for future human decisions."""
    limit = max(1, min(int(limit), 100))
    query = db.query(LearningDecision, LearningImprovement).join(
        LearningImprovement,
        LearningDecision.improvement_id == LearningImprovement.id,
    )
    if weakness_type:
        if not weakness_type.replace("_", "").isalnum() or len(weakness_type) > 48:
            raise HTTPException(status_code=422, detail="Invalid weakness type filter.")
        query = query.filter(LearningDecision.weakness_type == weakness_type)
    rows = query.order_by(LearningImprovement.updated_at.desc()).limit(limit).all()
    memory = []
    for decision, improvement in rows:
        if improvement.status == "verified":
            outcome = "verified_success_criteria_and_exact_ci_evidence"
        elif improvement.status == "rejected":
            outcome = "rejected_or_stopped_not_a_verified_failure"
        else:
            outcome = "not_yet_verified"
        memory.append({
            "decision_id": decision.id,
            "weakness_type": decision.weakness_type,
            "priority_score": decision.priority_score,
            "recommendation": decision.recommendation,
            "impact_assessment": decision.impact_assessment,
            "strategy_options": decision.strategy_options,
            "decision_note": decision.decision_note,
            "intervention": {
                "title": improvement.title,
                "hypothesis": improvement.hypothesis,
                "status": improvement.status,
                "success_criteria": improvement.success_criteria,
                "baseline_metrics": improvement.baseline_metrics,
                "result_metrics": improvement.result_metrics,
                "verification_note": improvement.verification_note,
                "verification_commit_sha": (improvement.verification_evidence or {}).get("commit_sha"),
                "verification_workflow_run_id": (improvement.verification_evidence or {}).get("workflow_run_id"),
                "verified_at": improvement.verified_at,
            },
            "outcome_classification": outcome,
            "evidence_gaps": decision.evidence_gaps,
            "evidence_quality": decision.evidence_quality,
        })
    _audit_learning_review(
        db, reviewer_id, "learning.improvement_memory_accessed", "learning_decision", "memory",
        {"returned": len(memory), "weakness_type_filter": weakness_type or "all"},
    )
    db.commit()
    return {"reviewer_id": reviewer_id, "memory": memory}
