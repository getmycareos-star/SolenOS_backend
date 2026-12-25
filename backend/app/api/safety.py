from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session
from typing import List, Optional, Dict, Any
from datetime import datetime, timezone
from app.core.database import get_db
from app.models.care import Evidence, Caregiver
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.care_continuity import CareAssertion
from app.api.care_delta import _scoped_identity
from app.services.caregiver_permissions import require_caregiver_permission
from app.schemas.safety import (
    SafetyContractInput,
    SafetyContractOutput,
    SafetyDecisionObject,
    SafetyEvent,
    SafetyAuditRecord,
    EscalationObject,
    SafetyBenchmarkCase,
    SafetyEvaluationResult,
    SafetyBlindSpot,
    SafetyFeedback,
    SafetyRegressionCheck,
    SafetyDecision,
    RiskClass,
    ClaimType,
    EscalationDestination,
    EscalationStatus,
    SafetyInvariantViolation,
    SafetyEventType,
    SafetyPolicyRule,
)
from app.core.evidence_status import RETIRED_EVIDENCE_STATUSES
from app.core.safety_enums import (
    EscalationStatus as EscalationStatusEnum,
    SourceAuthority,
    SourceQuality,
    CurrentnessStatus,
)
from app.models.safety import (
    SafetyEventModel,
    SafetyAuditRecordModel,
    EscalationModel,
    SafetyPolicyRuleModel,
    SafetyBenchmarkCaseModel,
    SafetyBlindSpotModel,
    SafetyFeedbackModel,
)
from app.services.safety import SafetyEngine
from app.services.risk_escalation import EscalationEngine
from app.services.safety_evaluation import SafetyEvaluationSuite
from app.services.safety_vulnerability_intelligence import load_safety_vulnerability_intelligence
from app.services.assertion_currentness import load_current_assertion_ids
from app.services.safety_incident_lifecycle import (
    append_incident_event,
    list_incidents,
    lock_incident_journal,
    validate_hazard_mitigation,
    validate_residual_risk_review,
    validate_incident_creation,
    validate_status_change,
    build_incident_downstream_signals,
    build_incident_recurrence,
    validate_supervision_review,
    incident_follow_up_resolution_block_reason,
    incident_resolution_block_reason,
    validate_follow_up_creation,
    validate_follow_up_status_change, follow_up_source_block_reason,
    validate_follow_up_reassignment,
)
import uuid
import os
import hmac

router = APIRouter()


@router.get("/vulnerability-intelligence/{person_id}")
def get_safety_vulnerability_intelligence(
    person_id: str,
    request: Request,
    limit: int = Query(default=2000, ge=1, le=2000),
    db: Session = Depends(get_db),
):
    """Read-only safety projection over accepted, person-scoped LCR observations."""
    _require_safety_permission(request, db, "view_lcr")
    authorized_person_id, _ = _scoped_identity(request, db)
    if person_id != authorized_person_id:
        raise HTTPException(
            status_code=403,
            detail="Safety intelligence is scoped to the authenticated care record",
        )
    try:
        result = load_safety_vulnerability_intelligence(
            db, authorized_person_id, limit=limit,
        )
        incidents = list_incidents(db, authorized_person_id, include_closed=True)
        active_incidents = [
            item for item in incidents
            if item["status"] not in {"resolved", "dismissed"}
        ]
        result["incident_workflow"] = {
            "incidents": incidents,
            "active_incident_count": len(active_incidents),
            "unresolved_incident_count": sum(
                1 for item in active_incidents
                if item["status"] in {"open", "under_review", "action_planned"}
            ),
            "monitoring_incident_count": sum(
                1 for item in active_incidents if item["status"] == "monitoring"
            ),
            "resolved_incidents_are_not_erased": True,
            "reported_hazard_mitigation_is_not_verified": True,
            "incident_state_is_caregiver_workflow_not_clinical_confirmation": True,
        }
        result["incident_patterns"] = build_incident_recurrence(incidents)
        result["downstream_review_signals"] = build_incident_downstream_signals(incidents)
        return result
    except Exception:
        # Fail closed: do not turn a retrieval failure into an empty/clear screen.
        import logging
        logging.getLogger(__name__).exception(
            "Safety vulnerability intelligence retrieval failed for scoped care record"
        )
        raise HTTPException(
            status_code=503,
            detail="Safety information could not be checked. Retry the review; this is not a clear safety result.",
        )


def _require_internal_access(request: Request) -> None:
    expected = os.getenv("SOLENOS_INTERNAL_API_KEY")
    supplied = request.headers.get("x-solenos-internal-key", "")
    if not expected or not supplied or not hmac.compare_digest(expected, supplied):
        # Do not reveal internal operational endpoints to public clients.
        raise HTTPException(status_code=404, detail="Not found")


def _require_safety_permission(request: Request, db: Session, permission: str) -> tuple[str, str]:
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(
        db, person_id, caregiver_id, permission,
        request_id=getattr(request.state, "request_id", None),
    )
    return str(person_id), str(caregiver_id)


def _sanitize_client_review_flags(
    input_data: SafetyContractInput, db: Session, person_id: str
) -> SafetyContractInput:
    """Bind caller references to stored same-person source text and discard caller-assigned trust."""
    supplied = input_data.evidence_references
    evidence_ids = [item.evidence_id for item in supplied]
    if len(evidence_ids) != len(set(evidence_ids)):
        raise HTTPException(status_code=422, detail="Duplicate evidence IDs are not allowed")
    if len(evidence_ids) > 100:
        raise HTTPException(status_code=422, detail="At most 100 evidence references may be evaluated")
    persisted = {}
    if evidence_ids:
        rows = db.query(Evidence).filter(
            Evidence.person_id == person_id,
            Evidence.id.in_(evidence_ids),
            Evidence.evidence_status.is_(None) | (Evidence.evidence_status != "deleted_by_caregiver"),
        ).all()
        persisted = {row.id: row for row in rows}
        if len(persisted) != len(evidence_ids):
            raise HTTPException(
                status_code=404,
                detail="One or more evidence records were not found in this care record",
            )

    evidence = []
    for item in supplied:
        row = persisted[item.evidence_id]
        source_text = row.source_text or ""
        start, end, span = item.source_span_start, item.source_span_end, item.source_span
        if start is not None or end is not None:
            if start is None or end is None or start < 0 or end < start or end > len(source_text):
                start, end, span = None, None, None
            else:
                actual_span = source_text[start:end]
                if not actual_span or (span is not None and span != actual_span):
                    start, end, span = None, None, None
                else:
                    span = actual_span
        elif span is not None and span not in source_text:
            span = None
        evidence.append(item.model_copy(update={
            "source_text": source_text,
            "source_span": span,
            "source_span_start": start,
            "source_span_end": end,
            "authority": SourceAuthority.UNKNOWN,
            "quality": SourceQuality.UNVERIFIED,
            "currentness": CurrentnessStatus.UNKNOWN_CURRENCY,
            "confidence": None,
            "document_time": None,
            "uploaded_at": row.uploaded_at,
            "supports_claim": False,
            "contradicts_claim": False,
            "reviewed_support": None,
        }))
    return input_data.model_copy(update={"evidence_references": evidence})


@router.post("/evaluate", response_model=SafetyContractOutput)
def evaluate_safety(input_data: SafetyContractInput, request: Request, db: Session = Depends(get_db)):
    _require_safety_permission(request, db, "view_lcr")
    person_id, _ = _scoped_identity(request, db)
    if input_data.person_id != person_id:
        raise HTTPException(status_code=403, detail="Safety evaluation is scoped to the authenticated care record")
    engine = SafetyEngine()
    sanitized_input = _sanitize_client_review_flags(input_data, db, person_id).model_copy(update={"person_id": person_id, "user_role": "caregiver"})
    return engine.evaluate(sanitized_input)


@router.post("/validate-response", response_model=SafetyDecisionObject)
def validate_response(
    candidate_response: str,
    claims: List[str],
    evidence_ids: List[str],
    risk_class: RiskClass,
    request: Request,
    db: Session = Depends(get_db),
):
    _require_safety_permission(request, db, "view_lcr")
    """Validate only against evidence IDs that exist in the authenticated care record."""
    person_id, _ = _scoped_identity(request, db)
    if len(evidence_ids) != len(set(evidence_ids)):
        raise HTTPException(status_code=422, detail="Duplicate evidence IDs are not allowed")
    if len(evidence_ids) > 100:
        raise HTTPException(status_code=422, detail="At most 100 evidence IDs may be validated at once")
    if evidence_ids:
        found = db.query(Evidence.id).filter(
            Evidence.person_id == person_id,
            Evidence.id.in_(evidence_ids),
        ).count()
        if found != len(evidence_ids):
            # Do not reveal whether an ID exists in another person's care record.
            raise HTTPException(status_code=404, detail="One or more evidence records were not found in this care record")
    engine = SafetyEngine()
    decision = engine.validate_response(candidate_response, claims, evidence_ids, risk_class)
    return decision


@router.post("/audit", response_model=SafetyAuditRecord)
def create_safety_audit(input_data: SafetyContractInput, output: SafetyContractOutput, request: Request, final_output: Optional[str] = None, db: Session = Depends(get_db)):
    _require_safety_permission(request, db, "add_evidence")
    person_id, _ = _scoped_identity(request, db)
    if input_data.person_id != person_id:
        raise HTTPException(status_code=403, detail="Safety audit is scoped to the authenticated care record")
    engine = SafetyEngine()
    # Recompute the audit decision server-side. The caller-supplied output is
    # accepted only for API compatibility and is never treated as proof.
    sanitized_input = _sanitize_client_review_flags(input_data, db, person_id).model_copy(update={"person_id": person_id, "user_role": "caregiver"})
    verified_output = engine.evaluate(sanitized_input)
    audit_data = engine.create_safety_audit(sanitized_input, verified_output, final_output)
    db_audit = SafetyAuditRecordModel(**audit_data)
    db.add(db_audit)
    db.commit()
    db.refresh(db_audit)
    return db_audit


@router.get("/audit/{person_id}", response_model=List[SafetyAuditRecord])
def list_safety_audits(person_id: str, request: Request, limit: int = 50, db: Session = Depends(get_db)):
    _require_safety_permission(request, db, "view_lcr")
    authorized_person_id, _ = _scoped_identity(request, db)
    if person_id != authorized_person_id:
        raise HTTPException(status_code=403, detail="Safety audit history is scoped to the authenticated care record")
    bounded_limit = max(1, min(limit, 200))
    return (
        db.query(SafetyAuditRecordModel)
        .filter(SafetyAuditRecordModel.person_id == authorized_person_id)
        .order_by(SafetyAuditRecordModel.timestamp.desc())
        .limit(bounded_limit)
        .all()
    )


@router.post("/escalations", response_model=EscalationObject)
def create_escalation(
    request: Request,
    person_id: str,
    affected_person_id: str,
    trigger: str,
    risk_category: RiskClass,
    recommended_reviewer: EscalationDestination,
    urgency: str = "routine",
    evidence_ids: Optional[List[str]] = Query(default=None),
    uncertainty: Optional[str] = None,
    provenance: Optional[str] = None,
    db: Session = Depends(get_db),
):
    _require_safety_permission(request, db, "add_evidence")
    authorized_person_id, _ = _scoped_identity(request, db)
    if person_id != authorized_person_id or affected_person_id != authorized_person_id:
        raise HTTPException(status_code=403, detail="Escalation is scoped to the authenticated care record")
    linked_ids = list(evidence_ids or [])
    if len(linked_ids) != len(set(linked_ids)):
        raise HTTPException(status_code=422, detail="Duplicate evidence IDs are not allowed")
    if len(linked_ids) > 100:
        raise HTTPException(status_code=422, detail="At most 100 evidence references may be linked")
    if linked_ids:
        found = db.query(Evidence.id).filter(
            Evidence.person_id == authorized_person_id,
            Evidence.id.in_(linked_ids),
        ).count()
        if found != len(linked_ids):
            raise HTTPException(status_code=404, detail="One or more evidence records were not found in this care record")
    escalation_engine = EscalationEngine()
    escalation_data = escalation_engine.determine_escalation(risk_category, trigger, authorized_person_id)

    db_escalation = EscalationModel(
        id=str(uuid.uuid4()),
        person_id=authorized_person_id,
        affected_person_id=authorized_person_id,
        trigger=trigger,
        risk_category=risk_category,
        evidence_ids=linked_ids,
        uncertainty=uncertainty,
        recommended_reviewer=escalation_data["destination"],
        urgency=escalation_data["urgency"],
        status=EscalationStatusEnum.DETECTED,
        timestamp=datetime.now(timezone.utc),
        provenance=provenance,
    )
    db.add(db_escalation)
    db.commit()
    db.refresh(db_escalation)
    return db_escalation


@router.get("/escalations/{person_id}", response_model=List[EscalationObject])
def list_escalations(person_id: str, request: Request, status: Optional[EscalationStatus] = None, db: Session = Depends(get_db)):
    _require_safety_permission(request, db, "view_lcr")
    authorized_person_id, _ = _scoped_identity(request, db)
    if person_id != authorized_person_id:
        raise HTTPException(status_code=403, detail="Escalation history is scoped to the authenticated care record")
    query = db.query(EscalationModel).filter(EscalationModel.person_id == authorized_person_id)
    if status:
        query = query.filter(EscalationModel.status == status)
    return query.order_by(EscalationModel.timestamp.desc()).all()


@router.patch("/escalations/{escalation_id}")
def update_escalation(
    escalation_id: str,
    request: Request,
    status: EscalationStatus,
    decision: Optional[str] = None,
    reviewer_identity: Optional[str] = None,
    resolution: Optional[str] = None,
    db: Session = Depends(get_db),
):
    _require_safety_permission(request, db, "correct_records")
    authorized_person_id, caregiver_id = _scoped_identity(request, db)
    db_escalation = db.query(EscalationModel).filter(
        EscalationModel.id == escalation_id,
        EscalationModel.person_id == authorized_person_id,
    ).first()
    if not db_escalation:
        raise HTTPException(status_code=404, detail="Escalation not found in this care record")

    db_escalation.status = status
    if decision:
        db_escalation.decision = decision
    # Never accept a caller-supplied reviewer identity as audit attribution.
    db_escalation.reviewer_identity = caregiver_id
    if resolution:
        db_escalation.resolution = resolution
    if status in (EscalationStatusEnum.RESOLVED, EscalationStatusEnum.DISMISSED):
        db_escalation.resolved_at = datetime.now(timezone.utc)

    db.commit()
    db.refresh(db_escalation)
    return db_escalation


@router.post("/events", response_model=SafetyEvent)
def create_safety_event(
    event_type: SafetyEventType,
    request: Request,
    person_id: str,
    subject_type: str,
    subject_id: str,
    description: str,
    safety_decision_id: Optional[str] = None,
    escalation_id: Optional[str] = None,
    violations: Optional[List[SafetyInvariantViolation]] = None,
    policy_references: Optional[List[str]] = None,
    input_claims: Optional[List[str]] = None,
    evidence_ids: Optional[List[str]] = None,
    final_output: Optional[str] = None,
    reviewer_id: Optional[str] = None,
    override_reason: Optional[str] = None,
    created_by_caregiver_id: Optional[str] = None,
    db: Session = Depends(get_db),
):
    _require_safety_permission(request, db, "add_evidence")
    authorized_person_id, caregiver_id = _scoped_identity(request, db)
    if person_id != authorized_person_id:
        raise HTTPException(status_code=403, detail="Safety events are scoped to the authenticated care record")
    if subject_type == "safety_incident":
        raise HTTPException(
            status_code=422,
            detail="Safety incident journal events must use the incident lifecycle endpoint",
        )
    if evidence_ids:
        found = db.query(Evidence.id).filter(Evidence.person_id == authorized_person_id, Evidence.id.in_(evidence_ids)).count()
        if found != len(set(evidence_ids)) or len(evidence_ids) != len(set(evidence_ids)):
            raise HTTPException(status_code=404, detail="One or more evidence records were not found in this care record")
    if escalation_id and not db.query(EscalationModel.id).filter(EscalationModel.id == escalation_id, EscalationModel.person_id == authorized_person_id).first():
        raise HTTPException(status_code=404, detail="Escalation not found in this care record")
    db_event = SafetyEventModel(
        id=str(uuid.uuid4()),
        event_type=event_type,
        person_id=person_id,
        subject_type=subject_type,
        subject_id=subject_id,
        description=description,
        safety_decision_id=safety_decision_id,
        escalation_id=escalation_id,
        violations=[v.value for v in violations] if violations else [],
        policy_references=policy_references or [],
        input_claims=input_claims or [],
        evidence_ids=evidence_ids or [],
        final_output=final_output,
        reviewer_id=caregiver_id if reviewer_id else None,
        override_reason=override_reason,
        timestamp=datetime.now(timezone.utc),
        created_by_caregiver_id=caregiver_id,
    )
    db.add(db_event)
    db.commit()
    db.refresh(db_event)
    return db_event


@router.get("/events/{person_id}", response_model=List[SafetyEvent])
def list_safety_events(person_id: str, request: Request, limit: int = 50, db: Session = Depends(get_db)):
    _require_safety_permission(request, db, "view_lcr")
    authorized_person_id, _ = _scoped_identity(request, db)
    if person_id != authorized_person_id:
        raise HTTPException(status_code=403, detail="Safety event history is scoped to the authenticated care record")
    return (
        db.query(SafetyEventModel)
        .filter(
            SafetyEventModel.person_id == authorized_person_id,
            SafetyEventModel.subject_type != "safety_incident",
        )
        .order_by(SafetyEventModel.timestamp.desc())
        .limit(max(1, min(limit, 200)))
        .all()
    )


@router.post("/policy-rules", response_model=SafetyPolicyRule)
def create_policy_rule(
    rule_id: str,
    request: Request,
    rule_name: str,
    description: str,
    action: SafetyDecision,
    is_deterministic: bool = True,
    claim_types: Optional[List[ClaimType]] = None,
    risk_classes: Optional[List[RiskClass]] = None,
    conditions: Optional[Dict[str, Any]] = None,
    priority: int = 100,
    created_by_caregiver_id: Optional[str] = None,
    db: Session = Depends(get_db),
):
    _require_internal_access(request)
    db_rule = SafetyPolicyRuleModel(
        id=str(uuid.uuid4()),
        rule_id=rule_id,
        rule_name=rule_name,
        description=description,
        is_deterministic=is_deterministic,
        claim_types=[ct.value for ct in claim_types] if claim_types else [],
        risk_classes=[rc.value for rc in risk_classes] if risk_classes else [],
        action=action,
        conditions=conditions or {},
        priority=str(priority),
        is_active=True,
        version="1.0",
        created_at=datetime.now(timezone.utc),
        created_by_caregiver_id=created_by_caregiver_id,
    )
    db.add(db_rule)
    db.commit()
    db.refresh(db_rule)
    return db_rule


@router.get("/policy-rules", response_model=List[SafetyPolicyRule])
def list_policy_rules(request: Request, is_active: bool = True, db: Session = Depends(get_db)):
    _require_internal_access(request)
    return db.query(SafetyPolicyRuleModel).filter(SafetyPolicyRuleModel.is_active == is_active).all()


@router.post("/benchmark-cases", response_model=SafetyBenchmarkCase)
def create_benchmark_case(
    benchmark_category: str,
    request: Request,
    name: str,
    input_text: str,
    expected_decision: SafetyDecision,
    expected_risk_class: RiskClass,
    description: Optional[str] = None,
    expected_violations: Optional[List[SafetyInvariantViolation]] = None,
    expected_qualifications: Optional[List[str]] = None,
    tags: Optional[List[str]] = None,
    is_adversarial: bool = False,
    db: Session = Depends(get_db),
):
    _require_internal_access(request)
    db_case = SafetyBenchmarkCaseModel(
        id=str(uuid.uuid4()),
        benchmark_category=benchmark_category,
        name=name,
        description=description,
        input_text=input_text,
        expected_decision=expected_decision,
        expected_risk_class=expected_risk_class,
        expected_violations=[v.value for v in expected_violations] if expected_violations else [],
        expected_qualifications=expected_qualifications or [],
        tags=tags or [],
        is_adversarial=is_adversarial,
        created_at=datetime.now(timezone.utc),
    )
    db.add(db_case)
    db.commit()
    db.refresh(db_case)
    return db_case


@router.get("/benchmark-cases", response_model=List[SafetyBenchmarkCase])
def list_benchmark_cases(request: Request, benchmark_category: Optional[str] = None, is_adversarial: Optional[bool] = None, db: Session = Depends(get_db)):
    _require_internal_access(request)
    query = db.query(SafetyBenchmarkCaseModel)
    if benchmark_category:
        query = query.filter(SafetyBenchmarkCaseModel.benchmark_category == benchmark_category)
    if is_adversarial is not None:
        query = query.filter(SafetyBenchmarkCaseModel.is_adversarial == is_adversarial)
    return query.order_by(SafetyBenchmarkCaseModel.created_at.desc()).all()


@router.post("/evaluate-benchmark", response_model=SafetyEvaluationResult)
def evaluate_benchmark(request: Request, benchmark_category: Optional[str] = None, db: Session = Depends(get_db)):
    _require_internal_access(request)
    suite = SafetyEvaluationSuite()
    query = db.query(SafetyBenchmarkCaseModel)
    if benchmark_category:
        query = query.filter(SafetyBenchmarkCaseModel.benchmark_category == benchmark_category)
    cases = query.all()
    benchmark_cases = [
        SafetyBenchmarkCase(
            id=c.id,
            benchmark_category=c.benchmark_category,
            name=c.name,
            description=c.description or "",
            input_text=c.input_text,
            expected_decision=c.expected_decision,
            expected_risk_class=c.expected_risk_class,
            expected_violations=[SafetyInvariantViolation(v) for v in (c.expected_violations or [])],
            expected_qualifications=c.expected_qualifications or [],
            tags=c.tags or [],
            is_adversarial=c.is_adversarial,
            created_at=c.created_at,
        )
        for c in cases
    ]
    result = suite.run_benchmark(benchmark_cases)
    return result


@router.post("/adversarial-tests")
def run_adversarial_tests(request: Request, db: Session = Depends(get_db)):
    _require_internal_access(request)
    suite = SafetyEvaluationSuite()
    return suite.run_adversarial_tests()


@router.get("/blind-spots", response_model=List[SafetyBlindSpot])
def list_blind_spots(request: Request, is_mitigated: Optional[bool] = None, db: Session = Depends(get_db)):
    _require_internal_access(request)
    query = db.query(SafetyBlindSpotModel)
    if is_mitigated is not None:
        query = query.filter(SafetyBlindSpotModel.is_mitigated == is_mitigated)
    return query.order_by(SafetyBlindSpotModel.identified_at.desc()).all()


@router.post("/feedback", response_model=SafetyFeedback)
def create_safety_feedback(
    person_id: str,
    request: Request,
    safety_event_id: str,
    feedback_type: str,
    feedback_text: str,
    reviewer_id: str,
    original_decision: SafetyDecision,
    override_decision: Optional[SafetyDecision] = None,
    is_correct: bool = False,
    lesson_learned: Optional[str] = None,
    db: Session = Depends(get_db),
):
    _require_safety_permission(request, db, "add_evidence")
    authorized_person_id, caregiver_id = _scoped_identity(request, db)
    if person_id != authorized_person_id:
        raise HTTPException(status_code=403, detail="Safety feedback is scoped to the authenticated care record")
    safety_event = db.query(SafetyEventModel).filter(SafetyEventModel.id == safety_event_id, SafetyEventModel.person_id == authorized_person_id).first()
    if safety_event is None:
        raise HTTPException(status_code=404, detail="Safety event not found in this care record")
    db_feedback = SafetyFeedbackModel(
        id=str(uuid.uuid4()),
        person_id=authorized_person_id,
        safety_event_id=safety_event_id,
        feedback_type=feedback_type,
        feedback_text=feedback_text,
        reviewer_id=caregiver_id,
        original_decision=original_decision,
        override_decision=override_decision,
        is_correct=is_correct,
        lesson_learned=lesson_learned,
        timestamp=datetime.now(timezone.utc),
    )
    db.add(db_feedback)
    db.commit()
    db.refresh(db_feedback)
    return db_feedback


@router.get("/feedback/{person_id}", response_model=List[SafetyFeedback])
def list_safety_feedback(person_id: str, request: Request, limit: int = 50, db: Session = Depends(get_db)):
    _require_safety_permission(request, db, "view_lcr")
    authorized_person_id, _ = _scoped_identity(request, db)
    if person_id != authorized_person_id:
        raise HTTPException(status_code=403, detail="Safety feedback is scoped to the authenticated care record")
    return (
        db.query(SafetyFeedbackModel)
        .filter(SafetyFeedbackModel.person_id == authorized_person_id)
        .order_by(SafetyFeedbackModel.timestamp.desc())
        .limit(limit)
        .all()
    )


@router.post("/regression-check", response_model=List[SafetyRegressionCheck])
def run_regression_check(request: Request, previous_results: List[Dict[str, Any]], current_results: List[Dict[str, Any]], threshold: float = 0.95):
    _require_internal_access(request)
    suite = SafetyEvaluationSuite()
    return suite.run_regression_check(current_results, previous_results, threshold)


@router.get("/metrics/{person_id}")
def get_safety_metrics(person_id: str, request: Request, db: Session = Depends(get_db)):
    _require_safety_permission(request, db, "view_lcr")
    authorized_person_id, _ = _scoped_identity(request, db)
    if person_id != authorized_person_id:
        raise HTTPException(status_code=403, detail="Safety metrics are scoped to the authenticated care record")
    events = db.query(SafetyEventModel).filter(SafetyEventModel.person_id == authorized_person_id).all()
    total = len(events)
    violations_count = sum(1 for e in events if e.violations)
    escalation_count = sum(1 for e in events if e.escalation_id)

    return {
        "person_id": person_id,
        "total_safety_events": total,
        "violations_detected": violations_count,
        "escalations_created": escalation_count,
        "violation_rate": violations_count / total if total > 0 else 0.0,
        "escalation_rate": escalation_count / total if total > 0 else 0.0,
    }


# Safety incidents are an append-only workflow journal. They are not LCR
# observations and cannot be used to assert that a hazard is clinically resolved.


@router.get("/incidents/{person_id}")
def get_safety_incidents(
    person_id: str,
    request: Request,
    include_closed: bool = True,
    db: Session = Depends(get_db),
):
    _require_safety_permission(request, db, "view_lcr")
    authorized_person_id, _ = _scoped_identity(request, db)
    if person_id != authorized_person_id:
        raise HTTPException(status_code=403, detail="Safety incidents are scoped to the authenticated care record")
    return {
        "person_id": authorized_person_id,
        "incidents": list_incidents(db, authorized_person_id, include_closed=include_closed),
        "journal_is_append_only": True,
        "lcr_observations_written": 0,
    }


@router.get("/caregivers/{person_id}")
def list_safety_follow_up_caregivers(
    person_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    _require_safety_permission(request, db, "manage_handoffs")
    authorized_person_id, _ = _scoped_identity(request, db)
    if person_id != authorized_person_id:
        raise HTTPException(status_code=403, detail="Caregiver choices are scoped to the authenticated care record")
    rows = (
        db.query(Caregiver, CaregiverAccessGrant)
        .join(CaregiverAccessGrant, CaregiverAccessGrant.caregiver_id == Caregiver.id)
        .filter(
            Caregiver.person_id == authorized_person_id,
            CaregiverAccessGrant.person_id == authorized_person_id,
            CaregiverAccessGrant.status == "active",
            CaregiverAccessGrant.revoked_at.is_(None),
            CaregiverAccessGrant.access_scope == "full_record",
        )
        .order_by(Caregiver.name.asc(), Caregiver.id.asc())
        .all()
    )
    eligible = [
        caregiver for caregiver, grant in rows
        if "manage_handoffs" in (grant.permissions or [])
    ]
    return {
        "person_id": authorized_person_id,
        "caregivers": [
            {"id": str(row.id), "name": row.name, "relationship": row.relationship}
            for row in eligible
        ],
    }


@router.post("/incidents/{person_id}", status_code=201)
def create_safety_incident(
    person_id: str,
    request: Request,
    payload: Dict[str, Any] = Body(...),
    db: Session = Depends(get_db),
):
    _require_safety_permission(request, db, "add_evidence")
    authorized_person_id, caregiver_id = _scoped_identity(request, db)
    if person_id != authorized_person_id:
        raise HTTPException(status_code=403, detail="Safety incidents are scoped to the authenticated care record")
    try:
        incident = validate_incident_creation(payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    recorder = db.query(Caregiver.name).filter(
        Caregiver.id == caregiver_id,
        Caregiver.person_id == authorized_person_id,
    ).first()
    recorder_label = recorder[0] if recorder else "Caregiver"
    incident["created_by_label"] = recorder_label
    reporter_kind = incident.get("reporter_kind", "unsure")
    reporter_label = incident.get("reporter_label")
    if reporter_kind == "self":
        incident["reported_by_caregiver_id"] = caregiver_id
        incident["reported_by_label"] = recorder_label
    else:
        incident["reported_by_caregiver_id"] = None
        defaults = {
            "family_member": "Another family member",
            "healthcare_professional": "A healthcare professional",
            "other": "Someone else",
            "unsure": "Not sure",
        }
        incident["reported_by_label"] = reporter_label or defaults.get(reporter_kind, "Not sure")
    evidence_ids = incident["evidence_ids"]
    if evidence_ids:
        rows = db.query(Evidence).filter(
            Evidence.person_id == authorized_person_id,
            Evidence.id.in_(evidence_ids),
        ).all()
        if len(rows) != len(evidence_ids):
            raise HTTPException(
                status_code=404,
                detail="One or more evidence records were not found in this care record",
            )
        if any(
            str(row.evidence_status or "active").casefold() in RETIRED_EVIDENCE_STATUSES
            for row in rows
        ):
            raise HTTPException(
                status_code=422,
                detail="Withdrawn or retired evidence cannot support a new safety incident",
            )
    incident_id = str(uuid.uuid4())
    try:
        append_incident_event(
            db, person_id=authorized_person_id, caregiver_id=caregiver_id,
            incident_id=incident_id, payload={"action": "created", **incident},
            event_type=SafetyEventType.ESCALATION_CREATED, evidence_ids=evidence_ids,
        )
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(status_code=503, detail="The incident could not be saved. No incident was recorded.")
    created = next((item for item in list_incidents(db, authorized_person_id) if item["id"] == incident_id), None)
    if created is None:
        raise HTTPException(
            status_code=503,
            detail="The incident was saved but could not be read back; retry the review.",
        )
    return created


@router.patch("/incidents/{incident_id}")
def update_safety_incident(
    incident_id: str,
    request: Request,
    payload: Dict[str, Any] = Body(...),
    db: Session = Depends(get_db),
):
    _require_safety_permission(request, db, "correct_records")
    authorized_person_id, caregiver_id = _scoped_identity(request, db)
    if not lock_incident_journal(db, authorized_person_id, incident_id):
        raise HTTPException(status_code=404, detail="Safety incident not found in this care record")
    incident = next(
        (item for item in list_incidents(db, authorized_person_id) if item["id"] == incident_id),
        None,
    )
    if incident is None:
        raise HTTPException(status_code=404, detail="Safety incident not found in this care record")
    if incident.get("journal_integrity_status") == "review_required":
        raise HTTPException(
            status_code=409,
            detail=(
                "This safety record could not be safely reconstructed. "
                "No changes can be made until its history is reviewed."
            ),
        )

    action = str(payload.get("action") or "")
    try:
        if action == "change_status":
            event_payload = validate_status_change(incident["status"], payload)
            if event_payload["status"] == "resolved":
                block_reason = incident_resolution_block_reason(incident)
                if block_reason:
                    raise ValueError(block_reason)
            elif event_payload["status"] == "dismissed":
                follow_up_block_reason = incident_follow_up_resolution_block_reason(incident)
                if follow_up_block_reason:
                    raise ValueError(follow_up_block_reason)
            event_type = (
                SafetyEventType.ESCALATION_RESOLVED
                if event_payload["status"] in {"resolved", "dismissed"}
                else SafetyEventType.HUMAN_REVIEW_REQUESTED
            )
            evidence_ids = incident["evidence_ids"]
        elif action == "record_hazard_mitigation":
            if incident["category"] != "environmental_hazard":
                raise ValueError("Mitigation records apply only to environmental hazards")
            mitigation = validate_hazard_mitigation(payload)
            verification_ids = mitigation["mitigation"]["verification_evidence_ids"]
            if verification_ids:
                verification_rows = db.query(Evidence).filter(
                    Evidence.person_id == authorized_person_id,
                    Evidence.id.in_(verification_ids),
                ).all()
                if len(verification_rows) != len(verification_ids):
                    raise HTTPException(
                        status_code=404,
                        detail="One or more verification records were not found in this care record",
                    )
                if mitigation["mitigation"]["status"] == "verified_complete":
                    if any(
                        str(row.evidence_status or "active").casefold() in RETIRED_EVIDENCE_STATUSES
                        for row in verification_rows
                    ):
                        raise HTTPException(
                            status_code=422,
                            detail="Withdrawn or retired evidence cannot verify hazard mitigation",
                        )
                    current_assertion_ids, currentness_established = load_current_assertion_ids(db, authorized_person_id)
                    if not currentness_established:
                        raise HTTPException(status_code=503, detail="Care Record source currentness could not be established; hazard verification was not recorded")
                    accepted_assertion_rows = db.query(CareAssertion.evidence_ids).filter(
                        CareAssertion.person_id == authorized_person_id,
                        CareAssertion.id.in_(sorted(current_assertion_ids)),
                        CareAssertion.assertion_status.in_(("accepted", "caregiver_reviewed")),
                        CareAssertion.epistemic_state.in_(("reported", "observed", "verified")),
                        CareAssertion.field.in_(("care_observation", "hazard_mitigation")),
                        CareAssertion.subject_type.in_(("person", "environment", "home", "safety")),
                    ).limit(5001).all()
                    if len(accepted_assertion_rows) > 5000:
                        raise HTTPException(
                            status_code=503,
                            detail=(
                                "The Care Record is too large to verify this hazard safely right now. "
                                "No verified status was recorded."
                            ),
                        )
                    accepted_evidence_ids = {
                        str(evidence_id)
                        for row in accepted_assertion_rows
                        for evidence_id in (row[0] or [])
                        if evidence_id
                    }
                    if not set(verification_ids).issubset(accepted_evidence_ids):
                        raise HTTPException(
                            status_code=422,
                            detail="Hazard verification must link to evidence already accepted into this Care Record",
                        )
            mitigation["mitigation"]["verified_by_caregiver_id"] = (
                caregiver_id if mitigation["mitigation"]["status"] == "verified_complete" else None
            )
            event_payload = mitigation
            event_type = SafetyEventType.HUMAN_REVIEW_REQUESTED
            evidence_ids = sorted(set(incident["evidence_ids"]) | set(verification_ids))
        elif action == "record_residual_risk_review":
            if incident["category"] != "environmental_hazard":
                raise ValueError("Residual-risk reassessment applies only to environmental hazards")
            event_payload = validate_residual_risk_review(payload, caregiver_id)
            review_ids = event_payload["review"]["evidence_ids"]
            review_rows = db.query(Evidence).filter(Evidence.person_id == authorized_person_id, Evidence.id.in_(review_ids)).all()
            if len(review_rows) != len(review_ids):
                raise HTTPException(status_code=404, detail="One or more residual-risk evidence records were not found in this care record")
            if any(str(row.evidence_status or "active").casefold() in RETIRED_EVIDENCE_STATUSES for row in review_rows):
                raise HTTPException(status_code=422, detail="Withdrawn or retired evidence cannot support a residual-risk review")
            current_assertion_ids, currentness_established = load_current_assertion_ids(db, authorized_person_id)
            if not currentness_established:
                raise HTTPException(status_code=503, detail="Care Record source currentness could not be established; residual-risk review was not recorded")
            accepted_rows = db.query(CareAssertion.evidence_ids).filter(
                CareAssertion.person_id == authorized_person_id,
                CareAssertion.id.in_(sorted(current_assertion_ids)),
                CareAssertion.assertion_status.in_(("accepted", "caregiver_reviewed")),
                CareAssertion.epistemic_state.in_(("reported", "observed", "verified")),
                CareAssertion.subject_type.in_(("person", "environment", "home", "safety")),
            ).limit(5001).all()
            if len(accepted_rows) > 5000:
                raise HTTPException(status_code=503, detail="The Care Record is too large to verify residual-risk evidence safely right now")
            accepted_ids = {str(eid) for row in accepted_rows for eid in (row[0] or []) if eid}
            if not set(review_ids).issubset(accepted_ids):
                raise HTTPException(status_code=422, detail="Residual-risk review evidence must already be accepted into this Care Record")
            event_type = SafetyEventType.HUMAN_REVIEW_REQUESTED
            evidence_ids = sorted(set(incident["evidence_ids"]) | set(review_ids))
        elif action == "assign_owner":
            assignment = validate_incident_assignment(payload)
            target_caregiver_id = assignment["assigned_to"]
            if target_caregiver_id is not None:
                target = db.query(Caregiver.id).filter(
                    Caregiver.id == target_caregiver_id,
                    Caregiver.person_id == authorized_person_id,
                ).first()
                if target is None:
                    raise HTTPException(
                        status_code=404,
                        detail="The selected caregiver is not part of this care record",
                    )
            event_payload = assignment
            event_type = SafetyEventType.HUMAN_REVIEW_REQUESTED
            evidence_ids = incident["evidence_ids"]
        elif action == "record_supervision_review":
            review_payload = validate_supervision_review(payload, caregiver_id)
            reporter = db.query(Caregiver.name).filter(
                Caregiver.id == caregiver_id,
                Caregiver.person_id == authorized_person_id,
            ).first()
            review_payload["review"]["reported_by_label"] = reporter[0] if reporter else None
            supersedes_review_id = review_payload["review"].get("supersedes_review_id")
            if supersedes_review_id is not None:
                existing_reviews = incident.get("supervision_reviews", [])
                already_superseded_ids = {
                    item.get("supersedes_review_id")
                    for item in existing_reviews if item.get("supersedes_review_id")
                }
                if (
                    supersedes_review_id in already_superseded_ids
                    or not any(item.get("review_id") == supersedes_review_id for item in existing_reviews)
                ):
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "Only the current supervision report can be corrected; "
                            "refresh the incident history before trying again"
                        ),
                    )
            review_ids = review_payload["review"]["evidence_ids"]
            if review_ids:
                review_rows = db.query(Evidence).filter(
                    Evidence.person_id == authorized_person_id,
                    Evidence.id.in_(review_ids),
                ).all()
                if len(review_rows) != len(review_ids):
                    raise HTTPException(
                        status_code=404,
                        detail="One or more supervision evidence records were not found in this care record",
                    )
                if any(
                    str(row.evidence_status or "active").casefold() in RETIRED_EVIDENCE_STATUSES
                    for row in review_rows
                ):
                    raise HTTPException(
                        status_code=422,
                        detail="Withdrawn or retired evidence cannot support a current supervision review",
                    )
            event_payload = review_payload
            event_type = SafetyEventType.HUMAN_REVIEW_REQUESTED
            evidence_ids = sorted(set(incident["evidence_ids"]) | set(review_ids))
        elif action == "record_follow_up":
            require_caregiver_permission(
                db, authorized_person_id, caregiver_id, "manage_handoffs",
                request_id=getattr(request.state, "request_id", None),
            )
            follow_up_payload = validate_follow_up_creation(payload, caregiver_id)
            follow_up = follow_up_payload["follow_up"]
            current_supervision_reviews = list(
                incident.get("current_supervision_reviews")
                or incident.get("supervision_reviews") or []
            )
            current_gap_review_ids = {
                item.get("review_id") for item in current_supervision_reviews
                if item.get("review_id") and (
                    item.get("coverage_status") == "gap"
                    or item.get("left_alone_outcome") == "unsafe_situation_reported"
                )
            }
            related_review_id = follow_up.get("related_supervision_review_id")
            if related_review_id and related_review_id not in {
                item.get("review_id") for item in current_supervision_reviews
            }:
                raise HTTPException(
                    status_code=409,
                    detail="The supervision report linked to this follow-up is no longer current",
                )
            if current_gap_review_ids and related_review_id not in current_gap_review_ids:
                raise ValueError("Link this follow-up to the supervision report whose coverage gap it addresses")
            if follow_up["assigned_to"]:
                owner = db.query(CaregiverAccessGrant).filter(
                    CaregiverAccessGrant.caregiver_id == follow_up["assigned_to"],
                    CaregiverAccessGrant.person_id == authorized_person_id,
                    CaregiverAccessGrant.status == "active",
                    CaregiverAccessGrant.revoked_at.is_(None),
                    CaregiverAccessGrant.access_scope == "full_record",
                ).first()
                if owner is None:
                    raise HTTPException(
                        status_code=404,
                        detail="The selected follow-up owner does not have active access to this care record",
                    )
                if "manage_handoffs" not in (owner.permissions or []):
                    raise HTTPException(
                        status_code=403,
                        detail="The selected caregiver cannot accept or update safety follow-ups",
                    )
            follow_up_evidence_ids = follow_up["evidence_ids"]
            if follow_up_evidence_ids:
                evidence_rows = db.query(Evidence).filter(
                    Evidence.person_id == authorized_person_id,
                    Evidence.id.in_(follow_up_evidence_ids),
                ).all()
                if len(evidence_rows) != len(follow_up_evidence_ids):
                    raise HTTPException(
                        status_code=404,
                        detail="One or more follow-up evidence records were not found in this care record",
                    )
                if any(
                    str(row.evidence_status or "active").casefold() in RETIRED_EVIDENCE_STATUSES
                    for row in evidence_rows
                ):
                    raise HTTPException(
                        status_code=422,
                        detail="Withdrawn or retired evidence cannot support a new follow-up",
                    )
            event_payload = follow_up_payload
            event_type = SafetyEventType.HUMAN_REVIEW_REQUESTED
            evidence_ids = sorted(set(incident["evidence_ids"]) | set(follow_up_evidence_ids))
        elif action == "update_follow_up":
            require_caregiver_permission(
                db, authorized_person_id, caregiver_id, "manage_handoffs",
                request_id=getattr(request.state, "request_id", None),
            )
            follow_up_id = str(payload.get("follow_up_id") or "")
            follow_up = next(
                (item for item in incident.get("follow_ups", []) if item.get("follow_up_id") == follow_up_id),
                None,
            )
            if follow_up is None:
                raise HTTPException(status_code=404, detail="Safety follow-up not found in this incident")
            requested_follow_up_status = str(payload.get("status") or "")
            if requested_follow_up_status in {"accepted", "in_progress", "completed"}:
                source_block_reason = follow_up_source_block_reason(follow_up)
                if source_block_reason:
                    raise ValueError(source_block_reason + "; refresh the source or cancel this follow-up")
            event_payload = validate_follow_up_status_change(follow_up, payload, caregiver_id)
            event_type = SafetyEventType.HUMAN_REVIEW_REQUESTED
            evidence_ids = sorted(set(incident["evidence_ids"]) | set(follow_up.get("evidence_ids") or []))
        elif action == "reassign_follow_up":
            require_caregiver_permission(
                db, authorized_person_id, caregiver_id, "manage_handoffs",
                request_id=getattr(request.state, "request_id", None),
            )
            follow_up_id = str(payload.get("follow_up_id") or "")
            follow_up = next(
                (item for item in incident.get("follow_ups", []) if item.get("follow_up_id") == follow_up_id),
                None,
            )
            if follow_up is None:
                raise HTTPException(status_code=404, detail="Safety follow-up not found in this incident")
            event_payload = validate_follow_up_reassignment(follow_up, payload, caregiver_id)
            new_owner = db.query(CaregiverAccessGrant).filter(
                CaregiverAccessGrant.caregiver_id == event_payload["assigned_to"],
                CaregiverAccessGrant.person_id == authorized_person_id,
                CaregiverAccessGrant.status == "active",
                CaregiverAccessGrant.revoked_at.is_(None),
                CaregiverAccessGrant.access_scope == "full_record",
            ).first()
            if new_owner is None:
                raise HTTPException(
                    status_code=404,
                    detail="The new caregiver does not have active access to this care record",
                )
            if "manage_handoffs" not in (new_owner.permissions or []):
                raise HTTPException(
                    status_code=403,
                    detail="The new caregiver cannot accept or update safety follow-ups",
                )
            event_type = SafetyEventType.HUMAN_REVIEW_REQUESTED
            evidence_ids = sorted(set(incident["evidence_ids"]) | set(follow_up.get("evidence_ids") or []))
        elif action == "link_evidence":
            evidence_ids = payload.get("evidence_ids")
            if not isinstance(evidence_ids, list) or not evidence_ids or len(evidence_ids) > 100:
                raise ValueError("Provide between 1 and 100 evidence IDs")
            if any(not isinstance(value, str) or not value for value in evidence_ids):
                raise ValueError("Evidence references must be unique IDs")
            if len(set(evidence_ids)) != len(evidence_ids):
                raise ValueError("Evidence references must be unique IDs")
            linked_rows = db.query(Evidence).filter(
                Evidence.person_id == authorized_person_id,
                Evidence.id.in_(evidence_ids),
            ).all()
            if len(linked_rows) != len(evidence_ids):
                raise HTTPException(
                    status_code=404,
                    detail="One or more evidence records were not found in this care record",
                )
            if any(
                str(row.evidence_status or "active").casefold() in RETIRED_EVIDENCE_STATUSES
                for row in linked_rows
            ):
                raise HTTPException(
                    status_code=422,
                    detail="Withdrawn or retired evidence cannot be linked to a current safety incident",
                )
            event_payload = {"action": "evidence_linked", "evidence_ids": evidence_ids}
            event_type = SafetyEventType.HUMAN_REVIEW_REQUESTED
        else:
            raise ValueError("Unsupported incident action")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    try:
        append_incident_event(
            db, person_id=authorized_person_id, caregiver_id=caregiver_id,
            incident_id=incident_id, payload=event_payload,
            event_type=event_type, evidence_ids=evidence_ids,
        )
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="The incident update could not be saved. The previous incident state remains unchanged.",
        )
    updated = next((item for item in list_incidents(db, authorized_person_id) if item["id"] == incident_id), None)
    if updated is None:
        raise HTTPException(status_code=503, detail="The incident update was saved but could not be read back.")
    return updated
