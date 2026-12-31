"""Authenticated, person-scoped API for deep care-continuity records.

The API deliberately reuses existing evidence, events, changes, situations,
temporal and uncertainty tables. It does not create duplicate open-loop or
evidence stores. New records are always scoped from the bearer session, never
from a caller-supplied person_id.
"""
from datetime import datetime, date, timezone
from typing import Any
import json
import logging
import uuid
import hashlib
import hmac
import re
from difflib import SequenceMatcher

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import MetaData, Table, select, insert, update, desc, inspect, func, and_, or_, false, text, cast, DateTime as SQLDateTime, JSON as SQLJSON, Text as SQLText
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.core.database import get_db
from app.services.document_binary_storage import read_document_binary
from app.api.care_delta import _scoped_identity
from app.services.caregiver_permissions import require_caregiver_permission
from app.core.caregiver_enums import ClaimType, ObservationType, InformationVisibility
from app.services.document_access import document_evidence_predicate
from app.services.lcr_context import SOURCE_SPECS, build_lcr_context
from app.services.lcr_five_views import build_lcr_five_views
from app.services.claim_provenance import structured_observation_qualifiers_preserved
from app.services.temporal import parse_occurred_at, OCCURRED_AT_PRECISIONS
from app.services.unified_lcr_retrieval import build_unified_lcr_context
from app.services.care_attention_intelligence import build_care_attention_assessment, CARE_ATTENTION_POLICY_VERSION
from app.services.care_continuity import create_assertion, get_freshness, _open_question_state, _record_open_question_revision
from app.services.medication_continuity_intelligence import assess_medication_continuity, normalize_medication_assertion_value
from app.services.medication_appointment_context import project_appointment_medication_context
from app.models.care import Evidence, Caregiver, CareEvent, Correction
from app.models.appointment_workspace import AppointmentWorkspaceRecord, AppointmentWorkspaceRevision
from app.models.time_location import Appointment
from app.models.collaboration import EvidenceUpload
from app.models.privacy_delivery import AuditLogEvent
from app.models.change import Situation as SituationModel, Change, Baseline
from app.models.significance import SignificanceAssessment
from app.models.uncertainty import OpenQuestion, OpenQuestionAnswerEvent, OpenQuestionReviewEvent
from app.models.open_loop import OpenLoopRecord
from app.models.observation_coverage import ObservationCoverage
from app.schemas.observation_coverage import ObservationCoverageCreate
from app.schemas.care_continuity import CareAssertionCreate
from app.services.observation_coverage import assess_observation_coverage
from app.services.change_intelligence_reconciliation import reconcile_person_change_intelligence
from app.services.care_continuity_execution import execute_care_continuity_reconciliation
from app.services.claim_dependency_impact import build_claim_dependency_impact
from app.services.claim_dependency_snapshot import build_claim_dependency_snapshot, dependency_snapshot_covers_source
from app.services.care_record_dependency_impact import build_typed_record_dependency_impact, DEPENDENCY_RELATIONSHIP_TYPES
from app.services.care_dependency_reassessment_lifecycle import transition_reassessment, ReassessmentTransitionError
from app.services.individual_care_understanding import reviewed_baseline_observation_ids, classify_baseline_candidate
from pydantic import ValidationError
from app.models.care_continuity import CareRecordRelationship, EvidenceReviewRecord, EvidenceClaimAssessment, EvidenceClaimDependency, CareAssertion, CareStateRevision, CareDependencyReassessment, TRACKED_TABLES, EvidenceFreshnessPolicy, EvidenceFreshnessAssessment, EvidenceCompletenessPolicy, EvidenceCompletenessAssessment, EvidenceObservation
from app.schemas.care_continuity import EvidenceClaimAssessmentCreate, EvidenceClaimAssessmentResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/care-continuity", tags=["care-continuity"])


REVIEW_TYPES = {
    "quality": {"adequate", "limited", "insufficient", "undetermined"},
    "reliability": {"supported", "contested", "unverified", "undetermined"},
    "source_confidence": {"verified", "partially_verified", "unverified", "unknown"},
    "freshness": {"current", "stale", "historical", "undetermined"},
    "completeness": {"complete", "partial", "missing", "undetermined"},
}

NEAR_DUPLICATE_ALGORITHM_VERSION = "normalized-text-sequencematcher-v1"
NEAR_DUPLICATE_MIN_CHARS = 80
NEAR_DUPLICATE_RATIO = 0.92
NEAR_DUPLICATE_MAX_RECORDS = 200


def _caregiver_person_understanding_projection(value: Any) -> dict[str, Any]:
    """Return a bounded caregiver-scoped view of the read-only PUE projection."""
    if not isinstance(value, dict):
        return {"engine_version": None, "status": "unavailable", "dimensions": {}}
    def compact(rows: Any, limit: int = 4) -> list[dict[str, Any]]:
        if not isinstance(rows, list):
            return []
        allowed = {
            "record_id", "decision_id", "outcome_id",
            "source_type", "subject_type", "subject_id", "field",
            "claim_type", "title", "content", "caregiver_action",
            "person_voice_category", "person_voice_attribution",
            "lifecycle_status", "outcome_status",
            "decision_link_status", "is_intended_outcome", "epistemic_status", "information_status",
            "information_visibility", "is_promoted_to_shared",
            "promotion_attributed", "reporter_attributed",
            "event_time", "recorded_at", "baseline_state",
            "state_value", "coverage_status", "history_completeness",
            "confidence", "observation_density", "analysis_version", "is_active",
            "window_start", "window_end", "event_count", "frequency_per_period",
            "source_record_ids", "superseded_by_baseline_id",
            "interpretation_limit",
        }
        output = []
        for row in rows[:limit]:
            if not isinstance(row, dict):
                continue
            item = {key: row[key] for key in allowed if key in row}
            for key in ("content", "state_value", "interpretation_limit"):
                if isinstance(item.get(key), str):
                    item[key] = item[key][:240]
            attribution = item.get("person_voice_attribution")
            if isinstance(attribution, dict):
                item["person_voice_attribution"] = {
                    nested_key: (
                        str(nested_value)[:200] if isinstance(nested_value, str)
                        else nested_value[:3] if isinstance(nested_value, list)
                        else nested_value
                    )
                    for nested_key, nested_value in attribution.items()
                    if nested_key in {
                        "category", "source_kind", "contributor_label",
                        "communication_method", "communication_certainty",
                        "support_used", "record_kind", "currentness", "wording_status",
                        "decision_under_consideration", "decision_context",
                        "participation", "person_expression", "outcome",
                        "relationship_to_wishes", "rationale",
                        "unresolved_questions", "assent_inferred",
                        "interpretation_limit",
                    }
                }
            output.append(item)
        return output
    raw_dimensions = value.get("dimensions")
    raw_dimensions = raw_dimensions if isinstance(raw_dimensions, dict) else {}
    dimensions = {}
    for name, row in raw_dimensions.items():
        if name not in {
            "physical_condition", "cognitive_memory", "mood_behaviour", "mobility",
            "daily_function_independence", "treatment_health", "lived_experience",
        } or not isinstance(row, dict):
            continue
        activity = row.get("reporting_activity")
        activity = activity if isinstance(activity, dict) else {}
        dimensions[name] = {
            "status": row.get("status", "unknown"),
            "baseline_status": row.get("baseline_status", "unknown"),
            "evidence_record_count": row.get("evidence_record_count", 0),
            "reporting_activity": {
                "record_count": activity.get("record_count", 0),
                "distinct_event_days": activity.get("distinct_event_days", 0),
                "distinct_reporters": activity.get("distinct_reporters", 0),
                "is_observation_coverage": False,
            },
            "evidence": compact(row.get("evidence"), 1),
            "personal_baselines": compact(row.get("personal_baselines"), 1),
            "caregiver_designated_baselines": compact(row.get("caregiver_designated_baselines"), 1),
            "baseline_candidates_pending_review": compact(row.get("baseline_candidates_pending_review"), 1),
            # Changes and patterns already have dedicated timeline projections.
            # Do not duplicate their full payload in the first-screen summary.
            "changes": [],
            "patterns": [],
            "behavioural_findings": [],
            "preferences": [],
            "conflicts": compact(row.get("conflicts"), 2),
            "missing_information": compact(row.get("missing_information"), 2),
            "interpretation_limit": str(row.get("interpretation_limit") or "")[:320],
        }
    personhood = value.get("personhood") if isinstance(value.get("personhood"), dict) else {}
    quality = value.get("quality") if isinstance(value.get("quality"), dict) else {}
    relationships = value.get("relationships") if isinstance(value.get("relationships"), dict) else {}
    support = value.get("care_support_considerations") if isinstance(value.get("care_support_considerations"), dict) else {}
    functional = value.get("functional_ability_intelligence")
    functional = functional if isinstance(functional, dict) else {}
    functional_profiles = []
    for profile in functional.get("profiles", [])[:10] if isinstance(functional.get("profiles"), list) else []:
        if not isinstance(profile, dict):
            continue
        baseline = profile.get("baseline") if isinstance(profile.get("baseline"), dict) else {}
        current = profile.get("current") if isinstance(profile.get("current"), dict) else {}
        functional_profiles.append({
            "activity": str(profile.get("activity") or "")[:80],
            "activity_label": str(profile.get("activity_label") or "")[:100],
            "baseline": {
                "label": baseline.get("label"),
                "provisional": baseline.get("provisional", True),
                "basis": baseline.get("basis"),
            } if baseline else None,
            "current": {
                "assistance_required_label": current.get("assistance_required_label"),
                "demonstrated_ability_label": current.get("demonstrated_ability_label"),
                "assistance_received_label": current.get("assistance_received_label"),
                "observed_at": current.get("observed_at"),
                "recorded_at": current.get("recorded_at"),
                "observer_label": current.get("observer_label"),
            } if current else None,
            "change": profile.get("change", "unknown"),
            "change_basis": profile.get("change_basis"),
            "observations_compared": profile.get("observations_compared", 0),
            "preserved_ability_observed": profile.get("preserved_ability_observed", False),
            "potential_support_gap": profile.get("potential_support_gap"),
            "review_flags": [
                {
                    "type": str(flag.get("type") or "")[:80],
                    "clinical_urgency": str(flag.get("clinical_urgency") or "not_assessed")[:40],
                    "message": str(flag.get("message") or "")[:240],
                }
                for flag in profile.get("review_flags", [])[:2]
                if isinstance(flag, dict)
            ] if isinstance(profile.get("review_flags"), list) else [],
            "evidence_ids": [
                str(item) for item in profile.get("evidence_ids", [])[:4]
            ] if isinstance(profile.get("evidence_ids"), list) else [],
            "limitations": [str(item)[:240] for item in (profile.get("limitations") or [])[:3]],
        })
    functional_interpretation = functional.get("overall_interpretation")
    functional_interpretation = functional_interpretation if isinstance(functional_interpretation, dict) else {}
    return {
        "engine_version": value.get("engine_version"),
        "policy_version": value.get("policy_version"),
        "person_id": str(value.get("person_id") or ""),
        "status": value.get("status", "unknown"),
        "dimensions": dimensions,
        "personhood": {
            key: compact(personhood.get(key), 3)
            for key in ("identity_and_individuality", "daily_routines", "personal_priorities",
                        "decision_participation", "voice_and_choice", "preferences", "reported_context")
        },
        "functional_ability_intelligence": {
            "status": functional.get("status", "unavailable"),
            "history_complete": functional.get("history_complete", False),
            "truncated": functional.get("truncated", True),
            "profiles": functional_profiles,
            "overall_interpretation": str(functional_interpretation.get("statement") or "")[:400],
            "unobserved_activities_are_unknown": functional_interpretation.get("unobserved_activities_are_unknown", True),
            "causation_assessed": False,
            "limitations": [str(item)[:320] for item in (functional.get("limitations") or [])[:5]],
        },
        "relationships": {
            "source_relationship_count": len(relationships.get("source_relationships", []))
                if isinstance(relationships.get("source_relationships"), list) else 0,
            "suspected_context_association_count": len(relationships.get("suspected_context_associations", []))
                if isinstance(relationships.get("suspected_context_associations"), list) else 0,
            "causation_established": False,
        },
        "care_support_considerations": {
            "decision_support_status": support.get("decision_support_status", "unknown"),
            "recorded_decisions": compact(support.get("recorded_decisions"), 3),
            "reported_outcomes": compact(support.get("reported_outcomes"), 3),
            "follow_up_candidates": compact(support.get("follow_up_candidates"), 3),
            "interpretation_limit": str(support.get("decision_outcome_interpretation_limit") or "")[:400],
        },
        "quality": {
            "retrieval_complete": quality.get("retrieval_complete", False),
            "baseline_retrieval_complete": quality.get("baseline_retrieval_complete", False),
            "baseline_source_status": quality.get("baseline_source_status"),
            "behavioural_retrieval_complete": quality.get("behavioural_retrieval_complete", False),
            "personhood_record_count": quality.get("personhood_record_count", 0),
            "history_coverage": quality.get("history_coverage"),
            "missing_information_count": quality.get("missing_information_count", 0),
            "conflict_count": quality.get("conflict_count", 0),
            "unclassified_record_count": quality.get("unclassified_record_count", 0),
            "dimensions_with_supported_records": quality.get("dimensions_with_supported_records", 0),
            "dimensions_with_unknown_state": quality.get("dimensions_with_unknown_state", 0),
            "limitations": [str(item)[:320] for item in (quality.get("limitations") or [])[:5]],
        },
        "interpretation_boundary": str(value.get("interpretation_boundary") or "")[:500],
    }


def _caregiver_decision_support_projection(value: Any) -> dict[str, Any]:
    """Serialize complete-or-explicitly-partial decision/outcome history."""
    if not isinstance(value, dict):
        value = {}
    def compact(rows: Any, limit: int = 5) -> list[dict[str, Any]]:
        if not isinstance(rows, list):
            return []
        output = []
        for row in rows[:limit]:
            if not isinstance(row, dict):
                continue
            content = (
                row.get("content") or row.get("decision_text")
                or row.get("description") or row.get("reason") or ""
            )
            output.append({
                "record_id": str(row.get("decision_id") or row.get("outcome_id") or row.get("id") or ""),
                "decision_id": row.get("decision_id"),
                "outcome_id": row.get("outcome_id"),
                "title": row.get("title"),
                "content": str(content)[:320],
                "caregiver_action": str(row.get("caregiver_action") or "")[:240],
                "lifecycle_status": row.get("lifecycle_status"),
                "outcome_status": row.get("outcome_status"),
                "decision_link_status": row.get("decision_link_status"),
                "is_intended_outcome": row.get("is_intended_outcome"),
                "reported_by": row.get("recorded_by") or row.get("reported_by"),
                "event_time": row.get("decided_at") or row.get("observed_at"),
                "recorded_at": row.get("recorded_at"),
                "evidence_ids": [
                    str(item) for item in row.get("evidence_ids", [])[:4]
                ] if isinstance(row.get("evidence_ids"), list) else [],
                "interpretation_limit": str(row.get("interpretation_limit") or "")[:320],
            })
        return output
    source_coverage = value.get("source_coverage")
    source_coverage = source_coverage if isinstance(source_coverage, dict) else {}
    return {
        "status": value.get("status", "unknown"),
        "history_complete": value.get("history_complete", False),
        "decision_count": value.get("decision_count", 0),
        "outcome_count": value.get("outcome_count", 0),
        "unlinked_outcome_count": value.get("unlinked_outcome_count", 0),
        "follow_up_candidate_count": value.get("follow_up_candidate_count", 0),
        "decisions": compact(value.get("decisions"), 5),
        "outcomes": compact(value.get("outcomes"), 5),
        "follow_up_candidates": compact(value.get("follow_up_candidates"), 5),
        "source_coverage": {
            "decisions": source_coverage.get("decisions", "unknown"),
            "decision_outcomes": source_coverage.get("decision_outcomes", "unknown"),
            "outcome_history_complete": source_coverage.get("outcome_history_complete", False),
        },
        "interpretation_limit": str(value.get("interpretation_limit") or "")[:500],
    }



def _caregiver_shared_perspective_projection(value: Any) -> dict[str, Any]:
    """Expose only explicitly shared, attributed viewpoints in the caregiver UI."""
    if not isinstance(value, dict):
        value = {}
    differences = []
    for item in value.get("differences", [])[:3] if isinstance(value.get("differences"), list) else []:
        if not isinstance(item, dict):
            continue
        statements = []
        for statement in item.get("statements", [])[:6] if isinstance(item.get("statements"), list) else []:
            if not isinstance(statement, dict):
                continue
            statements.append({
                "record_id": str(statement.get("record_id") or ""),
                "content": str(statement.get("content") or "")[:500],
                "recorded_at": _jsonable(statement.get("recorded_at")),
                "context": str(statement.get("context") or "")[:240] or None,
            })
        differences.append({
            "claim_type": str(item.get("claim_type") or "care topic")[:120],
            "status": "different_shared_perspectives",
            "statements": statements,
            "interpretation_limit": str(item.get("interpretation_limit") or "")[:400],
        })
    complete = value.get("history_complete") is True and value.get("status") == "available"
    return {
        "status": "available" if complete else value.get("status", "unknown"),
        "history_complete": complete,
        "different_perspective_count": value.get("different_perspective_count", len(differences)),
        "differences": differences,
        "has_more": bool(
            value.get("has_more")
            or int(value.get("different_perspective_count") or len(differences)) > len(differences)
        ),
        "interpretation_limit": str(value.get("interpretation_limit") or "")[:400],
    }

def _current_care_projection_sort_key(item: dict[str, Any]) -> tuple[int, float, float, str]:
    """Order same-priority care entries by when care happened, not when it was entered.

    Backfilled records are commonly saved today but describe an earlier event.
    Event time therefore leads; record time is only the fallback and tie-breaker.
    Missing or invalid times remain last rather than being assigned an invented date.
    """
    def timestamp(value: Any) -> float | None:
        if value is None:
            return None
        parsed = value if isinstance(value, datetime) else None
        if parsed is None:
            try:
                parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            except (TypeError, ValueError, OverflowError):
                return None
        try:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except (ValueError, OverflowError, OSError):
            return None

    recorded = timestamp(item.get("recorded_at"))
    occurred = timestamp(item.get("occurred_at"))
    effective_event_time = occurred if occurred is not None else recorded
    return (
        int(item.get("priority", 99)),
        -(effective_event_time if effective_event_time is not None else float("-inf")),
        -(recorded if recorded is not None else float("-inf")),
        str(item.get("id") or ""),
    )


def _change_source_refs(
    change: Any,
    *,
    event_by_id: dict[str, Any],
    assertion_by_id: dict[str, Any],
    observation_by_id: dict[str, Any],
    evidence_by_id: dict[str, Any],
) -> list[dict[str, Any]]:
    """Resolve change source IDs across every supported persisted source type.

    Change.evidence_ids may refer to care events, caregiver assertions, or
    source-span observations. A missing source remains missing; it is never
    replaced with a guessed or cross-person record.
    """
    refs: list[dict[str, Any]] = []
    for raw_id in change.evidence_ids or []:
        source_id = str(raw_id)
        event = event_by_id.get(source_id)
        if event is not None:
            refs.append({
                "source": "events",
                "record_id": str(event.id),
                "title": str(event.title or event.event_type or "Care event")[:240],
                "occurred_at": event.occurred_at,
                "recorded_at": getattr(event, "recorded_at", None) or getattr(event, "created_at", None),
                "evidence_ids": [str(value) for value in (event.evidence_ids or []) if value],
            })
            continue
        assertion = assertion_by_id.get(source_id)
        if assertion is not None:
            refs.append({
                "source": "care_assertions",
                "record_id": str(assertion.id),
                "title": str(assertion.field or "Care detail")[:240],
                "occurred_at": assertion.observed_at,
                "recorded_at": assertion.recorded_at,
                "evidence_ids": [str(value) for value in (assertion.evidence_ids or []) if value],
            })
            continue
        observation = observation_by_id.get(source_id)
        if observation is not None:
            value = str(observation.value_text or "").strip()
            attribute = str(observation.attribute or "Care observation").strip()
            refs.append({
                "source": "evidence_observations",
                "record_id": str(observation.id),
                "title": (f"{attribute}: {value}" if value else attribute)[:240],
                "occurred_at": observation.occurred_at or observation.observed_at,
                "recorded_at": observation.recorded_at,
                "evidence_ids": [str(observation.evidence_id)] if observation.evidence_id else [],
            })
            continue
        evidence = evidence_by_id.get(source_id)
        if evidence is not None:
            refs.append({
                "source": "evidence",
                "record_id": str(evidence.id),
                "title": str(getattr(evidence, "title", None) or getattr(evidence, "type", None) or "Care note or document")[:240],
                "occurred_at": getattr(evidence, "occurred_at", None),
                "recorded_at": getattr(evidence, "ingested_at", None) or getattr(evidence, "uploaded_at", None),
                "evidence_ids": [str(evidence.id)],
            })
    return refs


def _near_duplicate_candidates(evidence_rows: list[Any]) -> dict[str, Any]:
    """Return conservative text-similarity candidates; never infer shared origin or corroboration."""
    if len(evidence_rows) > NEAR_DUPLICATE_MAX_RECORDS:
        return {
            "status": "not_run_record_limit",
            "algorithm_version": NEAR_DUPLICATE_ALGORITHM_VERSION,
            "candidate_groups": [],
            "records_considered": 0,
            "records_available": len(evidence_rows),
            "interpretation_limit": "Near-duplicate comparison was not run because the linked evidence set exceeds the bounded comparison limit; no conclusion about duplication or independence follows.",
        }

    normalized: dict[str, str] = {}
    for row in evidence_rows:
        source = getattr(row, "source_text", None)
        if not isinstance(source, str):
            continue
        text_value = re.sub(r"\s+", " ", source).strip().casefold()
        if len(text_value) >= NEAR_DUPLICATE_MIN_CHARS:
            normalized[str(row.id)] = text_value

    candidates: list[dict[str, Any]] = []
    ids = sorted(normalized)
    for index, left_id in enumerate(ids):
        for right_id in ids[index + 1:]:
            left, right = normalized[left_id], normalized[right_id]
            # Exact normalized duplicates are already reported separately; keep this
            # collection for near-duplicates only to avoid duplicating the same finding.
            if left == right:
                continue
            # Similarity is a candidate-generation heuristic only, not a probability,
            # source-independence assessment, or verification decision.
            if SequenceMatcher(None, left, right, autojunk=False).ratio() >= NEAR_DUPLICATE_RATIO:
                candidates.append({
                    "evidence_ids": [left_id, right_id],
                    "candidate_basis": "normalized_text_similarity",
                    "interpretation": "Text-similarity candidate only; inspect source lineage before deciding whether these records are duplicates or independent.",
                })
    return {
        "status": "completed",
        "algorithm_version": NEAR_DUPLICATE_ALGORITHM_VERSION,
        "candidate_groups": candidates,
        "records_considered": len(normalized),
        "records_available": len(evidence_rows),
        "interpretation_limit": "Text similarity does not establish copying, common origin, factual agreement, or source independence. The threshold is a candidate-generation rule, not a calibrated confidence score.",
    }


REVIEW_POLICY_VERSION = "evidence-review-v1"
REVIEW_CRITERIA = {
    "source attribution": {"present", "incomplete", "unverified", "not_assessed"},
    "independent corroboration": {"independent_source_linked", "copied_or_same_origin", "none_linked", "not_assessed"},
    "temporal context": {"specified", "partial", "missing", "conflicting", "not_assessed"},
    "evidence freshness": {"current", "stale", "historical", "undetermined", "not_assessed"},
    "record completeness": {"complete", "partial", "missing", "undetermined", "not_assessed"},
}


@router.post("/evidence/{evidence_id}/reviews", status_code=201)
def create_evidence_review(evidence_id: str, payload: dict[str, Any], request: Request, db: Session = Depends(get_db)):
    """Append a versioned, evidence-linked review; exact client retries return the same row."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
    if not caregiver_id:
        raise HTTPException(status_code=403, detail="A caregiver identity is required to review saved information")
    if not inspect(db.connection()).has_table("evidence_review_records"):
        raise HTTPException(status_code=503, detail="Evidence review storage is not available until schema migration completes")
    evidence = _active_evidence_query(db, person_id).filter(Evidence.id == evidence_id).first()
    if evidence is None:
        raise HTTPException(status_code=404, detail="Evidence not found")

    review_type = str(payload.get("review_type", "")).strip()
    outcome = str(payload.get("outcome", "")).strip()
    rationale = str(payload.get("rationale", "")).strip()
    policy_version = str(payload.get("policy_version", "")).strip()
    request_key = payload.get("request_key")
    criteria = payload.get("criteria")
    if request_key is not None and (
        not isinstance(request_key, str) or not 8 <= len(request_key) <= 128
    ):
        raise HTTPException(status_code=422, detail="request_key must contain 8 to 128 characters")
    if review_type not in REVIEW_TYPES:
        raise HTTPException(status_code=422, detail="Unsupported evidence review type")
    if outcome not in REVIEW_TYPES[review_type]:
        raise HTTPException(status_code=422, detail="Outcome is not valid for this review type")
    if not rationale:
        raise HTTPException(status_code=422, detail="Review rationale is required")
    if policy_version != REVIEW_POLICY_VERSION:
        raise HTTPException(status_code=422, detail=f"Unsupported review policy version; use {REVIEW_POLICY_VERSION}")
    if not isinstance(criteria, list) or len(criteria) != len(REVIEW_CRITERIA):
        raise HTTPException(status_code=422, detail="All versioned evidence review criteria must be supplied exactly once")
    seen_criteria = set()
    for item in criteria:
        if not isinstance(item, dict) or not all(
            isinstance(item.get(key), str) and item[key].strip()
            for key in ("criterion", "result", "rationale")
        ):
            raise HTTPException(
                status_code=422,
                detail="Each criterion must include criterion, result, and rationale text",
            )
        criterion = item["criterion"].strip()
        if criterion not in REVIEW_CRITERIA or criterion in seen_criteria:
            raise HTTPException(status_code=422, detail="Unsupported or duplicate evidence review criterion")
        if item["result"].strip() not in REVIEW_CRITERIA[criterion]:
            raise HTTPException(status_code=422, detail=f"Unsupported result for evidence review criterion: {criterion}")
        seen_criteria.add(criterion)
    if seen_criteria != set(REVIEW_CRITERIA):
        raise HTTPException(status_code=422, detail="All versioned evidence review criteria must be supplied")

    request_fingerprint = None
    if request_key:
        fingerprint_payload = {
            "person_id": person_id,
            "caregiver_id": caregiver_id,
            "evidence_id": evidence.id,
            "review_type": review_type,
            "outcome": outcome,
            "rationale": rationale,
            "policy_version": policy_version,
            "criteria": sorted(criteria, key=lambda item: item["criterion"]),
        }
        request_fingerprint = hashlib.sha256(
            json.dumps(
                fingerprint_payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        if db.get_bind().dialect.name == "postgresql":
            lock_identity = f"solenos-evidence-review:{person_id}:{caregiver_id}:{request_key}"
            lock_key = int.from_bytes(
                hashlib.sha256(lock_identity.encode("utf-8")).digest()[:8],
                byteorder="big",
                signed=True,
            )
            db.execute(text("SELECT pg_advisory_xact_lock(:lock_key)"), {"lock_key": lock_key})
        existing = db.query(EvidenceReviewRecord).filter(
            EvidenceReviewRecord.person_id == person_id,
            EvidenceReviewRecord.reviewed_by_caregiver_id == caregiver_id,
            EvidenceReviewRecord.request_key == request_key,
        ).with_for_update().first()
        if existing is not None:
            if existing.request_fingerprint != request_fingerprint or existing.evidence_id != evidence.id:
                raise HTTPException(status_code=409, detail="This review retry key was already used for different information")
            return {
                "id": existing.id,
                "evidence_id": existing.evidence_id,
                "person_id": existing.person_id,
                "review_type": existing.review_type,
                "outcome": existing.outcome,
                "rationale": existing.rationale,
                "criteria": existing.criteria,
                "policy_version": existing.policy_version,
                "source_attribution": json.loads(existing.source_attribution_snapshot),
                "reviewed_by_caregiver_id": existing.reviewed_by_caregiver_id,
                "created_at": existing.created_at,
                "care_continuity_execution": {"stages": {"reconciliation": "committed"}},
                "idempotent_replay": True,
            }

    attribution = {
        "evidence_id": evidence.id,
        "person_id": evidence.person_id,
        "evidence_type": evidence.type,
        "source_type": evidence.source_type,
        "source_text_present": bool(evidence.source_text),
        "uploaded_at": evidence.uploaded_at.isoformat() if evidence.uploaded_at else None,
        "uploaded_by_caregiver_id": evidence.uploaded_by_caregiver_id,
        "time_provenance": evidence.time_provenance,
        "location": evidence.location,
        "source_span_start": evidence.source_span_start,
        "source_span_end": evidence.source_span_end,
    }
    row = EvidenceReviewRecord(
        evidence_id=evidence.id,
        person_id=person_id,
        review_type=review_type,
        outcome=outcome,
        rationale=rationale,
        criteria=criteria,
        policy_version=policy_version,
        source_attribution_snapshot=json.dumps(attribution, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
        reviewed_by_caregiver_id=caregiver_id,
        request_key=request_key,
        request_fingerprint=request_fingerprint,
    )
    try:
        db.add(row)
        execution = execute_care_continuity_reconciliation(
            db,
            person_id,
            workflow="evidence_source_review",
            source_evidence_id=evidence.id,
        )
        db.commit()
        execution["stages"]["transaction"] = "committed"
        if execution.get("lifecycle_status") == "completed_in_caller_transaction":
            execution["stages"]["reconciliation"] = "committed"
        db.refresh(row)
    except IntegrityError as exc:
        db.rollback()
        if request_key:
            existing = db.query(EvidenceReviewRecord).filter(
                EvidenceReviewRecord.person_id == person_id,
                EvidenceReviewRecord.reviewed_by_caregiver_id == caregiver_id,
                EvidenceReviewRecord.request_key == request_key,
            ).first()
            if existing is not None:
                if existing.request_fingerprint != request_fingerprint or existing.evidence_id != evidence.id:
                    raise HTTPException(status_code=409, detail="This review retry key was already used for different information") from exc
                return {
                    "id": existing.id,
                    "evidence_id": existing.evidence_id,
                    "person_id": existing.person_id,
                    "review_type": existing.review_type,
                    "outcome": existing.outcome,
                    "rationale": existing.rationale,
                    "criteria": existing.criteria,
                    "policy_version": existing.policy_version,
                    "source_attribution": json.loads(existing.source_attribution_snapshot),
                    "reviewed_by_caregiver_id": existing.reviewed_by_caregiver_id,
                    "created_at": existing.created_at,
                    "care_continuity_execution": {"stages": {"reconciliation": "committed"}},
                    "idempotent_replay": True,
                }
        logger.exception("Evidence review uniqueness constraint rejected a write")
        raise HTTPException(status_code=503, detail="Evidence review could not be saved. Retry with the same request key.") from exc
    except Exception as exc:
        db.rollback()
        logger.exception("Evidence review and care reassessment could not be persisted")
        raise HTTPException(status_code=503, detail="Evidence review could not be saved with its care-record reassessment") from exc
    return {
        "id": row.id,
        "evidence_id": row.evidence_id,
        "person_id": row.person_id,
        "review_type": row.review_type,
        "outcome": row.outcome,
        "rationale": row.rationale,
        "criteria": row.criteria,
        "policy_version": row.policy_version,
        "source_attribution": json.loads(row.source_attribution_snapshot),
        "reviewed_by_caregiver_id": row.reviewed_by_caregiver_id,
        "created_at": row.created_at,
        "care_continuity_execution": execution,
        "idempotent_replay": False,
    }

@router.get("/evidence/{evidence_id}/reviews")
def list_evidence_reviews(evidence_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    if not inspect(db.connection()).has_table("evidence_review_records"):
        raise HTTPException(status_code=503, detail="Evidence review storage is not available until schema migration completes")
    evidence = _active_evidence_query(db, person_id).with_entities(Evidence.id).filter(Evidence.id == evidence_id).first()
    if evidence is None:
        raise HTTPException(status_code=404, detail="Evidence not found")
    rows = db.query(EvidenceReviewRecord).filter(
        EvidenceReviewRecord.evidence_id == evidence_id,
        EvidenceReviewRecord.person_id == person_id,
    ).order_by(EvidenceReviewRecord.created_at.asc(), EvidenceReviewRecord.id.asc()).all()
    return [
        {
            "id": row.id,
            "evidence_id": row.evidence_id,
            "person_id": row.person_id,
            "review_type": row.review_type,
            "outcome": row.outcome,
            "rationale": row.rationale,
            "criteria": row.criteria,
            "policy_version": row.policy_version,
            "source_attribution": json.loads(row.source_attribution_snapshot),
            "reviewed_by_caregiver_id": row.reviewed_by_caregiver_id,
            "created_at": row.created_at,
        }
        for row in rows
    ]


@router.get("/evidence/{evidence_id}/integrity")
def get_evidence_source_integrity(evidence_id: str, request: Request, db: Session = Depends(get_db)):
    """Compare the stored source-text hash with the current persisted text, within session scope."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    evidence = _active_evidence_query(db, person_id).filter(Evidence.id == evidence_id).first()
    if evidence is None:
        raise HTTPException(status_code=404, detail="Evidence not found")

    stored_hash = evidence.source_text_sha256
    computed_hash = (
        hashlib.sha256(evidence.source_text.encode("utf-8")).hexdigest()
        if evidence.source_text is not None
        else None
    )
    if stored_hash is None:
        integrity_status = "unavailable"
    elif computed_hash is None or not hmac.compare_digest(stored_hash, computed_hash):
        integrity_status = "mismatch"
    else:
        integrity_status = "match"

    binary_upload = db.query(EvidenceUpload).filter(
        EvidenceUpload.evidence_id == evidence.id
    ).first()
    binary_applicable = evidence.type in {"document", "medication_photo", "care_photo"}
    binary_status = "not_applicable"
    binary_stored_hash = None
    binary_computed_hash = None
    if binary_applicable:
        if binary_upload is None:
            binary_status = "missing"
        else:
            binary_stored_hash = binary_upload.sha256
            try:
                binary_content = read_document_binary(binary_upload)
                binary_computed_hash = hashlib.sha256(binary_content).hexdigest()
                binary_status = (
                    "match"
                    if hmac.compare_digest(binary_stored_hash, binary_computed_hash)
                    else "mismatch"
                )
            except Exception:
                binary_status = "mismatch"

    text_duplicate_ids = []
    if stored_hash and integrity_status == "match":
        possible_text_duplicates = (
            _active_evidence_query(db, person_id)
            .filter(
                Evidence.id != evidence.id,
                Evidence.source_text_sha256 == stored_hash,
            )
            .order_by(Evidence.uploaded_at.asc(), Evidence.id.asc())
            .all()
        )
        for candidate in possible_text_duplicates:
            candidate_hash = (
                hashlib.sha256(candidate.source_text.encode("utf-8")).hexdigest()
                if candidate.source_text is not None else None
            )
            if candidate_hash and candidate.source_text_sha256 and hmac.compare_digest(
                candidate.source_text_sha256, candidate_hash
            ) and hmac.compare_digest(stored_hash, candidate_hash):
                text_duplicate_ids.append(candidate.id)

    binary_duplicate_ids = []
    if binary_upload is not None and binary_status == "match":
        possible_binary_duplicates = (
            db.query(EvidenceUpload)
            .join(Evidence, Evidence.id == EvidenceUpload.evidence_id)
            .filter(
                Evidence.person_id == person_id,
                EvidenceUpload.evidence_id != evidence.id,
                EvidenceUpload.sha256 == binary_upload.sha256,
            )
            .order_by(EvidenceUpload.created_at.asc(), EvidenceUpload.evidence_id.asc())
            .all()
        )
        for candidate in possible_binary_duplicates:
            candidate_content = bytes(candidate.content)
            candidate_hash = hashlib.sha256(candidate_content).hexdigest()
            if (
                len(candidate_content) == candidate.size_bytes
                and len(candidate_content) == binary_upload.size_bytes
                and hmac.compare_digest(candidate.sha256, candidate_hash)
                and hmac.compare_digest(binary_upload.sha256, candidate_hash)
            ):
                binary_duplicate_ids.append(candidate.evidence_id)

    latest_freshness = (
        db.query(EvidenceFreshnessAssessment)
        .filter(
            EvidenceFreshnessAssessment.person_id == person_id,
            EvidenceFreshnessAssessment.evidence_id == evidence.id,
        )
        .order_by(EvidenceFreshnessAssessment.assessed_at.desc(), EvidenceFreshnessAssessment.id.desc())
        .first()
    )
    latest_completeness = (
        db.query(EvidenceCompletenessAssessment)
        .filter(
            EvidenceCompletenessAssessment.person_id == person_id,
            EvidenceCompletenessAssessment.subject_type == "evidence",
            EvidenceCompletenessAssessment.subject_id == evidence.id,
        )
        .order_by(EvidenceCompletenessAssessment.assessed_at.desc(), EvidenceCompletenessAssessment.id.desc())
        .first()
    )
    comparison_rows = (
        _active_evidence_query(db, person_id)
        .order_by(Evidence.uploaded_at.asc(), Evidence.id.asc())
        .limit(NEAR_DUPLICATE_MAX_RECORDS + 1)
        .all()
    )
    near_duplicate_assessment = _near_duplicate_candidates(comparison_rows)
    near_duplicate_groups = [
        group for group in near_duplicate_assessment["candidate_groups"]
        if evidence.id in group.get("evidence_ids", [])
    ]

    def iso(value):
        return value.isoformat() if value is not None else None

    return {
        "evidence_id": evidence.id,
        "person_id": evidence.person_id,
        "source_text_integrity_status": integrity_status,
        "stored_source_text_sha256": stored_hash,
        "recomputed_source_text_sha256": computed_hash,
        "hash_scope": "exact UTF-8 encoding of the currently stored source_text field",
        "original_binary_status": binary_status,
        "original_binary_available": binary_upload is not None if binary_applicable else None,
        "original_binary_stored_sha256": binary_stored_hash,
        "original_binary_recomputed_sha256": binary_computed_hash,
        "binary_hash_scope": "SHA-256 of original uploaded bytes plus stored byte-length comparison",
        "original_file_authenticity_verified": False,
        "external_source_reference": evidence.original_source_reference,
        "external_source_reference_access_status": (
            "not_checked" if evidence.original_source_reference else "not_provided"
        ),
        "exact_source_text_duplicate_candidate_ids": text_duplicate_ids,
        "exact_binary_duplicate_candidate_ids": binary_duplicate_ids,
        "duplicate_candidate_status": (
            "candidate_found" if text_duplicate_ids or binary_duplicate_ids else "no_exact_fingerprint_candidate_found"
        ),
        "near_duplicate_comparison_status": near_duplicate_assessment["status"],
        "near_duplicate_algorithm_version": near_duplicate_assessment["algorithm_version"],
        "near_duplicate_candidate_groups": near_duplicate_groups,
        "near_duplicate_interpretation_limit": near_duplicate_assessment["interpretation_limit"],
        "freshness_status": latest_freshness.freshness_status if latest_freshness else "not_assessed",
        "freshness_assessment_id": latest_freshness.id if latest_freshness else None,
        "completeness_status": latest_completeness.assessment_status if latest_completeness else "not_assessed",
        "completeness_assessment_id": latest_completeness.id if latest_completeness else None,
        "uploaded_by_caregiver_id": evidence.uploaded_by_caregiver_id,
        "original_author": evidence.original_author,
        "reported_by_label": evidence.reported_by_label,
        "reported_by_caregiver_id": evidence.reported_by_caregiver_id,
        "collected_by_caregiver_id": evidence.collected_by_caregiver_id,
        "collected_at": iso(evidence.collected_at),
        "occurred_at": iso(evidence.occurred_at),
        "occurred_at_timezone": evidence.occurred_at_timezone,
        "uploaded_at": iso(evidence.uploaded_at),
        "ingested_at": iso(evidence.ingested_at),
    }

@router.post(
    "/claims/{claim_id}/assessments",
    response_model=EvidenceClaimAssessmentResponse,
    status_code=201,
)
def create_claim_assessment(
    claim_id: str,
    payload: EvidenceClaimAssessmentCreate,
    request: Request,
    db: Session = Depends(get_db),
):
    """Append an explicit claim assessment with source passages and server-derived reviewer identity."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
    claim = db.query(CareAssertion).filter(
        CareAssertion.id == claim_id,
        CareAssertion.person_id == person_id,
    ).first()
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found")
    if not caregiver_id:
        raise HTTPException(status_code=403, detail="A caregiver identity is required to assess a claim")
    if payload.superseded_by_claim_id:
        target_claim = db.query(CareAssertion.id).filter(
            CareAssertion.id == payload.superseded_by_claim_id,
            CareAssertion.person_id == person_id,
        ).first()
        if target_claim is None or payload.superseded_by_claim_id == claim_id:
            raise HTTPException(status_code=422, detail="Supersession target must be a different claim in the same care record")
        # Prevent A -> B -> ... -> A supersession cycles. Only the latest explicit
        # assessment for each claim participates in this directed relationship.
        latest_assessments = {}
        for assessment in (
            db.query(EvidenceClaimAssessment)
            .filter(EvidenceClaimAssessment.person_id == person_id)
            .order_by(EvidenceClaimAssessment.claim_version.asc())
            .all()
        ):
            latest_assessments[assessment.claim_id] = assessment
        cursor = payload.superseded_by_claim_id
        visited = set()
        while cursor and cursor not in visited:
            if cursor == claim_id:
                raise HTTPException(status_code=422, detail="Claim supersession would create a cycle")
            visited.add(cursor)
            next_assessment = latest_assessments.get(cursor)
            cursor = (
                next_assessment.superseded_by_claim_id
                if next_assessment and next_assessment.status == "superseded"
                else None
            )

    links = [item.model_dump() for item in payload.evidence_links]
    evidence_ids = [item["evidence_id"] for item in links]
    if len(set(evidence_ids)) != len(evidence_ids):
        raise HTTPException(status_code=422, detail="Duplicate evidence IDs are not allowed in a claim assessment")

    evidence_rows = {}
    if evidence_ids:
        rows = _active_evidence_query(db, person_id).filter(Evidence.id.in_(evidence_ids)).all()
        evidence_rows = {row.id: row for row in rows}
        if set(evidence_rows) != set(evidence_ids):
            raise HTTPException(
                status_code=422,
                detail="Every linked evidence ID must exist in the authenticated care record",
            )

    relationships = {item["relationship"] for item in links}
    required_relationships = {
        "supported": {"supports"},
        "partially_supported": {"supports", "partial_support", "scope_limited"},
        "contradicted": {"contradicts"},
        "conflicting": {"supports", "contradicts"},
    }
    if payload.status in required_relationships:
        required = required_relationships[payload.status]
        if payload.status == "partially_supported":
            valid_support = bool(relationships & required)
        elif payload.status == "conflicting":
            valid_support = "supports" in relationships and "contradicts" in relationships
        else:
            valid_support = bool(relationships & required)
        if payload.status == "supported" and "contradicts" in relationships:
            valid_support = False
        if payload.status == "contradicted" and "supports" in relationships:
            valid_support = False
        if not valid_support:
            raise HTTPException(
                status_code=422,
                detail=f"Claim status {payload.status!r} requires matching explicit evidence relationships and cannot conceal incompatible links",
            )

    observations_by_evidence: dict[str, list[EvidenceObservation]] = {}
    superseded_observation_ids: set[str] = set()
    supporting_evidence_ids = sorted({
        str(item["evidence_id"])
        for item in links
        if item["relationship"] in {"supports", "partial_support", "scope_limited"}
    })
    if supporting_evidence_ids:
        observation_rows = db.query(EvidenceObservation).filter(
            EvidenceObservation.person_id == person_id,
            EvidenceObservation.evidence_id.in_(supporting_evidence_ids),
        ).order_by(EvidenceObservation.recorded_at.asc(), EvidenceObservation.id.asc()).limit(5001).all()
        if len(observation_rows) > 5000:
            raise HTTPException(
                status_code=422,
                detail="The linked evidence has too many structured observations to verify safely in one review.",
            )
        for observation in observation_rows:
            observations_by_evidence.setdefault(str(observation.evidence_id), []).append(observation)
        observation_ids = sorted({str(observation.id) for observation in observation_rows})
        if observation_ids:
            superseded_rows = db.query(EvidenceObservation.supersedes_observation_id).filter(
                EvidenceObservation.person_id == person_id,
                EvidenceObservation.supersedes_observation_id.in_(observation_ids),
            ).distinct().limit(5001).all()
            if len(superseded_rows) > 5000:
                raise HTTPException(
                    status_code=422,
                    detail="The linked evidence correction history is too large to verify safely in one review.",
                )
            superseded_observation_ids = {
                str(row[0]) for row in superseded_rows if row[0]
            }

    for item in links:
        evidence = evidence_rows[item["evidence_id"]]
        passage = item.get("source_passage")
        source_text = evidence.source_text or ""
        if passage is not None and passage not in source_text:
            raise HTTPException(
                status_code=422,
                detail=f"source_passage must be an exact substring of linked evidence {evidence.id}",
            )
        span_start = item.get("source_span_start")
        span_end = item.get("source_span_end")
        if span_start is not None and span_end is not None:
            if span_end > len(source_text) or source_text[span_start:span_end] != passage:
                raise HTTPException(
                    status_code=422,
                    detail=f"source span must identify the exact linked passage in evidence {evidence.id}",
                )

        if item["relationship"] not in {"supports", "partial_support", "scope_limited"}:
            continue
        observations = observations_by_evidence.get(str(evidence.id), [])
        current_observations = [
            observation for observation in observations
            if str(observation.id) not in superseded_observation_ids
        ]
        link_span_start, link_span_end = span_start, span_end
        if link_span_start is None and passage:
            passage_occurrences = [
                match.start() for match in re.finditer(re.escape(passage), source_text)
            ]
            if len(passage_occurrences) > 1 and observations:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"source passage occurs more than once in evidence {evidence.id}; "
                        "provide exact source span coordinates"
                    ),
                )
            if len(passage_occurrences) == 1:
                link_span_start = passage_occurrences[0]
                link_span_end = link_span_start + len(passage)

        matched_observations = []
        historical_observation_match = False
        for observation in observations:
            observation_passage = str(observation.source_passage or "")
            passage_overlap = bool(
                passage and observation_passage
                and (observation_passage in passage or passage in observation_passage)
            )
            observation_span_start = int(observation.source_span_start or 0)
            observation_span_end = int(observation.source_span_end or 0)
            span_overlap = bool(
                link_span_start is not None and link_span_end is not None
                and max(link_span_start, observation_span_start)
                < min(link_span_end, observation_span_end)
            )
            if span_overlap or (link_span_start is None and passage_overlap):
                if str(observation.id) in superseded_observation_ids:
                    historical_observation_match = True
                elif observation in current_observations:
                    matched_observations.append(observation)
        if historical_observation_match and matched_observations:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"source passage for evidence {evidence.id} overlaps both an earlier corrected "
                    "observation and a current observation; narrow the source span"
                ),
            )
        if historical_observation_match and not matched_observations:
            raise HTTPException(
                status_code=422,
                detail=f"source passage for evidence {evidence.id} refers only to an earlier corrected observation",
            )
        for observation in matched_observations:
            qualifier_source = {
                "source_passage": observation.source_passage,
                "negated": observation.negated,
                "hedge_marker": observation.hedge_marker,
                "ambiguity_note": observation.ambiguity_note,
            }
            if not structured_observation_qualifiers_preserved(claim.asserted_value, qualifier_source):
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "A supporting claim must preserve the source observation's negation, "
                        "uncertainty and ambiguity. Review the wording or use a different evidence relationship."
                    ),
                )

    dependency_snapshot = build_claim_dependency_snapshot(
        db, person_id, claim_id,
    )
    latest = (
        db.query(EvidenceClaimAssessment)
        .filter(
            EvidenceClaimAssessment.person_id == person_id,
            EvidenceClaimAssessment.claim_id == claim_id,
        )
        .order_by(EvidenceClaimAssessment.claim_version.desc())
        .first()
    )
    row = EvidenceClaimAssessment(
        person_id=person_id,
        claim_id=claim_id,
        claim_version=(latest.claim_version + 1) if latest else 1,
        status=payload.status,
        rationale=payload.rationale.strip(),
        policy_version=payload.policy_version,
        evidence_links=links,
        dependency_snapshot=dependency_snapshot,
        reviewed_by_caregiver_id=caregiver_id,
        supersedes_assessment_id=latest.id if latest else None,
        superseded_by_claim_id=payload.superseded_by_claim_id,
    )
    try:
        db.add(row)
        db.commit()
        db.refresh(row)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="A concurrent assessment changed this claim version. Reload the assessment history and retry.",
        ) from exc
    except Exception as exc:
        db.rollback()
        logger.exception("Claim assessment could not be persisted")
        raise HTTPException(status_code=503, detail="Claim assessment could not be persisted") from exc
    return row


@router.get(
    "/claims/{claim_id}/assessments",
    response_model=list[EvidenceClaimAssessmentResponse],
)
def list_claim_assessments(
    claim_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    claim = db.query(CareAssertion.id).filter(
        CareAssertion.id == claim_id,
        CareAssertion.person_id == person_id,
    ).first()
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found")
    return (
        db.query(EvidenceClaimAssessment)
        .filter(
            EvidenceClaimAssessment.person_id == person_id,
            EvidenceClaimAssessment.claim_id == claim_id,
        )
        .order_by(EvidenceClaimAssessment.claim_version.asc())
        .all()
    )


@router.get("/claims/{claim_id}/assessment-impact")
def get_claim_assessment_impact(
    claim_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Report deterministic reasons an existing claim assessment may need review.

    This endpoint does not verify truth, calculate confidence, or automatically
    rewrite an assessment. It compares the current claim/evidence links with the
    latest persisted assessment and checks declared prerequisite assessments.
    """
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    claim = db.query(CareAssertion).filter(
        CareAssertion.id == claim_id,
        CareAssertion.person_id == person_id,
    ).first()
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found")

    latest = (
        db.query(EvidenceClaimAssessment)
        .filter(
            EvidenceClaimAssessment.person_id == person_id,
            EvidenceClaimAssessment.claim_id == claim_id,
        )
        .order_by(EvidenceClaimAssessment.claim_version.desc())
        .first()
    )
    if latest is None:
        return {
            "claim_id": claim_id,
            "person_id": person_id,
            "status": "not_assessed",
            "assessment_id": None,
            "assessment_version": None,
            "review_required": True,
            "reasons": ["no_persisted_claim_assessment"],
            "missing_evidence_ids": [],
            "unassessed_claim_evidence_ids": list(claim.evidence_ids or []),
            "changed_prerequisite_claim_ids": [],
            "changed_observation_ids": [],
            "interpretation_limit": "This is a deterministic review trigger, not a claim-truth judgment or calibrated confidence score.",
        }

    links = latest.evidence_links if isinstance(latest.evidence_links, list) else []
    assessed_ids = {
        str(item.get("evidence_id"))
        for item in links
        if isinstance(item, dict) and item.get("evidence_id")
    }
    claim_evidence_ids = {str(item) for item in (claim.evidence_ids or [])}
    missing_evidence_ids = []
    if assessed_ids:
        existing = {
            str(row[0])
            for row in _active_evidence_query(db, person_id).with_entities(Evidence.id).filter(
                Evidence.id.in_(sorted(assessed_ids)),
            ).all()
        }
        missing_evidence_ids = sorted(assessed_ids - existing)

    unassessed_claim_evidence_ids = sorted(claim_evidence_ids - assessed_ids)
    reasons = []
    if missing_evidence_ids:
        reasons.append("previously_linked_evidence_is_unavailable")
    if unassessed_claim_evidence_ids:
        reasons.append("claim_has_evidence_not_in_latest_assessment")

    def _observations_added_after_assessment(target_claim_id: str, assessment):
        if assessment is None:
            return []
        target = db.query(CareAssertion).filter(
            CareAssertion.id == target_claim_id,
            CareAssertion.person_id == person_id,
        ).first()
        if target is None:
            return []
        target_evidence_ids = {str(value) for value in (target.evidence_ids or [])}
        target_assessment_links = assessment.evidence_links if isinstance(assessment.evidence_links, list) else []
        target_evidence_ids.update(
            str(item.get("evidence_id"))
            for item in target_assessment_links
            if isinstance(item, dict) and item.get("evidence_id")
        )
        if not target_evidence_ids or not inspect(db.connection()).has_table("evidence_observations"):
            return []
        rows = db.query(EvidenceObservation).filter(
            EvidenceObservation.person_id == person_id,
            EvidenceObservation.evidence_id.in_(target_evidence_ids),
        ).all()
        changed = []
        assessed_at = assessment.created_at
        for observation in rows:
            recorded_at = observation.recorded_at
            if assessed_at is None or recorded_at is None:
                continue
            left, right = assessed_at, recorded_at
            if left.tzinfo is None:
                left = left.replace(tzinfo=timezone.utc)
            if right.tzinfo is None:
                right = right.replace(tzinfo=timezone.utc)
            if right > left:
                changed.append(str(observation.id))
        return changed

    changed_observation_ids = _observations_added_after_assessment(claim_id, latest)
    if changed_observation_ids:
        reasons.append("source_observation_added_or_corrected_after_assessment")

    from app.models.care import Correction

    def _is_after(candidate, baseline):
        if candidate is None or baseline is None:
            return False
        left, right = candidate, baseline
        if left.tzinfo is None:
            left = left.replace(tzinfo=timezone.utc)
        if right.tzinfo is None:
            right = right.replace(tzinfo=timezone.utc)
        return left > right

    def _has_correction_after(target_type: str, target_id: str | None, baseline):
        if not target_id or baseline is None:
            return False
        correction_times = db.query(Correction.created_at).filter(
            Correction.person_id == person_id,
            Correction.target_type == target_type,
            Correction.target_id == str(target_id),
        ).all()
        return any(_is_after(row[0], baseline) for row in correction_times)

    def _claim_changed_after(claim_row, baseline):
        if claim_row is None or baseline is None:
            return False
        if _is_after(claim_row.recorded_at, baseline):
            return True
        revision_times = db.query(CareStateRevision.changed_at).filter(
            CareStateRevision.person_id == person_id,
            CareStateRevision.target_type == "care_assertions",
            CareStateRevision.target_id == str(claim_row.id),
        ).all()
        return any(_is_after(item[0], baseline) for item in revision_times)

    if _claim_changed_after(claim, latest.created_at):
        reasons.append("claim_assertion_changed_after_assessment")
    if claim.assertion_status in {"superseded", "rejected", "withdrawn"}:
        reasons.append("claim_is_no_longer_current")
    if _has_correction_after("care_event", claim.source_event_id, latest.created_at):
        reasons.append("source_event_corrected_after_assessment")
    if _has_correction_after("care_assertion", claim_id, latest.created_at):
        reasons.append("claim_assertion_corrected_after_assessment")

    # Walk the complete declared prerequisite chain. A changed source observation
    # or a newer prerequisite assessment makes each dependent assessment require review.
    all_dependency_edges = db.query(EvidenceClaimDependency).filter(
        EvidenceClaimDependency.person_id == person_id,
        EvidenceClaimDependency.dependency_type.in_({"derived_from", "requires"}),
    ).all()
    edges_by_claim = {}
    for edge in all_dependency_edges:
        edges_by_claim.setdefault(str(edge.claim_id), []).append(edge)
    changed_prerequisite_claim_ids = []
    pending_claim_ids = [str(claim_id)]
    visited_claim_ids = {str(claim_id)}
    while pending_claim_ids:
        dependent_id = pending_claim_ids.pop(0)
        dependent_assessment = latest if dependent_id == str(claim_id) else (
            db.query(EvidenceClaimAssessment)
            .filter(
                EvidenceClaimAssessment.person_id == person_id,
                EvidenceClaimAssessment.claim_id == dependent_id,
            )
            .order_by(EvidenceClaimAssessment.claim_version.desc())
            .first()
        )
        for edge in edges_by_claim.get(dependent_id, []):
            prerequisite_id = str(edge.depends_on_claim_id)
            if prerequisite_id in visited_claim_ids:
                continue
            visited_claim_ids.add(prerequisite_id)
            prerequisite = (
                db.query(EvidenceClaimAssessment)
                .filter(
                    EvidenceClaimAssessment.person_id == person_id,
                    EvidenceClaimAssessment.claim_id == prerequisite_id,
                )
                .order_by(EvidenceClaimAssessment.claim_version.desc())
                .first()
            )
            prerequisite_observation_changes = _observations_added_after_assessment(prerequisite_id, prerequisite)
            prerequisite_claim = db.query(CareAssertion).filter(
                CareAssertion.id == prerequisite_id,
                CareAssertion.person_id == person_id,
            ).first()
            prerequisite_assertion_changed = bool(
                prerequisite_claim
                and (
                    _claim_changed_after(
                        prerequisite_claim,
                        dependent_assessment.created_at if dependent_assessment else None,
                    )
                    or prerequisite_claim.assertion_status in {"superseded", "rejected", "withdrawn"}
                    or _has_correction_after(
                        "care_event",
                        prerequisite_claim.source_event_id,
                        dependent_assessment.created_at if dependent_assessment else None,
                    )
                    or _has_correction_after(
                        "care_assertion",
                        prerequisite_id,
                        dependent_assessment.created_at if dependent_assessment else None,
                    )
                )
            )
            assessment_changed = False
            if prerequisite and dependent_assessment and prerequisite.created_at and dependent_assessment.created_at:
                prerequisite_time = prerequisite.created_at
                dependent_time = dependent_assessment.created_at
                if prerequisite_time.tzinfo is None:
                    prerequisite_time = prerequisite_time.replace(tzinfo=timezone.utc)
                if dependent_time.tzinfo is None:
                    dependent_time = dependent_time.replace(tzinfo=timezone.utc)
                assessment_changed = prerequisite_time > dependent_time
            if prerequisite_observation_changes or prerequisite_assertion_changed or assessment_changed or prerequisite is None:
                changed_prerequisite_claim_ids.append(prerequisite_id)
            pending_claim_ids.append(prerequisite_id)
    if changed_prerequisite_claim_ids:
        reasons.append("prerequisite_claim_source_or_assessment_changed")

    # Conflicts are surfaced rather than resolved by recency, frequency, or
    # a majority of reports. A human must assess their scope and relevance.
    from app.models.uncertainty import Contradiction
    unresolved_conflicts = db.query(Contradiction).filter(
        Contradiction.person_id == person_id,
        Contradiction.subject_id == claim.subject_id,
        Contradiction.field == claim.field,
        Contradiction.resolution_status.notin_({"resolved", "superseded"}),
    ).order_by(Contradiction.created_at.asc(), Contradiction.id.asc()).limit(50).all()
    if unresolved_conflicts:
        reasons.append("matching_conflicts_remain_unresolved")

    review_required = bool(reasons or changed_prerequisite_claim_ids) or latest.status in {"unverified", "uncertain", "conflicting", "missing_evidence", "stale"}
    return {
        "claim_id": claim_id,
        "person_id": person_id,
        "status": "review_required" if review_required else "current_for_linked_sources",
        "assessment_id": latest.id,
        "assessment_version": latest.claim_version,
        "assessment_status": latest.status,
        "review_required": review_required,
        "reasons": reasons,
        "missing_evidence_ids": missing_evidence_ids,
        "unassessed_claim_evidence_ids": unassessed_claim_evidence_ids,
        "changed_prerequisite_claim_ids": sorted(set(changed_prerequisite_claim_ids)),
        "changed_observation_ids": changed_observation_ids,
        "unresolved_conflicts": [
            {
                "conflict_id": item.id,
                "field": item.field,
                "description": item.description,
                "resolution_status": item.resolution_status,
                "created_at": item.created_at.isoformat() if item.created_at else None,
            }
            for item in unresolved_conflicts
        ],
        "interpretation_limit": "A current assessment means only that these deterministic review triggers were not found in the bounded query. It does not establish clinical truth, semantic entailment, evidence completeness, source independence, or causal validity.",
    }


CLAIM_DEPENDENCY_TYPES = {"derived_from", "requires", "supports", "contradicts", "contextualizes"}
CLAIM_DAG_TYPES = {"derived_from", "requires"}


@router.post("/claims/{claim_id}/dependencies", status_code=201)
def create_claim_dependency(
    claim_id: str,
    payload: dict[str, Any],
    request: Request,
    db: Session = Depends(get_db),
):
    """Append a person-scoped claim relationship; dependency edges cannot form cycles."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
    claim = db.query(CareAssertion).filter(
        CareAssertion.id == claim_id,
        CareAssertion.person_id == person_id,
    ).first()
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found")
    target_id = str(payload.get("depends_on_claim_id") or "").strip()
    relationship_type = str(payload.get("dependency_type") or "").strip().lower()
    rationale = str(payload.get("rationale") or "").strip()
    if not target_id or not rationale:
        raise HTTPException(status_code=422, detail="depends_on_claim_id and a non-empty rationale are required")
    if relationship_type not in CLAIM_DEPENDENCY_TYPES:
        raise HTTPException(status_code=422, detail="Unsupported claim dependency type")
    if target_id == claim_id:
        raise HTTPException(status_code=422, detail="A claim cannot depend on itself")
    if not caregiver_id:
        raise HTTPException(status_code=403, detail="A caregiver identity is required to link claim dependencies")
    target = db.query(CareAssertion.id).filter(
        CareAssertion.id == target_id,
        CareAssertion.person_id == person_id,
    ).first()
    if target is None:
        # Do not disclose whether an ID exists in another person's care record.
        raise HTTPException(status_code=404, detail="Dependency target claim not found")

    if relationship_type in CLAIM_DAG_TYPES:
        edges = db.query(
            EvidenceClaimDependency.claim_id,
            EvidenceClaimDependency.depends_on_claim_id,
        ).filter(
            EvidenceClaimDependency.person_id == person_id,
            EvidenceClaimDependency.dependency_type.in_(CLAIM_DAG_TYPES),
        ).all()
        adjacency: dict[str, list[str]] = {}
        for source_id, dependency_id in edges:
            adjacency.setdefault(str(source_id), []).append(str(dependency_id))
        # Adding claim -> target is cyclic exactly when target already reaches claim.
        pending = [target_id]
        visited: set[str] = set()
        while pending:
            current = pending.pop()
            if current == claim_id:
                raise HTTPException(status_code=422, detail="Claim dependency would create a cycle")
            if current in visited:
                continue
            visited.add(current)
            pending.extend(adjacency.get(current, []))

    row = EvidenceClaimDependency(
        person_id=person_id,
        claim_id=claim_id,
        depends_on_claim_id=target_id,
        dependency_type=relationship_type,
        rationale=rationale,
        created_by_caregiver_id=caregiver_id,
    )
    try:
        db.add(row)
        db.commit()
        db.refresh(row)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="This exact claim relationship already exists") from exc
    except Exception as exc:
        db.rollback()
        logger.exception("Claim dependency could not be persisted")
        raise HTTPException(status_code=503, detail="Claim dependency could not be persisted") from exc
    return {
        "id": row.id,
        "person_id": row.person_id,
        "claim_id": row.claim_id,
        "depends_on_claim_id": row.depends_on_claim_id,
        "dependency_type": row.dependency_type,
        "rationale": row.rationale,
        "created_by_caregiver_id": row.created_by_caregiver_id,
        "created_at": row.created_at,
    }


@router.get("/claims/{claim_id}/dependencies")
def list_claim_dependencies(
    claim_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Return incoming and outgoing edges for one claim, without leaking other care records."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    claim = db.query(CareAssertion.id).filter(
        CareAssertion.id == claim_id,
        CareAssertion.person_id == person_id,
    ).first()
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found")
    rows = db.query(EvidenceClaimDependency).filter(
        EvidenceClaimDependency.person_id == person_id,
        or_(
            EvidenceClaimDependency.claim_id == claim_id,
            EvidenceClaimDependency.depends_on_claim_id == claim_id,
        ),
    ).order_by(EvidenceClaimDependency.created_at.asc(), EvidenceClaimDependency.id.asc()).all()
    return [{
        "id": row.id,
        "person_id": row.person_id,
        "claim_id": row.claim_id,
        "depends_on_claim_id": row.depends_on_claim_id,
        "dependency_type": row.dependency_type,
        "rationale": row.rationale,
        "created_by_caregiver_id": row.created_by_caregiver_id,
        "created_at": row.created_at,
        "direction": "outgoing" if row.claim_id == claim_id else "incoming",
    } for row in rows]


@router.get("/claims/{claim_id}/downstream-impact")
def get_claim_downstream_impact(
    claim_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Return a bounded, person-scoped downstream review queue after a claim changes.

    This is a read-only impact projection. It never rewrites claims, assessments,
    appointments, handoffs, decisions, or summaries. Every downstream claim is
    surfaced as a review candidate; a dependency edge is not treated as proof
    that the dependent claim is false.
    """
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    root = db.query(CareAssertion).filter(
        CareAssertion.id == claim_id,
        CareAssertion.person_id == person_id,
    ).first()
    if root is None:
        raise HTTPException(status_code=404, detail="Claim not found")

    edge_limit = 2000
    edge_rows = (
        db.query(EvidenceClaimDependency)
        .filter(EvidenceClaimDependency.person_id == person_id)
        .order_by(EvidenceClaimDependency.created_at.asc(), EvidenceClaimDependency.id.asc())
        .limit(edge_limit + 1)
        .all()
    )
    edge_truncated = len(edge_rows) > edge_limit
    edge_rows = edge_rows[:edge_limit]
    referenced_claim_ids = {
        str(value)
        for edge in edge_rows
        for value in (edge.claim_id, edge.depends_on_claim_id)
        if value
    }
    valid_claim_ids = {
        str(row[0])
        for row in db.query(CareAssertion.id).filter(
            CareAssertion.person_id == person_id,
            CareAssertion.id.in_(list(referenced_claim_ids or {"__none__"})),
        ).all()
    }
    invalid_claim_edges = [
        edge for edge in edge_rows
        if str(edge.claim_id) not in valid_claim_ids
        or str(edge.depends_on_claim_id) not in valid_claim_ids
    ]
    valid_edge_rows = [edge for edge in edge_rows if edge not in invalid_claim_edges]
    impact = build_claim_dependency_impact(
        valid_edge_rows,
        claim_id,
        edge_limit_reached=edge_truncated,
        max_nodes=1000,
        max_depth=64,
    )
    reachable_claim_ids = {
        str(claim_id),
        *(str(item["claim_id"]) for item in impact["impacted_claims"]),
    }
    relevant_invalid_claim_edges = [
        edge for edge in invalid_claim_edges
        if str(edge.depends_on_claim_id) in reachable_claim_ids
    ]
    invalid_edge_count = len(relevant_invalid_claim_edges)
    if invalid_edge_count:
        impact["impact_complete"] = False
        impact["status"] = "indeterminate_integrity"
        impact["invalid_or_cross_person_edge_count"] = invalid_edge_count

    # Typed relationships extend the claim-only graph to appointments, handoffs,
    # decisions, assessments and summaries when explicit dependency edges exist.
    typed_edge_limit = 4000
    typed_rows = (
        db.query(CareRecordRelationship)
        .filter(CareRecordRelationship.person_id == person_id)
        .order_by(CareRecordRelationship.created_at.asc(), CareRecordRelationship.id.asc())
        .limit(typed_edge_limit + 1)
        .all()
    )
    typed_truncated = len(typed_rows) > typed_edge_limit
    typed_rows = typed_rows[:typed_edge_limit]
    typed_rows = [
        row for row in typed_rows
        if str(row.relationship_type or "").casefold() in DEPENDENCY_RELATIONSHIP_TYPES
    ]
    entity_table_by_type = {
        "care_assertion": "care_assertions",
        "care_fact": "care_facts",
        "evidence": "evidence",
        "handoff_draft": "handoff_drafts",
        "care_event": "care_events",
        "appointment": "appointments",
        "appointment_workspace_record": "appointment_workspace_records",
        "caregiver_handoff": "caregiver_handoffs",
        "care_decision": "care_decisions",
        "decision_outcome": "decision_outcomes",
        "significance_assessment": "significance_assessments",
        "open_loop_record": "open_loop_records",
        "insight": "insights",
        "change": "changes",
        "situation": "situations",
        "pattern": "patterns",
        "care_action_outcome": "care_action_outcomes",
    }
    referenced_nodes = {}
    for row in typed_rows:
        for entity_type, entity_id in (
            (row.source_type, row.source_id),
            (row.target_type, row.target_id),
        ):
            table_name = entity_table_by_type.get(str(entity_type or "").casefold())
            if table_name and entity_id:
                referenced_nodes.setdefault(table_name, set()).add(str(entity_id))
    valid_typed_nodes = set()
    bind = db.get_bind()
    existing_tables = set(inspect(bind).get_table_names())
    for table_name, ids in referenced_nodes.items():
        if table_name not in existing_tables:
            continue
        table = Table(table_name, MetaData(), autoload_with=bind)
        if "id" not in table.c or "person_id" not in table.c:
            continue
        valid_typed_nodes.update(
            (table_name, str(row[0]))
            for row in db.execute(
                select(table.c.id).where(
                    table.c.person_id == person_id,
                    table.c.id.in_(list(ids)),
                )
            ).all()
        )
    valid_typed_relationships = [
        row for row in typed_rows
        if (
            entity_table_by_type.get(str(row.source_type or "").casefold()),
            str(row.source_id),
        ) in valid_typed_nodes
        and (
            entity_table_by_type.get(str(row.target_type or "").casefold()),
            str(row.target_id),
        ) in valid_typed_nodes
    ]
    invalid_typed_relationships = [
        row for row in typed_rows if row not in valid_typed_relationships
    ]
    root_has_declared_typed_dependency = any(
        str(row.target_type or "").casefold() == "care_assertion"
        and str(row.target_id) == str(claim_id)
        for row in valid_typed_relationships
    )
    typed_impact = build_typed_record_dependency_impact(
        valid_typed_relationships,
        "care_assertion",
        claim_id,
        # Absence of a root edge cannot establish absence of workflow
        # dependencies because legacy records have not been backfilled.
        incomplete=typed_truncated or not root_has_declared_typed_dependency,
        max_nodes=500,
        max_depth=32,
    )
    reachable_typed_nodes = {
        ("care_assertion", str(claim_id)),
        *(
            (str(item["record_type"]), str(item["record_id"]))
            for item in typed_impact["impacted_records"]
        ),
    }
    relevant_invalid_typed_relationships = [
        row for row in invalid_typed_relationships
        if (
            str(row.target_type or "").casefold(),
            str(row.target_id),
        ) in reachable_typed_nodes
    ]
    invalid_typed_relationship_count = len(relevant_invalid_typed_relationships)
    if invalid_typed_relationship_count:
        typed_impact["impact_complete"] = False
        typed_impact["status"] = "incomplete_integrity"
    typed_review_queue = [
        {
            **item,
            "review_required": True,
            "review_reason": (
                "typed_dependency_projection_incomplete"
                if not typed_impact["impact_complete"]
                else "dependency_review_not_proven"
            ),
        }
        for item in typed_impact["impacted_records"]
    ]
    impacted_ids = [item["claim_id"] for item in impact["impacted_claims"]]
    claim_rows = []
    latest_assessments = {}
    latest_revisions = {}
    source_revised_at = None

    if impacted_ids:
        claim_rows = db.query(CareAssertion).filter(
            CareAssertion.person_id == person_id,
            CareAssertion.id.in_(impacted_ids),
        ).all()
        assessments = (
            db.query(EvidenceClaimAssessment)
            .filter(
                EvidenceClaimAssessment.person_id == person_id,
                EvidenceClaimAssessment.claim_id.in_(impacted_ids),
            )
            .order_by(
                EvidenceClaimAssessment.claim_version.desc(),
                EvidenceClaimAssessment.created_at.desc(),
                EvidenceClaimAssessment.id.desc(),
            )
            .all()
        )
        for assessment in assessments:
            latest_assessments.setdefault(str(assessment.claim_id), assessment)
        revisions = (
            db.query(CareStateRevision)
            .filter(
                CareStateRevision.person_id == person_id,
                CareStateRevision.target_type.in_({"care_assertions", "care_assertion"}),
                CareStateRevision.target_id.in_([claim_id, *impacted_ids]),
            )
            .order_by(CareStateRevision.changed_at.desc(), CareStateRevision.id.desc())
            .all()
        )
        for revision in revisions:
            latest_revisions.setdefault(str(revision.target_id), revision)
        root_revision = latest_revisions.get(str(claim_id))
        source_revised_at = (
            root_revision.changed_at if root_revision else root.recorded_at
        )
    else:
        root_revision = (
            db.query(CareStateRevision)
            .filter(
                CareStateRevision.person_id == person_id,
                CareStateRevision.target_type.in_({"care_assertions", "care_assertion"}),
                CareStateRevision.target_id == claim_id,
            )
            .order_by(CareStateRevision.changed_at.desc(), CareStateRevision.id.desc())
            .first()
        )
        source_revised_at = root_revision.changed_at if root_revision else root.recorded_at

    def _utc(value):
        if value is None:
            return None
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    root_time = _utc(source_revised_at)
    root_revision_number = int(root_revision.revision_number) if root_revision else 0
    claim_by_id = {str(row.id): row for row in claim_rows}
    review_queue = []
    for impact_item in impact["impacted_claims"]:
        dependent_id = impact_item["claim_id"]
        dependent = claim_by_id.get(dependent_id)
        assessment = latest_assessments.get(dependent_id)
        assessment_time = _utc(assessment.created_at) if assessment else None
        assessment_after_change = bool(
            root_time and assessment_time and assessment_time > root_time
        )
        snapshot = (
            assessment.dependency_snapshot
            if assessment and isinstance(assessment.dependency_snapshot, dict)
            else {}
        )
        snapshot_dependencies = snapshot.get("dependencies")
        snapshot_dependencies = snapshot_dependencies if isinstance(snapshot_dependencies, list) else []
        source_snapshot = next(
            (
                item for item in snapshot_dependencies
                if isinstance(item, dict) and str(item.get("claim_id")) == str(claim_id)
            ),
            None,
        )
        dependency_snapshot_matches = dependency_snapshot_covers_source(
            snapshot,
            claim_id,
            root_revision_number,
            str(root.assertion_status or ""),
        )
        review_required = not (
            impact["impact_complete"]
            and dependent is not None
            and assessment is not None
            and dependency_snapshot_matches
        )
        review_queue.append({
            **impact_item,
            "claim_exists": dependent is not None,
            "claim_status": str(dependent.assertion_status) if dependent else "missing",
            "latest_assessment_id": assessment.id if assessment else None,
            "latest_assessment_version": assessment.claim_version if assessment else None,
            "latest_assessment_status": assessment.status if assessment else "not_assessed",
            "assessment_after_source_change": assessment_after_change,
            "dependency_snapshot_complete": snapshot.get("complete") is True,
            "dependency_snapshot_matches_source": dependency_snapshot_matches,
            "review_required": review_required,
            "review_reason": (
                "impact_projection_incomplete" if not impact["impact_complete"] else
                "dependent_claim_missing" if dependent is None else
                "no_persisted_assessment" if assessment is None else
                "dependency_snapshot_incomplete" if snapshot.get("complete") is not True else
                "source_claim_missing_from_dependency_snapshot" if source_snapshot is None else
                "dependency_snapshot_source_version_mismatch" if not dependency_snapshot_matches else
                "dependency_snapshot_matches_current_source"
            ),
        })

    return {
        "source_claim_id": claim_id,
        "person_id": person_id,
        "source_changed_at": source_revised_at.isoformat() if source_revised_at else None,
        "source_revision_number": root_revision_number,
        "source_assertion_status": str(root.assertion_status or ""),
        "impact_status": impact["status"],
        "impact_complete": impact["impact_complete"],
        "edge_count_examined": len(edge_rows),
        "valid_edge_count": len(valid_edge_rows),
        "invalid_or_cross_person_edge_count": invalid_edge_count,
        "edge_limit": edge_limit,
        "edge_limit_reached": edge_truncated,
        "invalid_or_cross_person_edges_make_impact_incomplete": invalid_edge_count > 0,
        "impacted_claim_count": impact["impacted_claim_count"],
        "review_required_count": sum(1 for item in review_queue if item["review_required"]),
        "review_queue": review_queue,
        "typed_record_impact": {
            **typed_impact,
            "edge_count_examined": len(typed_rows),
            "valid_edge_count": len(valid_typed_relationships),
            "invalid_or_cross_person_edge_count": invalid_typed_relationship_count,
            "edge_limit": typed_edge_limit,
            "edge_limit_reached": typed_truncated,
            "root_has_declared_dependency": root_has_declared_typed_dependency,
            "review_required_count": len(typed_review_queue),
            "review_queue": typed_review_queue,
        },
        "overall_impact_complete": impact["impact_complete"] and typed_impact["impact_complete"],
        "interpretation_limit": (
            "The claim graph and typed care-record graph cover only explicitly declared "
            "dependencies. Unknown entity types, missing records, cross-person links, cycles, "
            "and traversal limits make the relevant projection incomplete. No record is "
            "automatically changed; a caregiver/reviewer must perform and persist each review. "
            "No semantic dependency is inferred from text similarity or timestamps."
        ),
    }


RESOURCES = {
    "facts": "care_facts",
    "fact-evidence": "care_fact_evidence",
    "relationships": "care_record_relationships",
    "delta-items": "care_delta_items",
    "integrity-findings": "care_integrity_findings",
    "integrity-resolutions": "care_integrity_resolutions",
    "decisions": "care_decisions",
    "decision-outcomes": "decision_outcomes",
    "reconciliations": "care_reconciliation_records",
    "follow-up-links": "care_follow_up_links",
    "review-decisions": "care_review_decisions",
    "provenance": "care_provenance_records",
    "timeline": "care_timeline_entries",
    "change-assessments": "care_change_assessments",
    "events": "care_events",
    "evidence": "evidence",
    "changes": "changes",
    "situations": "situations",
    "state-revisions": "care_state_revisions",
    "temporal-facts": "temporal_facts",
    "temporal-relations": "temporal_relations",
    "temporal-relationships": "temporal_relationships",
    "temporal-reference-frames": "temporal_reference_frames",
    "temporal-contradictions": "temporal_contradictions",
    "uncertainty-assessments": "uncertainty_assessments",
    "causal-hypotheses": "causal_hypotheses",
    "causal-evidence": "causal_evidence",
    "contradictions": "contradictions",
    "significance-assessments": "significance_assessments",
    "delta-runs": "care_delta_runs",
    "open-questions": "open_questions",
    "information-gaps": "information_gaps",
    "assertions": "care_assertions",
    "caregiver-contexts": "caregiver_contexts",
    "caregiver-perspectives": "caregiver_perspectives",
    "caregiver-observations": "caregiver_observations",
    "living-records": "living_care_records",
    "record-provenance": "record_provenance",
    "record-provenance-links": "record_provenance_links",
    "record-change-sets": "care_record_change_sets",
    "record-change-items": "care_record_change_items",
    "corrections": "care_corrections",
    "amendments": "record_amendments",
    "amendment-items": "record_amendment_items",
    "record-audit": "care_record_audit_log",
    "uncertainties": "care_uncertainties",
    "missing-information": "care_missing_information",
    "conflicts": "care_conflicts",
    "action-outcomes": "care_action_outcomes",
    "outcomes": "care_action_outcomes",
    "record-identifiers": "care_record_identifiers",
    "record-sections": "care_record_sections",
    "record-links": "care_record_links",
    "record-status-history": "care_record_status_history",
    "fact-revisions": "care_fact_revisions",
    "assertion-revisions": "care_assertion_revisions",
    "decision-revisions": "care_decision_revisions",
    "event-revisions": "care_event_revisions",
    "observation-revisions": "care_observation_revisions",
    "change-revisions": "care_change_revisions",
    "situation-revisions": "care_situation_revisions",
    "evidence-revisions": "care_evidence_revisions",
    "record-retractions": "care_record_retractions",
    "record-restorations": "care_record_restorations",
}

WRITABLE = {
    "facts": {"subject_type", "subject_id", "fact_type", "fact_value", "epistemic_status",
              "effective_at", "superseded_by_fact_id", "review_notes"},
    "assertions": {"subject_type", "subject_id", "field", "assertion_kind", "asserted_value", "source_event_id", "source_label", "source_text", "source_context", "event_time_text", "evidence_ids", "observed_at", "review_after_days", "epistemic_state", "is_baseline", "replace_baseline"},
    "fact-evidence": {"fact_id", "evidence_id", "evidence_role", "source_span"},
    "relationships": {"source_type", "source_id", "relationship_type", "target_type", "target_id", "provenance"},
    "delta-items": {"delta_run_id", "item_type", "target_type", "target_id", "before_state",
                    "after_state", "evidence_ids", "reconciliation_status", "review_notes"},
    "integrity-findings": {"finding_type", "severity", "status", "target_type", "target_id",
                           "description", "evidence_ids", "detected_by"},
    "integrity-resolutions": {"finding_id", "resolution_status", "resolution_notes", "evidence_ids"},
    "decisions": {"title", "decision_text", "decision_status", "decided_at", "context", "evidence_ids", "client_reference_id"},
    "decision-outcomes": {"decision_id", "outcome_status", "observed_at", "description",
                          "evidence_ids", "source_event_ids", "is_intended_outcome", "client_reference_id"},
    "reconciliations": {"target_type", "target_id", "reconciliation_status", "competing_claim_ids",
                        "evidence_ids", "decision_notes"},
    "follow-up-links": {"source_type", "source_id", "target_type", "target_id", "follow_up_kind", "status", "due_at", "completed_at", "notes", "evidence_ids", "owner_caregiver_id"},
    "review-decisions": {"target_type", "target_id", "review_decision", "reason", "evidence_ids"},
    "provenance": {"target_type", "target_id", "source_type", "source_id", "evidence_id", "source_label", "source_span", "metadata"},
    "timeline": {"source_type", "source_id", "entry_type", "title", "summary", "occurred_at", "evidence_ids", "epistemic_status", "is_projection"},
    "change-assessments": {"change_id", "assessment_status", "significance", "evidence_status", "assessment_notes", "evidence_ids"},
    # Caregiver-reported context remains attributed perspective, not an LCR fact.
    # Identity fields are injected from the server-issued session below.
    "caregiver-contexts": {"context_type", "context_payload", "epistemic_status", "source_type", "source_id", "recorded_at", "effective_from", "effective_to", "notes"},
    "caregiver-perspectives": {"topic", "perspective_text", "epistemic_status", "evidence_ids", "source_type", "source_id", "recorded_at", "effective_from", "effective_to", "supersedes_id"},
    "caregiver-observations": {"observation_category", "description", "observed_value", "observed_at", "recorded_at", "epistemic_status", "observation_type", "evidence_ids", "source_type", "source_id"},
    "living-records": {"record_status", "schema_version"},
    "record-provenance": {"care_record_id", "source_type", "source_id", "author_label", "method", "recorded_at", "occurred_at", "effective_from", "effective_to", "reason", "metadata"},
    "record-provenance-links": {"provenance_id", "target_type", "target_id", "relationship"},
    "record-change-sets": {"care_record_id", "operation", "status", "reason", "provenance_id"},
    "record-change-items": {"change_set_id", "target_type", "target_id", "operation", "before_value", "after_value", "provenance_id"},
    "corrections": {"care_record_id", "target_type", "target_id", "original_value", "corrected_value", "correction_reason", "status", "provenance_id", "effective_at"},
    "amendments": {"care_record_id", "amendment_type", "reason", "status", "provenance_id"},
    "amendment-items": {"amendment_id", "target_type", "target_id", "field_name", "before_value", "after_value"},
    "record-audit": {"care_record_id", "actor_type", "actor_id", "action", "target_type", "target_id", "outcome", "reason", "metadata", "occurred_at", "request_id"},
    "uncertainties": {"care_record_id", "target_type", "target_id", "question", "uncertainty_type", "status", "source_ids", "resolved_at"},
    "missing-information": {"care_record_id", "topic", "description", "priority", "status", "resolved_at"},
    "conflicts": {"care_record_id", "conflict_type", "status", "claim_refs", "description", "resolution", "resolved_at"},
    "action-outcomes": {"action_id", "action_type", "outcome_status", "notes", "correction_text", "evidence_ids"},
    "outcomes": {"action_id", "action_type", "outcome_status", "notes", "correction_text", "evidence_ids"},
    "record-identifiers": {"care_record_id", "identifier_type", "identifier_fingerprint", "masked_value", "source_type", "source_id", "status", "valid_from", "valid_to"},
    "record-sections": {"care_record_id", "section_key", "section_payload"},
    "record-links": {"source_record_id", "target_record_id", "relationship"},
    "record-retractions": {"care_record_id", "target_type", "target_id", "reason", "provenance_id"},
    "record-restorations": {"care_record_id", "retraction_id", "reason", "provenance_id"},
}

def _active_evidence_query(db: Session, person_id: str):
    """Return only evidence still available to the caregiver for this person."""
    return db.query(Evidence).filter(
        Evidence.person_id == str(person_id),
        or_(
            Evidence.evidence_status.is_(None),
            func.lower(Evidence.evidence_status) != "deleted_by_caregiver",
        ),
    )


def _table(db: Session, name: str) -> Table:
    try:
        return Table(name, MetaData(), autoload_with=db.connection())
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Care-continuity schema is not ready: {name}") from exc

JSON_TEXT_FIELDS = {
    "evidence_ids", "source_event_ids", "source_ids", "source_assertion_ids", "matching_candidate_ids",
    "claim_refs", "competing_claim_ids", "context", "criteria", "metadata",
    "context_payload", "section_payload", "snapshot_payload", "before_state", "after_state",
}


def _jsonable(value: Any):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key in JSON_TEXT_FIELDS and isinstance(item, str) and item.lstrip().startswith(("[", "{")):
                try:
                    parsed = json.loads(item)
                    if isinstance(parsed, (list, dict)):
                        item = parsed
                except (TypeError, json.JSONDecodeError):
                    pass
            result[str(key)] = _jsonable(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value

def _validate_links(db: Session, person_id: str, resource: str, payload: dict):
    # Validate cross-table links against the same care recipient to prevent
    # accidentally attaching another person's source material.
    checks = {
        "fact-evidence": [("care_facts", "fact_id"), ("evidence", "evidence_id")],
        "delta-items": [("care_delta_runs", "delta_run_id")],
        "integrity-resolutions": [("care_integrity_findings", "finding_id")],
        "decision-outcomes": [("care_decisions", "decision_id")],
    }
    if resource == "provenance" and payload.get("evidence_id"):
        checks.setdefault(resource, []).append(("evidence", "evidence_id"))
    if resource == "change-assessments":
        checks.setdefault(resource, []).append(("changes", "change_id"))
    for table_name, field in checks.get(resource, []):
        value = payload.get(field)
        if not value:
            raise HTTPException(status_code=422, detail=f"{field} is required")
        table = _table(db, table_name)
        link_conditions = [table.c.id == value, table.c.person_id == person_id]
        if table_name == "evidence" and "evidence_status" in table.c:
            link_conditions.append(or_(
                table.c.evidence_status.is_(None),
                func.lower(table.c.evidence_status) != "deleted_by_caregiver",
            ))
        row = db.execute(select(table.c.id).where(*link_conditions)).first()
        if row is None:
            raise HTTPException(status_code=404, detail=f"{field} was not found in this care record")

    # Every explicit evidence reference must resolve within this care record.
    evidence_ids = payload.get("evidence_ids") or []
    if not isinstance(evidence_ids, list):
        raise HTTPException(status_code=422, detail="evidence_ids must be a JSON array")
    if evidence_ids:
        evidence = _table(db, "evidence")
        evidence_conditions = [
            evidence.c.person_id == person_id,
            evidence.c.id.in_(evidence_ids),
        ]
        if "evidence_status" in evidence.c:
            evidence_conditions.append(or_(
                evidence.c.evidence_status.is_(None),
                func.lower(evidence.c.evidence_status) != "deleted_by_caregiver",
            ))
        found = db.execute(
            select(evidence.c.id).where(*evidence_conditions)
        ).scalars().all()
        if set(map(str, found)) != set(map(str, evidence_ids)):
            raise HTTPException(status_code=404, detail="One or more evidence references are outside this care record")

    source_event_ids = payload.get("source_event_ids") or []
    if not isinstance(source_event_ids, list):
        raise HTTPException(status_code=422, detail="source_event_ids must be a JSON array")
    if source_event_ids:
        events = _table(db, "care_events")
        found_event_ids = db.execute(
            select(events.c.id).where(
                events.c.person_id == person_id, events.c.id.in_(source_event_ids)
            )
        ).scalars().all()
        if set(map(str, found_event_ids)) != set(map(str, source_event_ids)):
            raise HTTPException(status_code=404, detail="One or more source event references are outside this care record")

    typed_tables = {
        "care_fact": "care_facts", "fact": "care_facts",
        "care_decision": "care_decisions", "decision": "care_decisions",
        "care_event": "care_events", "event": "care_events",
        "evidence": "evidence", "change": "changes", "situation": "situations",
        "open_question": "open_questions", "information_gap": "information_gaps",
        "delta_item": "care_delta_items", "integrity_finding": "care_integrity_findings",
        "care_assertion": "care_assertions", "assertion": "care_assertions",
        "care_state_revision": "care_state_revisions", "state_revision": "care_state_revisions",
        "caregiver_context": "caregiver_contexts", "caregiver_perspective": "caregiver_perspectives",
        "caregiver_observation": "caregiver_observations",
        "record_change_set": "care_record_change_sets", "care_record_change_set": "care_record_change_sets",
        "record_change_item": "care_record_change_items", "care_record_change_item": "care_record_change_items",
        "care_correction": "care_corrections", "correction": "care_corrections",
        "record_amendment": "record_amendments", "amendment": "record_amendments",
        "care_uncertainty": "care_uncertainties", "uncertainty": "care_uncertainties",
        "care_conflict": "care_conflicts", "conflict": "care_conflicts",
        "care_action_outcome": "care_action_outcomes", "action_outcome": "care_action_outcomes",
        "living_care_record": "living_care_records", "living_record": "living_care_records",
        "care_record_retraction": "care_record_retractions", "record_retraction": "care_record_retractions",
    }
    links = []
    if resource in ("follow-up-links", "relationships"):
        links.extend([
            (payload.get("source_type"), payload.get("source_id"), "source_id"),
            (payload.get("target_type"), payload.get("target_id"), "target_id"),
        ])
    elif resource in ("review-decisions", "provenance", "record-provenance"):
        if resource in ("review-decisions", "provenance"):
            links.append((payload.get("target_type"), payload.get("target_id"), "target_id"))
        if resource in ("provenance", "record-provenance") and payload.get("source_id"):
            links.append((payload.get("source_type"), payload.get("source_id"), "source_id"))
    elif resource == "timeline":
        links.append((payload.get("source_type"), payload.get("source_id"), "source_id"))
    elif resource in ("caregiver-contexts", "caregiver-perspectives", "caregiver-observations"):
        if payload.get("source_id"):
            links.append((payload.get("source_type"), payload.get("source_id"), "source_id"))
    elif resource in ("record-provenance-links", "record-change-items", "corrections", "amendment-items", "record-audit", "uncertainties", "conflicts", "record-retractions"):
        if payload.get("target_id"):
            links.append((payload.get("target_type"), payload.get("target_id"), "target_id"))
    elif resource == "record-identifiers":
        if payload.get("source_id"):
            links.append((payload.get("source_type"), payload.get("source_id"), "source_id"))
    strict_link_resources = {"record-provenance", "record-provenance-links", "record-change-items", "corrections", "amendment-items", "record-audit", "uncertainties", "conflicts", "record-retractions", "record-identifiers"}
    for type_name, target_id, field_name in links:
        if not target_id:
            continue
        table_name = typed_tables.get(str(type_name or "").lower())
        if table_name is None:
            # Polymorphic IDs are security boundaries. Silently skipping an
            # unknown type lets a caller attach an unverified cross-record ID.
            # Reject unknown linked types for every resource, not just the
            # subset that was previously marked strict.
            raise HTTPException(status_code=422, detail=f"Unsupported {field_name} type for this record")
        linked = _table(db, table_name)
        if "person_id" not in linked.c:
            raise HTTPException(status_code=422, detail=f"{field_name} type is not person-scoped")
        linked_conditions = [linked.c.id == target_id, linked.c.person_id == person_id]
        if table_name == "evidence" and "evidence_status" in linked.c:
            linked_conditions.append(or_(
                linked.c.evidence_status.is_(None),
                func.lower(linked.c.evidence_status) != "deleted_by_caregiver",
            ))
        row = db.execute(select(linked.c.id).where(*linked_conditions)).first()
        if row is None:
            raise HTTPException(status_code=404, detail=f"{field_name} was not found in this care record")

    # Validate direct foreign-key-like references against the active person's
    # rows before inserts. These are logical links where the DB schema cannot
    # express a polymorphic foreign key.
    scoped_references = {
        "record-change-sets": (("living_care_records", "care_record_id"), ("record_provenance", "provenance_id")),
        "record-change-items": (("care_record_change_sets", "change_set_id"), ("record_provenance", "provenance_id")),
        "record-provenance-links": (("record_provenance", "provenance_id"),),
        "corrections": (("living_care_records", "care_record_id"), ("record_provenance", "provenance_id")),
        "amendments": (("living_care_records", "care_record_id"), ("record_provenance", "provenance_id")),
        "amendment-items": (("record_amendments", "amendment_id"),),
        "record-audit": (("living_care_records", "care_record_id"),),
        "uncertainties": (("living_care_records", "care_record_id"),),
        "missing-information": (("living_care_records", "care_record_id"),),
        "conflicts": (("living_care_records", "care_record_id"),),
        "record-identifiers": (("living_care_records", "care_record_id"),),
        "record-sections": (("living_care_records", "care_record_id"),),
        "record-links": (("living_care_records", "source_record_id"), ("living_care_records", "target_record_id")),
        "record-retractions": (("living_care_records", "care_record_id"), ("record_provenance", "provenance_id")),
        "record-restorations": (("living_care_records", "care_record_id"), ("care_record_retractions", "retraction_id"), ("record_provenance", "provenance_id")),
    }
    for table_name, field in scoped_references.get(resource, ()):
        value = payload.get(field)
        if value is None:
            continue
        linked = _table(db, table_name)
        row = db.execute(
            select(linked.c.id).where(linked.c.id == value, linked.c.person_id == person_id)
        ).first()
        if row is None:
            raise HTTPException(status_code=404, detail=f"{field} was not found in this care record")

def _append_revision_for_change_item(db: Session, person_id: str, caregiver_id: str, data: dict):
    target_type = str(data.get("target_type") or "").lower()
    revision_specs = {
        "care_fact": ("care_fact_revisions", "care_fact_id", "care_facts"),
        "fact": ("care_fact_revisions", "care_fact_id", "care_facts"),
        "care_assertion": ("care_assertion_revisions", "assertion_id", "care_assertions"),
        "assertion": ("care_assertion_revisions", "assertion_id", "care_assertions"),
        "care_decision": ("care_decision_revisions", "decision_id", "care_decisions"),
        "decision": ("care_decision_revisions", "decision_id", "care_decisions"),
        "care_event": ("care_event_revisions", "event_id", "care_events"),
        "event": ("care_event_revisions", "event_id", "care_events"),
        "caregiver_observation": ("care_observation_revisions", "observation_id", "caregiver_observations"),
        "care_observation": ("care_observation_revisions", "observation_id", "caregiver_observations"),
        "observation": ("care_observation_revisions", "observation_id", "caregiver_observations"),
        "care_change": ("care_change_revisions", "change_id", "changes"),
        "change": ("care_change_revisions", "change_id", "changes"),
        "care_situation": ("care_situation_revisions", "situation_id", "situations"),
        "situation": ("care_situation_revisions", "situation_id", "situations"),
        "care_evidence": ("care_evidence_revisions", "evidence_id", "evidence"),
        "evidence": ("care_evidence_revisions", "evidence_id", "evidence"),
    }
    spec = revision_specs.get(target_type)
    if spec is None:
        raise HTTPException(status_code=422, detail="This target type does not have an LCR revision schema")
    revision_table_name, target_column, state_target_type = spec
    target_id = str(data.get("target_id") or "").strip()
    if not target_id:
        raise HTTPException(status_code=422, detail="A revision target ID is required")

    # Share the exact target-scoped advisory lock used by the ORM revision
    # listener. Acquire it before the target row lock so Core and ORM writers
    # cannot allocate the same revision number or invert their lock order.
    if db.get_bind().dialect.name == "postgresql":
        lock_key = f"care-state-revision:{state_target_type}:{person_id}:{target_id}"
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": lock_key},
        )
    target_table = _table(db, state_target_type)
    target_row = db.execute(
        select(target_table).where(
            target_table.c.id == target_id,
            target_table.c.person_id == person_id,
        ).with_for_update()
    ).mappings().first()
    if target_row is None:
        raise HTTPException(status_code=404, detail="Revision target was not found in this care record")
    db.flush()

    revision_table = _table(db, revision_table_name)
    latest = db.execute(
        select(revision_table.c.revision_number)
        .where(revision_table.c[target_column] == target_id, revision_table.c.person_id == person_id)
        .order_by(desc(revision_table.c.revision_number))
        .limit(1)
    ).scalar_one_or_none()
    change_sets = _table(db, "care_record_change_sets")
    change_set = db.execute(
        select(change_sets.c.reason, change_sets.c.provenance_id)
        .where(change_sets.c.id == data.get("change_set_id"), change_sets.c.person_id == person_id)
    ).mappings().first()
    provenance_id = data.get("provenance_id") or (change_set.get("provenance_id") if change_set else None)
    db.execute(insert(revision_table).values(
        id=str(uuid.uuid4()),
        person_id=person_id,
        **{target_column: target_id},
        revision_number=int(latest or 0) + 1,
        previous_payload=data.get("before_value"),
        current_payload=data.get("after_value"),
        revision_reason=(change_set.get("reason") if change_set else None) or data.get("operation"),
        provenance_id=provenance_id,
        changed_by_caregiver_id=caregiver_id,
        changed_at=datetime.now(timezone.utc),
    ))

    previous_revision = db.query(CareStateRevision).filter(
        CareStateRevision.person_id == person_id,
        CareStateRevision.target_type == state_target_type,
        CareStateRevision.target_id == target_id,
    ).order_by(desc(CareStateRevision.revision_number)).first()
    previous_state = None
    if previous_revision is not None and previous_revision.after_state:
        try:
            previous_state = json.loads(previous_revision.after_state)
        except (TypeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=500, detail="The previous care-state revision is not valid JSON") from exc
    elif data.get("before_value") is not None:
        previous_state = data.get("before_value")

    operation = str(data.get("operation") or "").strip().casefold()
    change_kind = (
        "created" if operation in {"create", "created", "add", "added"}
        else "deleted" if operation in {"delete", "deleted", "remove", "removed", "retract", "retracted"}
        else "updated"
    )
    incoming_state = data.get("after_value")
    if change_kind == "deleted":
        current_state = None
    elif isinstance(previous_state, dict) and isinstance(incoming_state, dict):
        # Change-set payloads may contain only the changed fields. Preserve the
        # rest of the last recorded state so as-of reconstruction stays useful.
        current_state = {**previous_state, **incoming_state}
    else:
        current_state = incoming_state if incoming_state is not None else previous_state

    raw_evidence_ids = []
    target_evidence_ids = target_row.get("evidence_ids") if hasattr(target_row, "get") else None
    if target_evidence_ids is not None:
        if isinstance(target_evidence_ids, str):
            try:
                target_evidence_ids = json.loads(target_evidence_ids)
            except (TypeError, json.JSONDecodeError) as exc:
                raise HTTPException(status_code=422, detail="Stored evidence_ids are not a valid JSON array") from exc
        if not isinstance(target_evidence_ids, list):
            raise HTTPException(status_code=422, detail="Stored evidence_ids are not a JSON array")
        raw_evidence_ids.extend(target_evidence_ids)

    if state_target_type == "care_facts" and inspect(db.connection()).has_table("care_fact_evidence"):
        fact_evidence = _table(db, "care_fact_evidence")
        raw_evidence_ids.extend(
            row[0] for row in db.execute(
                select(fact_evidence.c.evidence_id).where(
                    fact_evidence.c.person_id == person_id,
                    fact_evidence.c.fact_id == target_id,
                )
            ).all()
        )

    if provenance_id and inspect(db.connection()).has_table("record_provenance"):
        provenance_table = _table(db, "record_provenance")
        provenance = db.execute(
            select(
                provenance_table.c.source_type,
                provenance_table.c.source_id,
                provenance_table.c.metadata,
            ).where(
                provenance_table.c.id == provenance_id,
                provenance_table.c.person_id == person_id,
            )
        ).mappings().first()
        if provenance is not None:
            source_type = str(provenance.get("source_type") or "").strip().casefold()
            source_id = provenance.get("source_id")
            if source_type in {"evidence", "care_evidence"} and source_id:
                raw_evidence_ids.append(str(source_id))
            metadata_value = provenance.get("metadata")
            if isinstance(metadata_value, str):
                try:
                    metadata_value = json.loads(metadata_value)
                except (TypeError, json.JSONDecodeError):
                    metadata_value = {}
            if isinstance(metadata_value, dict):
                metadata_evidence_ids = metadata_value.get("evidence_ids") or []
                if isinstance(metadata_evidence_ids, list):
                    raw_evidence_ids.extend(metadata_evidence_ids)

    candidate_evidence_ids = sorted({
        str(value).strip() for value in raw_evidence_ids
        if isinstance(value, (str, int)) and str(value).strip()
    })
    evidence_ids = []
    if candidate_evidence_ids:
        authorized_evidence_ids = {
            row[0] for row in db.query(Evidence.id).filter(
                Evidence.person_id == person_id,
                Evidence.id.in_(candidate_evidence_ids),
            ).all()
        }
        evidence_ids = [value for value in candidate_evidence_ids if value in authorized_evidence_ids]

    db.add(CareStateRevision(
        id=str(uuid.uuid4()),
        person_id=person_id,
        target_type=state_target_type,
        target_id=target_id,
        revision_number=int(previous_revision.revision_number if previous_revision else 0) + 1,
        change_kind=change_kind,
        before_state=(
            json.dumps(previous_state, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
            if previous_state is not None else None
        ),
        after_state=(
            json.dumps(current_state, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
            if current_state is not None else None
        ),
        evidence_ids=evidence_ids,
        changed_by_caregiver_id=caregiver_id,
        changed_at=datetime.now(timezone.utc),
    ))



def _append_unified_core_source_revision(
    db: Session,
    person_id: str,
    caregiver_id: str,
    table_name: str,
    row: dict[str, Any],
    *,
    change_kind: str = "created",
    before_state: dict[str, Any] | None = None,
) -> None:
    """Version a SQLAlchemy-Core source write in the canonical LCR revision ledger.

    Core inserts/updates bypass the ORM before_flush listener. This helper keeps
    their revision and Delta invalidation semantics aligned with ORM-backed
    sources, in the same transaction as the source write.
    """
    if table_name not in TRACKED_TABLES:
        raise HTTPException(status_code=422, detail="This care source is not configured for longitudinal revision tracking")
    target_id = str(row.get("id") or "").strip()
    if not target_id:
        raise HTTPException(status_code=422, detail="A persisted care source ID is required for revision tracking")

    if db.get_bind().dialect.name == "postgresql":
        lock_key = f"care-state-revision:{table_name}:{person_id}:{target_id}"
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": lock_key},
        )

    db.flush()
    latest = db.query(CareStateRevision.revision_number).filter(
        CareStateRevision.person_id == str(person_id),
        CareStateRevision.target_type == table_name,
        CareStateRevision.target_id == target_id,
    ).order_by(desc(CareStateRevision.revision_number)).first()
    evidence_ids = row.get("evidence_ids") or []
    if isinstance(evidence_ids, str):
        try:
            evidence_ids = json.loads(evidence_ids)
        except (TypeError, json.JSONDecodeError):
            evidence_ids = []
    if not isinstance(evidence_ids, list):
        evidence_ids = []

    db.add(CareStateRevision(
        id=str(uuid.uuid4()),
        person_id=str(person_id),
        target_type=table_name,
        target_id=target_id,
        revision_number=int(latest[0] if latest else 0) + 1,
        change_kind=change_kind,
        before_state=(
            json.dumps(_jsonable(before_state), sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
            if before_state is not None else None
        ),
        after_state=(
            json.dumps(_jsonable(dict(row)), sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
            if change_kind != "deleted" else None
        ),
        evidence_ids=sorted({
            str(value).strip() for value in evidence_ids
            if isinstance(value, (str, int)) and str(value).strip()
        }),
        changed_by_caregiver_id=str(caregiver_id) if caregiver_id else None,
        changed_at=datetime.now(timezone.utc),
    ))


@router.get("/context")
def read_lcr_context(
    request: Request,
    limit_per_source: int = Query(default=20, ge=1, le=50),
    query: str | None = Query(default=None, max_length=500),
    include_all_history: bool = Query(default=False),
    source_offsets_json: str | None = Query(default=None, max_length=4000),
    db: Session = Depends(get_db),
):
    """Read person-scoped LCR context, with explicit full-history paging when requested."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    source_offsets: dict[str, int] = {}
    if source_offsets_json:
        try:
            parsed_offsets = json.loads(source_offsets_json)
        except (TypeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=422, detail="source_offsets_json must be a JSON object of non-negative integer offsets") from exc
        if not isinstance(parsed_offsets, dict) or len(parsed_offsets) > 100:
            raise HTTPException(status_code=422, detail="source_offsets_json must be a JSON object with at most 100 sources")
        for source_name, offset in parsed_offsets.items():
            if (
                not isinstance(source_name, str)
                or not source_name.strip()
                or isinstance(offset, bool)
                or not isinstance(offset, int)
                or offset < 0
            ):
                raise HTTPException(status_code=422, detail="Each source offset must have a non-empty source name and a non-negative integer value")
            source_offsets[source_name] = offset
    if source_offsets and not include_all_history and not query:
        raise HTTPException(status_code=422, detail="Source pagination requires an explicit history or search request")
    return build_unified_lcr_context(
        db,
        person_id,
        caregiver_id,
        limit_per_source=limit_per_source,
        query=query,
        include_all_history=include_all_history,
        source_offsets=source_offsets,
    )


@router.get("/medications")
def current_medication_records(
    request: Request,
    db: Session = Depends(get_db),
    *,
    include_inactive: bool = False,
):
    """Return reviewed medication assertions and pending reports separately.

    Historical administration events are never promoted into medication instructions.
    Each medication is grouped from person-scoped CareAssertion rows sharing a stable
    subject_id. By default only explicitly active medication records are returned;
    reconciliation callers may request reviewed inactive records as match targets.
    Inactive records remain labelled as historical status reports and must not be
    interpreted as current prescriptions. Pending reports are never promoted.
    """
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    rows = db.query(CareAssertion).filter(
        CareAssertion.person_id == person_id,
        func.lower(CareAssertion.subject_type).in_(("medication", "medications")),
        CareAssertion.assertion_kind == "current_state",
        CareAssertion.assertion_status.in_(("reported", "review_required", "accepted", "caregiver_reviewed")),
    ).order_by(CareAssertion.recorded_at.desc(), CareAssertion.id.desc()).all()

    grouped: dict[str, list[CareAssertion]] = {}
    for row in rows:
        grouped.setdefault(str(row.subject_id), []).append(row)

    active_records: list[dict[str, Any]] = []
    pending_records: list[dict[str, Any]] = []

    def latest_caregiver_review(assertion: CareAssertion) -> datetime | None:
        if assertion.assertion_status not in {"accepted", "caregiver_reviewed"}:
            return None
        if not inspect(db.connection()).has_table("care_assertion_revisions"):
            return None
        revisions = _table(db, "care_assertion_revisions")
        return db.execute(
            select(revisions.c.changed_at)
            .where(
                revisions.c.person_id == person_id,
                revisions.c.assertion_id == assertion.id,
            )
            .order_by(desc(revisions.c.revision_number))
            .limit(1)
        ).scalar_one_or_none()

    for subject_id, claims in grouped.items():
        by_field: dict[str, list[CareAssertion]] = {}
        for claim in claims:
            by_field.setdefault(str(claim.field).strip().lower(), []).append(claim)

        def accepted_current(field_names: tuple[str, ...]) -> CareAssertion | None:
            candidates = [claim for field_name in field_names for claim in by_field.get(field_name, [])]
            if not candidates:
                return None
            live_values = {
                " ".join(str(item.asserted_value or "").casefold().split())
                for item in candidates
                if item.assertion_status in {"reported", "review_required", "accepted", "caregiver_reviewed"}
            }
            # Competing reports remain unresolved. Never select a winner by recency.
            if len(live_values) != 1:
                return None
            candidate = next(
                (item for item in candidates if item.assertion_status in {"accepted", "caregiver_reviewed"}),
                None,
            )
            if candidate is None:
                return None
            if candidate.epistemic_state not in {"reported", "observed", "verified"}:
                return None
            if get_freshness(candidate, reviewed_at=latest_caregiver_review(candidate)).get("status") != "within_review_window":
                return None
            return candidate

        name_claim = accepted_current(("name", "medication_name"))
        status_claim = accepted_current(("status", "medication_status"))
        status_value = str(status_claim.asserted_value or "").strip().casefold() if status_claim else ""
        if name_claim and status_claim and status_value != "active" and include_inactive:
            dose_claim = accepted_current(("dose", "medication_dose", "prescribed_dose"))
            strength_claim = accepted_current(("strength", "medication_strength"))
            instruction_claims = {
                field: accepted_current(aliases)
                for field, aliases in (
                    ("formulation", ("formulation", "medication_formulation")),
                    ("route", ("route", "medication_route")),
                    ("frequency", ("frequency", "medication_frequency")),
                    ("schedule", ("schedule", "medication_schedule", "administration_time")),
                    ("prescriber", ("prescriber", "medication_prescriber", "prescribing_professional")),
                    ("effective_from", ("effective_from", "start_date")),
                    ("effective_to", ("effective_to", "end_date")),
                    ("pharmacy", ("pharmacy", "medication_pharmacy")),
                )
            }
            active_records.append({
                "medication_id": subject_id,
                "name": str(name_claim.asserted_value).strip(),
                "dose": str(dose_claim.asserted_value).strip() if dose_claim else None,
                "strength": str(strength_claim.asserted_value).strip() if strength_claim else None,
                "instructions": {
                    field: str(claim.asserted_value).strip()
                    for field, claim in instruction_claims.items()
                    if claim is not None
                },
                "status": status_value,
                "reported_status": status_value,
                "record_status": "caregiver_reviewed_historical_status_report",
                "status_assertion_id": str(status_claim.id),
                "epistemic_state": status_claim.epistemic_state,
                "source_label": name_claim.source_label,
                "source_text": name_claim.source_text,
                "evidence_ids": list(dict.fromkeys([
                    *(str(value) for value in (name_claim.evidence_ids or [])),
                    *(str(value) for value in (status_claim.evidence_ids or [])),
                ])),
                "recorded_at": status_claim.recorded_at,
                "review_after_days": status_claim.review_after_days,
                "assertion_refs": {
                    "name": str(name_claim.id),
                    "status": str(status_claim.id),
                    "dose": str(dose_claim.id) if dose_claim else None,
                    "strength": str(strength_claim.id) if strength_claim else None,
                    **{
                        field: str(claim.id)
                        for field, claim in instruction_claims.items()
                        if claim is not None
                    },
                },
                "interpretation_limit": (
                    "This is a caregiver-reviewed historical medication status report, not a current active prescription."
                ),
            })
            continue
        if not name_claim or not status_claim or status_value != "active":
            def pending_claim(field_names: tuple[str, ...]) -> CareAssertion | None:
                candidates = [claim for field_name in field_names for claim in by_field.get(field_name, [])]
                live = [item for item in candidates if item.assertion_status in {"reported", "review_required", "accepted", "caregiver_reviewed"}]
                values = {" ".join(str(item.asserted_value or "").casefold().split()) for item in live}
                if len(values) != 1 or not live:
                    return None
                candidate = live[0]
                if candidate.epistemic_state not in {"reported", "observed", "verified"}:
                    return None
                freshness = get_freshness(
                    candidate,
                    reviewed_at=latest_caregiver_review(candidate),
                )
                if candidate.assertion_status in {"accepted", "caregiver_reviewed"} and freshness.get("status") == "within_review_window":
                    return None
                return candidate
            pending_name = pending_claim(("name", "medication_name"))
            pending_status = pending_claim(("status", "medication_status"))
            if pending_name and pending_status and str(pending_status.asserted_value).strip().casefold() == "active":
                pending_dose = pending_claim(("dose", "medication_dose", "prescribed_dose"))
                pending_strength = pending_claim(("strength", "medication_strength"))
                pending_instruction_claims = {
                    field: pending_claim(aliases)
                    for field, aliases in (
                        ("formulation", ("formulation", "medication_formulation")),
                        ("route", ("route", "medication_route")),
                        ("frequency", ("frequency", "medication_frequency")),
                        ("schedule", ("schedule", "medication_schedule", "administration_time")),
                        ("prescriber", ("prescriber", "medication_prescriber", "prescribing_professional")),
                        ("effective_from", ("effective_from", "start_date")),
                        ("effective_to", ("effective_to", "end_date")),
                        ("pharmacy", ("pharmacy", "medication_pharmacy")),
                    )
                }
                reviewed_before = any(
                    claim.assertion_status in {"accepted", "caregiver_reviewed"}
                    for claim in (pending_name, pending_status)
                )
                age_days = max(
                    (
                        get_freshness(
                            claim,
                            reviewed_at=latest_caregiver_review(claim),
                        ).get("age_days") or 0
                    )
                    for claim in (pending_name, pending_status)
                )
                review_days = min(
                    (
                        claim.review_after_days
                        for claim in (pending_name, pending_status)
                        if claim.review_after_days is not None
                    ),
                    default=None,
                )
                pending_records.append({
                    "medication_id": subject_id,
                    "name": str(pending_name.asserted_value).strip(),
                    "dose": str(pending_dose.asserted_value).strip() if pending_dose else None,
                    "strength": str(pending_strength.asserted_value).strip() if pending_strength else None,
                    "instructions": {
                        field: str(claim.asserted_value).strip()
                        for field, claim in pending_instruction_claims.items()
                        if claim is not None
                    },
                    "record_status": "needs_caregiver_review" if reviewed_before else "awaiting_caregiver_review",
                    "review_overdue": review_days is None or age_days > review_days,
                    "source_label": pending_name.source_label,
                    "source_text": pending_name.source_text,
                    "recorded_at": pending_name.recorded_at,
                    "assertion_refs": {
                        "name": str(pending_name.id),
                        "status": str(pending_status.id),
                        "dose": str(pending_dose.id) if pending_dose else None,
                        "strength": str(pending_strength.id) if pending_strength else None,
                        **{
                            field: str(claim.id)
                            for field, claim in pending_instruction_claims.items()
                            if claim is not None
                        },
                    },
                })
            continue
        dose_claim = accepted_current(("dose", "medication_dose", "prescribed_dose"))
        strength_claim = accepted_current(("strength", "medication_strength"))
        instruction_claims = {
            field: accepted_current(aliases)
            for field, aliases in (
                ("formulation", ("formulation", "medication_formulation")),
                ("route", ("route", "medication_route")),
                ("frequency", ("frequency", "medication_frequency")),
                ("schedule", ("schedule", "medication_schedule", "administration_time")),
                ("prescriber", ("prescriber", "medication_prescriber", "prescribing_professional")),
                ("effective_from", ("effective_from", "start_date")),
                ("effective_to", ("effective_to", "end_date")),
                ("pharmacy", ("pharmacy", "medication_pharmacy")),
            )
        }
        active_records.append({
            "medication_id": subject_id,
            "name": str(name_claim.asserted_value).strip(),
            "dose": str(dose_claim.asserted_value).strip() if dose_claim else None,
            "strength": str(strength_claim.asserted_value).strip() if strength_claim else None,
            "instructions": {
                field: str(claim.asserted_value).strip()
                for field, claim in instruction_claims.items()
                if claim is not None
            },
            "status": "active",
            "reported_status": "active",
            "status_assertion_id": str(status_claim.id),
            "record_status": "caregiver_reviewed_current_report",
            "epistemic_state": name_claim.epistemic_state,
            "source_label": name_claim.source_label,
            "source_text": name_claim.source_text,
            "evidence_ids": name_claim.evidence_ids or [],
            "recorded_at": name_claim.recorded_at,
            "review_after_days": name_claim.review_after_days,
            "assertion_refs": {
                "name": str(name_claim.id),
                "status": str(status_claim.id),
                "dose": str(dose_claim.id) if dose_claim else None,
                "strength": str(strength_claim.id) if strength_claim else None,
                **{
                    field: str(claim.id)
                    for field, claim in instruction_claims.items()
                    if claim is not None
                },
            },
            "interpretation_limit": (
                "Caregiver-reviewed report within its review window; this is not independent "
                "clinical verification or proof that the medicine was administered."
            ),
        })

    active_records.sort(key=lambda item: (item["name"].casefold(), item["medication_id"]))
    return {
        "medications": active_records,
        "pending_review": pending_records,
        "count": len(active_records),
        "source": "care_assertions",
        "history_events_promoted": False,
        "interpretation_limit": (
            "Only same-person medication assertions with an accepted review, an in-window "
            "review date, and an unambiguous name are returned. "
            + (
                "Explicitly inactive records are included only because this caller requested historical reconciliation matches; they are not current prescriptions. "
                if include_inactive else
                "Only records with an explicit active status are returned. "
            )
            + "Historical administration events are not medication instructions."
        ),
    }



@router.get("/medications/intelligence")
def medication_treatment_continuity_intelligence(
    request: Request,
    db: Session = Depends(get_db),
):
    """Read-only, person-scoped medication and treatment continuity assessment."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")

    assertion_rows = (
        db.query(CareAssertion)
        .filter(
            CareAssertion.person_id == person_id,
            func.lower(CareAssertion.subject_type).in_(("medication", "medications")),
            CareAssertion.assertion_kind == "current_state",
        )
        .order_by(CareAssertion.recorded_at.desc(), CareAssertion.id.desc())
        .limit(2000)
        .all()
    )
    medication_events = (
        db.query(CareEvent)
        .filter(
            CareEvent.person_id == person_id,
            or_(
                CareEvent.event_type.ilike("%medication%"),
                CareEvent.event_type.ilike("%medicine%"),
                CareEvent.event_type.ilike("%prescription%"),
                CareEvent.event_type.ilike("%dose%"),
                CareEvent.event_type.ilike("%refill%"),
                CareEvent.event_type.ilike("%supply%"),
                CareEvent.event_type.ilike("%withheld%"),
                CareEvent.title.ilike("%medication%"),
                CareEvent.description.ilike("%medication%"),
                CareEvent.title.ilike("%medicine%"),
                CareEvent.description.ilike("%medicine%"),
                CareEvent.title.ilike("%prescription%"),
                CareEvent.description.ilike("%prescription%"),
                CareEvent.title.ilike("%dose%"),
                CareEvent.description.ilike("%dose%"),
                CareEvent.event_type.ilike("%side_effect%"),
                CareEvent.title.ilike("%side effect%"),
                CareEvent.description.ilike("%side effect%"),
                CareEvent.title.ilike("%refill%"),
                CareEvent.description.ilike("%refill%"),
                CareEvent.title.ilike("%supply%"),
                CareEvent.description.ilike("%supply%"),
                CareEvent.title.ilike("%withheld%"),
                CareEvent.description.ilike("%withheld%"),
            ),
        )
        .order_by(desc(CareEvent.recorded_at), desc(CareEvent.id))
        .limit(500)
        .all()
    )
    reviewed_at_by_assertion: dict[str, datetime] = {}
    assertion_ids = [str(row.id) for row in assertion_rows]
    if assertion_ids and inspect(db.connection()).has_table("care_assertion_revisions"):
        revisions = _table(db, "care_assertion_revisions")
        revision_rows = db.execute(
            select(
                revisions.c.assertion_id,
                revisions.c.changed_at,
                revisions.c.revision_number,
            ).where(
                revisions.c.person_id == person_id,
                revisions.c.assertion_id.in_(assertion_ids),
            ).order_by(desc(revisions.c.revision_number))
        ).mappings().all()
        for revision in revision_rows:
            reviewed_at_by_assertion.setdefault(str(revision["assertion_id"]), revision["changed_at"])
    result = assess_medication_continuity(
        assertion_rows,
        medication_events,
        reviewed_at_by_assertion=reviewed_at_by_assertion,
    )
    # Appointment workspaces are a separate caregiver-authored source. Include
    # explicitly labelled medication context without promoting visit notes into
    # current medication instructions or mutating accepted LCR assertions.
    appointment_workspace_rows = (
        db.query(AppointmentWorkspaceRecord)
        .filter(AppointmentWorkspaceRecord.person_id == person_id)
        .order_by(desc(AppointmentWorkspaceRecord.updated_at), desc(AppointmentWorkspaceRecord.id))
        .limit(101)
        .all()
    )
    appointment_workspaces_truncated = len(appointment_workspace_rows) > 100
    appointment_workspace_rows = appointment_workspace_rows[:100]
    workspace_ids = [str(row.id) for row in appointment_workspace_rows]
    appointment_rows = (
        db.query(Appointment)
        .filter(Appointment.person_id == person_id)
        .order_by(desc(Appointment.updated_at), desc(Appointment.id))
        .limit(201)
        .all()
    )
    appointment_rows_truncated = len(appointment_rows) > 200
    appointment_rows = appointment_rows[:200]
    revision_rows = (
        db.query(AppointmentWorkspaceRevision)
        .filter(
            AppointmentWorkspaceRevision.person_id == person_id,
            AppointmentWorkspaceRevision.record_id.in_(workspace_ids),
        )
        .order_by(desc(AppointmentWorkspaceRevision.changed_at), desc(AppointmentWorkspaceRevision.revision_number))
        .limit(501)
        .all()
    ) if workspace_ids else []
    revision_rows_truncated = len(revision_rows) > 500
    revision_rows = revision_rows[:500]
    appointment_context = project_appointment_medication_context(
        appointment_workspace_rows,
        appointment_rows=appointment_rows,
        revision_rows=revision_rows,
        medication_assertions=assertion_rows,
    )
    result["appointment_medication_context"] = appointment_context
    result["source_coverage"]["appointment_workspaces_returned"] = len(appointment_workspace_rows)
    result["source_coverage"]["appointment_workspaces_limit"] = 100
    result["source_coverage"]["appointment_workspaces_may_be_truncated"] = appointment_workspaces_truncated
    result["source_coverage"]["appointment_records_returned"] = len(appointment_rows)
    result["source_coverage"]["appointment_records_limit"] = 200
    result["source_coverage"]["appointment_records_may_be_truncated"] = appointment_rows_truncated
    result["source_coverage"]["appointment_workspace_revisions_returned"] = len(revision_rows)
    result["source_coverage"]["appointment_workspace_revisions_limit"] = 500
    result["source_coverage"]["appointment_workspace_revisions_may_be_truncated"] = revision_rows_truncated
    if (
        appointment_workspaces_truncated or appointment_rows_truncated
        or revision_rows_truncated or appointment_context["source_coverage"]["records_may_be_truncated"]
    ):
        result["status"] = "partial"
        result["limitations"].append(
            "Appointment medication history reached a retrieval limit. Some current or earlier appointment notes may not be shown."
        )
    reporter_ids = {
        str(item.get("reported_by_caregiver_id"))
        for item in result.get("reported_medication_events", [])
        if isinstance(item, dict) and item.get("reported_by_caregiver_id")
    } | {
        str(item.get("reported_by_caregiver_id"))
        for item in appointment_context.get("records", [])
        if isinstance(item, dict) and item.get("reported_by_caregiver_id")
    }
    reporter_names = {
        str(row.id): str(row.preferred_name or row.name or "Caregiver")
        for row in db.query(Caregiver).filter(
            Caregiver.person_id == person_id,
            Caregiver.id.in_(reporter_ids),
        ).all()
    } if reporter_ids else {}
    for appointment_record in appointment_context.get("records", []):
        if isinstance(appointment_record, dict):
            reporter_id = str(appointment_record.get("reported_by_caregiver_id") or "")
            appointment_record["entered_by"] = reporter_names.get(reporter_id, "a caregiver")
    for event_list_key in (
        "reported_medication_events", "reported_administration_events", "reported_given_doses",
        "reported_missed_or_not_taken_doses", "reported_withheld_doses",
        "reported_refusals", "reported_uncertain_administration",
        "scheduled_doses_not_confirmed_as_given", "other_medication_reports",
        "reported_treatment_changes", "reported_possible_side_effects",
        "reported_availability_issues",
    ):
        for item in result.get(event_list_key, []):
            if isinstance(item, dict):
                reporter_id = str(item.get("reported_by_caregiver_id") or "")
                item["entered_by"] = reporter_names.get(reporter_id, "a caregiver")
    unresolved_questions = (
        db.query(OpenQuestion)
        .filter(
            OpenQuestion.person_id == person_id,
            OpenQuestion.subject_type.in_(("medication", "medication_report")),
            OpenQuestion.status.in_(("open", "unresolved")),
        )
        .order_by(desc(OpenQuestion.asked_at), desc(OpenQuestion.id))
        .limit(101)
        .all()
    )
    unresolved_questions_truncated = len(unresolved_questions) > 100
    unresolved_questions = unresolved_questions[:100]
    result["unresolved_treatment_questions"] = [
        {
            "question_id": str(question.id),
            "subject_type": str(question.subject_type),
            "subject_id": str(question.subject_id),
            "reported_medication_name": next((
                str(item.get("reported_medication_name")).strip()
                for item in (question.context or [])
                if isinstance(item, dict) and item.get("reported_medication_name")
            ), None),
            "required_fields": list(dict.fromkeys(
                str(field).strip().lower()
                for context_item in (question.context or [])
                if isinstance(context_item, dict)
                for key in ("instruction_conflict_fields", "reported_change_fields")
                for field in (context_item.get(key) or [])
                if isinstance(field, str) and field.strip()
            )),
            "question": str(question.question),
            "intended_answerer_label": question.intended_answerer_label,
            "priority": str(getattr(question.priority, "value", question.priority)),
            "asked_at": _iso(question.asked_at),
            "status": question.status,
            "evidence_ids": list(question.evidence_ids or [])[:20],
            "reported_change_kinds": list(dict.fromkeys(
                str(item.get("reported_change_kind"))
                for item in (question.context or [])
                if isinstance(item, dict) and item.get("reported_change_kind")
            )),
            "source_fields": list(dict.fromkeys(
                str(item.get("source_field"))
                for item in (question.context or [])
                if isinstance(item, dict) and item.get("source_field")
            )),
        }
        for question in unresolved_questions
    ]
    result["counts"]["unresolved_treatment_questions"] = len(unresolved_questions)
    result["question_coverage"] = {
        "returned": len(unresolved_questions),
        "limit": 100,
        "may_be_truncated": unresolved_questions_truncated,
    }
    if unresolved_questions_truncated:
        result["status"] = "partial"
        result["limitations"].append(
            "The unresolved medication question list reached its retrieval limit. Older open questions may not be shown."
        )
    result["source_coverage"] = {
        "assertions_returned": len(assertion_rows),
        "assertions_limit": 2000,
        "assertions_may_be_truncated": len(assertion_rows) == 2000,
        "events_returned": len(medication_events),
        "events_limit": 500,
        "events_may_be_truncated": len(medication_events) == 500,
        "appointment_workspaces_returned": len(appointment_workspace_rows),
        "appointment_workspaces_limit": 100,
        "appointment_workspaces_may_be_truncated": len(appointment_workspace_rows) == 100,
        "appointment_records_returned": len(appointment_rows),
        "appointment_records_limit": 200,
        "appointment_records_may_be_truncated": appointment_rows_truncated,
        "appointment_workspace_revisions_returned": len(revision_rows),
        "appointment_workspace_revisions_limit": 500,
        "appointment_workspace_revisions_may_be_truncated": revision_rows_truncated,
        "appointment_context_records_may_be_truncated": bool(appointment_context.get("source_coverage", {}).get("records_may_be_truncated")),
        "scope": "authenticated_person_only",
    }
    if result["source_coverage"]["assertions_may_be_truncated"] or result["source_coverage"]["events_may_be_truncated"]:
        result["status"] = "partial"
        result["limitations"].append(
            "A source reached its retrieval limit. This assessment is partial and must not be treated as a complete medication history."
        )
    return result


@router.post("/medications", status_code=201)
def create_medication_record(payload: dict[str, Any], request: Request, db: Session = Depends(get_db)):
    """Create a caregiver-reported medication record as append-only LCR assertions.

    New assertions remain reported until the caregiver explicitly reviews them.
    No historical medication event is promoted and no clinical verification is implied.
    """
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "add_evidence")
    if not caregiver_id:
        raise HTTPException(status_code=403, detail="A caregiver identity is required to add a medication record")
    name = str(payload.get("name") or "").strip()
    dose = str(payload.get("dose") or "").strip() or None
    note = str(payload.get("note") or "").strip()
    attributes = payload.get("attributes") or {}
    allowed_medication_attributes = {
        "strength", "formulation", "route", "frequency", "schedule",
        "prescriber", "effective_from", "effective_to", "pharmacy",
    }
    if not isinstance(attributes, dict):
        raise HTTPException(status_code=422, detail="Medication attributes must be an object")
    unsupported_attributes = set(attributes) - allowed_medication_attributes
    if unsupported_attributes:
        raise HTTPException(
            status_code=422,
            detail="Unsupported medication instruction fields: " + ", ".join(sorted(unsupported_attributes)),
        )
    normalized_attributes: dict[str, str] = {}
    for field_name, raw_value in attributes.items():
        if isinstance(raw_value, bool) or not isinstance(raw_value, (str, int, float)):
            raise HTTPException(status_code=422, detail=f"{field_name} must be a plain text value")
        value = str(raw_value).strip()
        if not value or len(value) > 240:
            raise HTTPException(status_code=422, detail=f"{field_name} must contain 1 to 240 characters")
        normalized_attributes[field_name] = value
    try:
        review_days = int(payload.get("review_after_days", 30))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Review period must be a positive number of days") from exc
    if not name or len(name) > 240:
        raise HTTPException(status_code=422, detail="Enter a medication name (up to 240 characters)")
    if dose and len(dose) > 240:
        raise HTTPException(status_code=422, detail="Dose must be 240 characters or fewer")
    if note and len(note) > 2000:
        raise HTTPException(status_code=422, detail="Note must be 2,000 characters or fewer")
    if review_days < 1 or review_days > 3650:
        raise HTTPException(status_code=422, detail="Review period must be between 1 and 3650 days")

    subject_id = str(uuid.uuid4())
    source_text = (
        f"Caregiver reported {name!r} as currently being used."
        + (f" Reported dose: {dose}." if dose else "")
        + (
            " Additional caregiver-reported instruction details: "
            + "; ".join(f"{key}={value}" for key, value in normalized_attributes.items()) + "."
            if normalized_attributes else ""
        )
        + (f" Caregiver note: {note}" if note else "")
    )
    base = {
        "subject_type": "medication",
        "subject_id": subject_id,
        "assertion_kind": "current_state",
        "epistemic_state": "reported",
        "source_label": "Caregiver report",
        "source_text": source_text,
        # The reflected Core insert does not apply ORM-side list defaults.
        # Persist an explicit empty evidence list for caregiver-authored reports.
        "evidence_ids": [],
        "review_after_days": review_days,
    }
    assertions = []
    previous_defer = db.info.get("defer_document_review_commit")
    db.info["defer_document_review_commit"] = True
    try:
        assertion_values = [
            ("medication_name", name),
            ("medication_status", "active"),
            ("dose", dose),
            *normalized_attributes.items(),
        ]
        for field_name, value in assertion_values:
            if value is None:
                continue
            assertion = create_resource(
                "assertions",
                {**base, "field": field_name, "asserted_value": value},
                request,
                db,
            )
            assertions.append(assertion)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        if previous_defer is None:
            db.info.pop("defer_document_review_commit", None)
        else:
            db.info["defer_document_review_commit"] = previous_defer

    return {
        "medication_id": subject_id,
        "name": name,
        "dose": dose,
        "status": "active",
        "record_status": "awaiting_caregiver_review",
        "assertions": assertions,
        "interpretation_limit": (
            "This is a caregiver report, not an independently verified prescription. "
            "It will not appear among current medication choices until explicitly reviewed."
        ),
    }


@router.post("/medications/{subject_id}/review")
def review_medication_record(subject_id: str, request: Request, db: Session = Depends(get_db)):
    """Explicitly accept the caregiver's own medication report as current, append-only review."""
    person_id, caregiver_id = _scoped_identity(request, db)
    rows = db.query(CareAssertion).filter(
        CareAssertion.person_id == person_id,
        func.lower(CareAssertion.subject_type).in_(("medication", "medications")),
        CareAssertion.subject_id == subject_id,
        CareAssertion.assertion_kind == "current_state",
    ).order_by(CareAssertion.recorded_at.asc(), CareAssertion.id.asc()).with_for_update().all()
    if not rows:
        raise HTTPException(status_code=404, detail="Medication report not found or incomplete in this care record")
    if not caregiver_id:
        raise HTTPException(status_code=403, detail="A caregiver identity is required to review a medication record")
    require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
    if not inspect(db.connection()).has_table("care_assertion_revisions"):
        raise HTTPException(
            status_code=503,
            detail="Medication review history is unavailable until the care-record revision migration is applied",
        )
    fields: dict[str, list[CareAssertion]] = {}
    aliases = {
        "name": "medication_name",
        "medication_name": "medication_name",
        "status": "medication_status",
        "medication_status": "medication_status",
        "medication_dose": "dose",
        "prescribed_dose": "dose",
        "medication_strength": "strength",
        "medication_formulation": "formulation",
        "medication_route": "route",
        "medication_frequency": "frequency",
        "medication_schedule": "schedule",
        "administration_time": "schedule",
        "medication_prescriber": "prescriber",
        "prescribing_professional": "prescriber",
        "start_date": "effective_from",
        "end_date": "effective_to",
        "medication_pharmacy": "pharmacy",
    }
    for row in rows:
        field = str(row.field).strip().lower()
        fields.setdefault(aliases.get(field, field), []).append(row)
    live_statuses = {"reported", "review_required", "accepted", "caregiver_reviewed"}
    terminal_statuses = {"rejected", "superseded", "retracted", "withdrawn"}
    conflicts = []
    for field, claims in fields.items():
        live_claims = [row for row in claims if str(row.assertion_status or "").casefold() in live_statuses]
        values = {
            normalize_medication_assertion_value(field, row.asserted_value)
            for row in live_claims
            if row.asserted_value is not None and str(row.asserted_value).strip()
        }
        if len(values) > 1:
            conflicts.append(field)
    if conflicts:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "medication_instruction_conflict",
                "message": "Different live medication instructions are recorded. Confirm the current instructions with the prescriber or pharmacist before reviewing this record.",
                "conflicting_fields": sorted(conflicts),
            },
        )
    if any(str(row.assertion_status or "").casefold() not in live_statuses | terminal_statuses for row in rows):
        raise HTTPException(status_code=409, detail="This medication report contains an unsupported review state")
    if any(
        str(row.epistemic_state or "").casefold() not in {"reported", "observed", "verified"}
        for row in rows if str(row.assertion_status or "").casefold() in live_statuses
    ):
        raise HTTPException(status_code=409, detail="Uncertain or inferred medication details cannot be accepted as current")
    name_claims = fields.get("medication_name") or []
    status_claims = fields.get("medication_status") or []
    name_claim = name_claims[0] if name_claims else None
    status_claim = status_claims[0] if status_claims else None
    if not name_claim or not status_claim:
        raise HTTPException(status_code=404, detail="Medication report not found or incomplete in this care record")
    if str(status_claim.asserted_value).strip().casefold() != "active":
        raise HTTPException(status_code=409, detail="Only an explicitly reported active medication can be reviewed as current")
    if any(row.assertion_status in {"rejected", "superseded", "retracted", "withdrawn"} for row in rows):
        raise HTTPException(status_code=409, detail="This medication report is no longer reviewable; create a new report instead")

    previous_defer = db.info.get("defer_document_review_commit")
    db.info["defer_document_review_commit"] = True
    reviewed = []
    try:
        for row in rows:
            result = review_assertion_status(
                row.id,
                {
                    "assertion_status": "accepted",
                    "review_after_days": row.review_after_days or 30,
                    "force_review": True,
                },
                request,
                db,
            )
            # Read the persisted ORM row back before reporting that the caregiver's
            # explicit review succeeded. A helper response alone is not proof that
            # the multi-assertion transaction retained the accepted state.
            db.flush()
            db.refresh(row, attribute_names=["assertion_status"])
            persisted_status = row.assertion_status
            if persisted_status != "accepted":
                # The review helper may update through reflected Core tables while
                # a multi-assertion transaction is deferred. Re-apply only the
                # already-authorized caregiver decision, scoped to this person,
                # and refuse to overwrite terminal assertion states.
                assertions_table = _table(db, "care_assertions")
                db.execute(
                    update(assertions_table).where(
                        assertions_table.c.id == row.id,
                        assertions_table.c.person_id == person_id,
                        assertions_table.c.assertion_status.notin_(("rejected", "superseded", "retracted")),
                    ).values(
                        assertion_status="accepted",
                        review_after_days=row.review_after_days or 30,
                        updated_by_caregiver_id=caregiver_id,
                    )
                )
                persisted_status = db.execute(
                    select(assertions_table.c.assertion_status).where(
                        assertions_table.c.id == row.id,
                        assertions_table.c.person_id == person_id,
                    )
                ).scalar_one_or_none()
            if persisted_status != "accepted":
                raise HTTPException(
                    status_code=503,
                    detail="Medication review could not be persisted; the report remains unreviewed",
                )
            reviewed.append({"id": row.id, "assertion_status": persisted_status})
        execution = execute_care_continuity_reconciliation(
            db,
            person_id,
            workflow="care_assertion_review",
            source_assertion_id=name_claim.id,
            source_evidence_ids=name_claim.evidence_ids or [],
        )
        db.commit()
        execution["stages"]["transaction"] = "committed"
        if execution.get("lifecycle_status") == "completed_in_caller_transaction":
            execution["stages"]["reconciliation"] = "committed"
    except Exception:
        db.rollback()
        raise
    finally:
        if previous_defer is None:
            db.info.pop("defer_document_review_commit", None)
        else:
            db.info["defer_document_review_commit"] = previous_defer

    return {
        "medication_id": subject_id,
        "name": name_claim.asserted_value,
        "record_status": "caregiver_reviewed_current_report",
        "assertions": reviewed,
        "care_continuity_execution": execution,
        "interpretation_limit": (
            "The caregiver explicitly reviewed this report. This is not independent clinical "
            "verification, proof of a prescription, or proof that medicine was administered."
        ),
    }



@router.post("/medication-reports/{question_id}/link")
def link_unmatched_medication_report(
    question_id: str,
    request: Request,
    payload: dict[str, Any],
    db: Session = Depends(get_db),
):
    """Let a caregiver explicitly link an unmatched medicine report to one exact-name LCR record."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
    medication_id = str(payload.get("medication_id") or "").strip()
    if not medication_id:
        raise HTTPException(status_code=422, detail="Choose the medication record this report belongs to")

    question = db.query(OpenQuestion).filter(
        OpenQuestion.id == question_id,
        OpenQuestion.person_id == person_id,
        OpenQuestion.status.in_(("open", "unresolved")),
    ).with_for_update().first()
    if question is None:
        raise HTTPException(status_code=404, detail="Unmatched medication report not found")
    if question.subject_type == "medication":
        linked_before = any(
            isinstance(item, dict)
            and item.get("source_kind") == "caregiver_explicit_medication_record_link"
            for item in (question.context or [])
        )
        if linked_before and str(question.subject_id) == medication_id:
            return {
                "question_id": question_id,
                "medication_id": medication_id,
                "status": "linked_pending_professional_confirmation",
                "matching_rule": "exact_normalized_medication_name_and_explicit_caregiver_selection",
                "idempotent_replay": True,
                "message": "This report is already linked to the medication record you selected. The reported change still needs professional confirmation.",
            }
        raise HTTPException(status_code=409, detail="This question is already linked to a different medication record.")
    if question.subject_type != "medication_report":
        raise HTTPException(status_code=404, detail="Unmatched medication report not found")

    context_items = question.context if isinstance(question.context, list) else []
    reported_names = {
        normalize_medication_assertion_value("medication_name", item.get("reported_medication_name"))
        for item in context_items
        if isinstance(item, dict) and item.get("reported_medication_name")
    }
    reported_names.discard("")
    if len(reported_names) != 1:
        raise HTTPException(status_code=409, detail="This report does not have one clear medicine name to match. Keep it as an unmatched report.")
    reported_name = next(iter(reported_names))

    medication_claims = db.query(CareAssertion).filter(
        CareAssertion.person_id == person_id,
        CareAssertion.subject_type.in_(("medication", "medications")),
        CareAssertion.subject_id == medication_id,
        CareAssertion.assertion_kind == "current_state",
        CareAssertion.assertion_status.in_(("reported", "review_required", "accepted", "caregiver_reviewed")),
    ).all()
    name_claims = [
        row for row in medication_claims
        if str(row.field).casefold() in {"medication_name", "name"}
    ]
    live_name_values = {
        normalize_medication_assertion_value("medication_name", row.asserted_value)
        for row in name_claims
        if row.asserted_value
    }
    if live_name_values != {reported_name}:
        raise HTTPException(
            status_code=422,
            detail="The selected medication record has a different or conflicting medicine name. Choose a record with one matching name.",
        )

    status_claims = [
        row for row in medication_claims
        if str(row.field).casefold() in {"medication_status", "status"}
    ]
    status_claim = max(
        status_claims,
        key=lambda row: (str(getattr(row, "recorded_at", None) or ""), str(getattr(row, "id", ""))),
        default=None,
    )
    if status_claim is None:
        raise HTTPException(status_code=409, detail="The selected medication record has no recorded status to review yet.")

    evidence_ids = list(dict.fromkeys(str(value) for value in (question.evidence_ids or []) if value))
    evidence_rows = db.query(Evidence).filter(
        Evidence.person_id == person_id,
        Evidence.id.in_(evidence_ids),
        Evidence.evidence_status.is_(None) | (Evidence.evidence_status != "deleted_by_caregiver"),
    ).all() if evidence_ids else []
    if not evidence_ids or {str(row.id) for row in evidence_rows} != set(evidence_ids):
        raise HTTPException(status_code=409, detail="The report's source evidence is no longer available in this care record.")

    before_state = _open_question_state(question)
    question.subject_type = "medication"
    question.subject_id = medication_id
    question.claim_id = str(status_claim.id)
    question.context = [
        *context_items,
        {
            "source_kind": "caregiver_explicit_medication_record_link",
            "reported_medication_name": next(
                item.get("reported_medication_name") for item in context_items
                if isinstance(item, dict) and item.get("reported_medication_name")
            ),
            "linked_medication_id": medication_id,
            "linked_by_caregiver_id": caregiver_id,
            "linked_at": datetime.now(timezone.utc).isoformat(),
            "matching_rule": "exact_normalized_medication_name_and_explicit_caregiver_selection",
        },
    ]
    _record_open_question_revision(
        db, question, before_state=before_state, change_kind="subject_linked",
        actor="caregiver_explicit_medication_link", changed_by_caregiver_id=caregiver_id,
    )
    db.commit()
    return {
        "question_id": question_id,
        "medication_id": medication_id,
        "status": "linked_pending_professional_confirmation",
        "matching_rule": "exact_normalized_medication_name_and_explicit_caregiver_selection",
        "message": "The report is linked to the medication record you selected. The reported change is still unconfirmed.",
    }


@router.post("/medications/{subject_id}/status-questions/{question_id}/review")
@router.post("/medications/{subject_id}/instruction-questions/{question_id}/review")
@router.post("/medications/{subject_id}/change-questions/{question_id}/review")
def review_medication_change_question(
    subject_id: str,
    question_id: str,
    request: Request,
    payload: dict[str, Any],
    db: Session = Depends(get_db),
):
    """Record a caregiver's report that a prescriber/pharmacist confirmed a medication change."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
    # Serialize this review against approved care-record erasure. Deletion takes
    # the same person-row lock before removing evidence or dependent records.
    from app.models.care import Person
    person_guard = db.query(Person).filter(Person.id == person_id).with_for_update().first()
    if person_guard is None:
        raise HTTPException(status_code=404, detail="Care record not found")
    instruction_only_review = "/instruction-questions/" in str(request.url.path)
    status_only_review = "/status-questions/" in str(request.url.path)
    if instruction_only_review and payload.get("confirmed_status") is not None:
        raise HTTPException(status_code=422, detail="An instruction review cannot change the medicine's status.")
    if status_only_review and payload.get("confirmed_status") is None:
        raise HTTPException(status_code=422, detail="Choose the medicine status the doctor or pharmacist confirmed.")
    if status_only_review and payload.get("confirmed_instructions"):
        raise HTTPException(status_code=422, detail="A medicine status review cannot change dose or other instructions.")

    question = db.query(OpenQuestion).filter(
        OpenQuestion.id == question_id,
        OpenQuestion.person_id == person_id,
        OpenQuestion.subject_type == "medication",
        OpenQuestion.subject_id == subject_id,
    ).with_for_update().first()
    if question is None:
        raise HTTPException(status_code=404, detail="Medication clarification question not found")
    if question.status not in {"open", "unresolved"}:
        replay_status = normalize_medication_assertion_value("medication_status", payload.get("confirmed_status")) if payload.get("confirmed_status") is not None else None
        replay_source = str(payload.get("confirmation_source") or "").strip().lower()
        replay_details = str(payload.get("confirmation_details") or "").strip()
        replay_instructions = payload.get("confirmed_instructions")
        replay_instructions = replay_instructions if isinstance(replay_instructions, dict) else {}
        normalized_replay_instructions = {
            str(field).strip().lower(): str(value or "").strip()
            for field, value in replay_instructions.items()
        }
        expected_answer = (
            f"Medication status: {replay_status}."
            if replay_status is not None else "Medication instructions:"
        )
        if normalized_replay_instructions:
            expected_answer += " Confirmed instructions: " + "; ".join(
                f"{field}: {value}" for field, value in normalized_replay_instructions.items()
            )
        expected_provenance = (
            f"Caregiver reports confirmation with the {replay_source}. "
            "This is a caregiver-reported account, not independent clinical verification. "
            + replay_details
        )
        prior_answer = db.query(OpenQuestionAnswerEvent).filter(
            OpenQuestionAnswerEvent.question_id == question_id,
            OpenQuestionAnswerEvent.person_id == person_id,
        ).order_by(desc(OpenQuestionAnswerEvent.answer_version)).first()
        prior_review = db.query(OpenQuestionReviewEvent).filter(
            OpenQuestionReviewEvent.question_id == question_id,
            OpenQuestionReviewEvent.person_id == person_id,
        ).order_by(desc(OpenQuestionReviewEvent.answer_version)).first()
        if (
            question.status == "answered"
            and question.answered_by_caregiver_id == caregiver_id
            and prior_answer is not None
            and prior_answer.answered_by_caregiver_id == caregiver_id
            and prior_answer.answer == expected_answer
            and prior_answer.answer_provenance == expected_provenance
            and prior_review is not None
            and prior_review.decision == "accepted"
        ):
            resulting_assertion = db.query(CareAssertion).filter(
                CareAssertion.id == prior_review.resulting_claim_id,
                CareAssertion.person_id == person_id,
                CareAssertion.subject_type.in_(("medication", "medications")),
                CareAssertion.subject_id == subject_id,
            ).first()
            if resulting_assertion is not None:
                related_assertions = db.query(CareAssertion).filter(
                    CareAssertion.person_id == person_id,
                    CareAssertion.subject_type.in_(("medication", "medications")),
                    CareAssertion.subject_id == subject_id,
                    CareAssertion.source_event_id == resulting_assertion.source_event_id,
                    CareAssertion.assertion_status == "accepted",
                ).order_by(CareAssertion.recorded_at.asc(), CareAssertion.id.asc()).all()
                return {
                    "medication_id": subject_id,
                    "question_id": question_id,
                    "assertion_id": str(resulting_assertion.id),
                    "assertion_ids": [str(row.id) for row in related_assertions],
                    "confirmed_status": replay_status,
                    "confirmed_instructions": normalized_replay_instructions,
                    "answer_event_id": str(prior_answer.id),
                    "review_event_id": str(prior_review.id),
                    "care_continuity_execution": prior_review.care_continuity_execution,
                    "record_status": "caregiver_reviewed_report",
                    "clinical_verification": "not_independently_verified",
                    "idempotent_replay": True,
                    "message": "This medication confirmation was already saved. SolenOS has not independently verified the prescription.",
                }
        raise HTTPException(status_code=409, detail="This medication question has already been answered or closed")
    if not question.claim_id:
        raise HTTPException(status_code=409, detail="This question is not linked to a current medication record")

    source_claim = db.query(CareAssertion).filter(
        CareAssertion.id == question.claim_id,
        CareAssertion.person_id == person_id,
        CareAssertion.subject_type.in_(("medication", "medications")),
        CareAssertion.subject_id == subject_id,
        CareAssertion.assertion_kind == "current_state",
        CareAssertion.assertion_status.in_(("reported", "review_required", "accepted", "caregiver_reviewed")),
    ).with_for_update().first()
    if source_claim is None:
        raise HTTPException(status_code=409, detail="The medication record linked to this question is no longer current")

    confirmed_status = (
        normalize_medication_assertion_value("medication_status", payload.get("confirmed_status"))
        if payload.get("confirmed_status") is not None and not instruction_only_review else None
    )
    allowed_statuses = {"active", "discontinued", "stopped", "held", "paused", "on_hold"}
    if confirmed_status is not None and confirmed_status not in allowed_statuses:
        raise HTTPException(
            status_code=422,
            detail="Choose the status the prescriber or pharmacist confirmed: active, discontinued, stopped, held, or paused",
        )
    if confirmed_status is not None and str(source_claim.field).casefold() not in {"medication_status", "status"}:
        raise HTTPException(status_code=409, detail="A medicine status review must be linked to its current status record.")
    confirmation_source = str(payload.get("confirmation_source") or "").strip().lower()
    if confirmation_source not in {"prescriber", "pharmacist"}:
        raise HTTPException(status_code=422, detail="Confirm whether this came from the prescriber or pharmacist")
    confirmation_details = str(payload.get("confirmation_details") or "").strip()
    if len(confirmation_details) < 8 or len(confirmation_details) > 1000:
        raise HTTPException(status_code=422, detail="Add confirmation details between 8 and 1,000 characters")
    raw_review_days = payload.get("review_after_days")
    if raw_review_days is None:
        # Preserve the medication's existing review interval. Do not invent a
        # new interval merely because a caregiver reported a professional call.
        review_days = source_claim.review_after_days
    else:
        if isinstance(raw_review_days, bool):
            raise HTTPException(status_code=422, detail="Review interval must be a whole number of days")
        try:
            review_days = int(raw_review_days)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="Review interval must be a whole number of days") from exc
    if review_days is not None and (review_days < 1 or review_days > 3650):
        raise HTTPException(status_code=422, detail="Review interval must be between 1 and 3,650 days")

    instruction_aliases = {
        "dose": ("dose", "medication_dose", "prescribed_dose"),
        "strength": ("strength", "medication_strength"),
        "formulation": ("formulation", "medication_formulation"),
        "route": ("route", "medication_route"),
        "frequency": ("frequency", "medication_frequency"),
        "schedule": ("schedule", "medication_schedule", "administration_time"),
        "prescriber": ("prescriber", "medication_prescriber", "prescribing_professional"),
        "effective_from": ("effective_from", "start_date"),
        "effective_to": ("effective_to", "end_date"),
        "pharmacy": ("pharmacy", "medication_pharmacy"),
    }
    raw_instructions = payload.get("confirmed_instructions")
    if raw_instructions is not None and not isinstance(raw_instructions, dict):
        raise HTTPException(status_code=422, detail="Confirmed medication instructions must be a field-to-value object")
    confirmed_instructions: dict[str, str] = {}
    for raw_field, raw_value in (raw_instructions or {}).items():
        field = str(raw_field).strip().lower()
        if field not in instruction_aliases:
            raise HTTPException(status_code=422, detail=f"Unsupported medication instruction field: {field}")
        value = str(raw_value or "").strip()
        if not value or len(value) > 240:
            raise HTTPException(status_code=422, detail=f"Add a confirmed value of 1 to 240 characters for {field}")
        confirmed_instructions[field] = value
    required_fields = {
        str(field).strip().lower()
        for context_item in (question.context or [])
        if isinstance(context_item, dict)
        for key in ("instruction_conflict_fields", "reported_change_fields")
        for field in (context_item.get(key) or [])
        if isinstance(field, str) and field.strip()
    }
    required_fields = {field for field in required_fields if field in instruction_aliases}
    missing_required_fields = sorted(required_fields - set(confirmed_instructions))
    if confirmed_status is None and not confirmed_instructions:
        raise HTTPException(status_code=422, detail="Confirm a medicine status or at least one exact medicine instruction.")
    if missing_required_fields:
        raise HTTPException(
            status_code=422,
            detail={
                "message": "Enter the exact instruction the prescriber or pharmacist confirmed before closing this question.",
                "required_fields": missing_required_fields,
            },
        )

    evidence_ids = list(dict.fromkeys(str(value) for value in (question.evidence_ids or []) if value))
    if not evidence_ids:
        raise HTTPException(status_code=409, detail="This medication change has no linked source evidence")
    evidence_rows = db.query(Evidence).filter(
        Evidence.person_id == person_id,
        Evidence.id.in_(evidence_ids),
        Evidence.evidence_status.is_(None) | (Evidence.evidence_status != "deleted_by_caregiver"),
    ).order_by(Evidence.id.asc()).populate_existing().with_for_update().all()
    if {str(row.id) for row in evidence_rows} != set(evidence_ids):
        raise HTTPException(status_code=409, detail="Some source evidence is no longer available in this care record")

    fields_to_supersede = {"medication_status", "status"} if confirmed_status is not None else set()
    for field in confirmed_instructions:
        fields_to_supersede.update(instruction_aliases[field])
    live_status_claims = db.query(CareAssertion).filter(
        CareAssertion.person_id == person_id,
        CareAssertion.subject_type.in_(("medication", "medications")),
        CareAssertion.subject_id == subject_id,
        CareAssertion.field.in_(tuple(fields_to_supersede)),
        CareAssertion.assertion_kind == "current_state",
        # Only previously reviewed assertions may be superseded by this explicit
        # confirmation. Unreviewed reports remain live so disagreement stays visible.
        CareAssertion.assertion_status.in_(("accepted", "caregiver_reviewed")),
    ).order_by(CareAssertion.recorded_at.asc(), CareAssertion.id.asc()).with_for_update().all()
    if (
        confirmed_status is not None
        and source_claim.assertion_status in {"accepted", "caregiver_reviewed"}
        and not any(str(row.id) == str(source_claim.id) for row in live_status_claims)
    ):
        raise HTTPException(status_code=409, detail="The current medication status changed before this review")

    review_workflow = (
        "medication_instruction_review" if confirmed_status is None else
        "medication_change_review" if confirmed_instructions else
        "medication_status_review"
    )
    review_title = (
        "Caregiver reported confirmed medicine instructions" if confirmed_status is None else
        "Caregiver reported a confirmed medicine status and instruction change" if confirmed_instructions else
        "Caregiver reported a confirmed medicine status change"
    )
    now = datetime.now(timezone.utc)
    previous_defer = db.info.get("defer_document_review_commit")
    db.info["defer_document_review_commit"] = True
    try:
        for row in live_status_claims:
            review_assertion_status(
                str(row.id),
                {
                    "assertion_status": "superseded",
                    "expected_assertion_status": str(row.assertion_status),
                    "expected_asserted_value": str(row.asserted_value or ""),
                    "reason": (
                        "Caregiver reports that the prescriber or pharmacist confirmed a newer medication instruction. "
                        "The earlier assertion remains in care history."
                    ),
                },
                request,
                db,
            )

        audit_event = CareEvent(
            person_id=person_id,
            event_type=review_workflow,
            status="recorded",
            occurred_at=None,
            occurred_at_precision="unknown",
            time_provenance="server_recorded_at",
            title=review_title,
            description=json.dumps({
                "medication_id": subject_id,
                "review_workflow": review_workflow,
                "confirmed_status": confirmed_status,
                "confirmation_source": confirmation_source,
                "confirmation_details": confirmation_details,
                "confirmed_instructions": confirmed_instructions,
                "clarification_question_id": question_id,
                "source_evidence_ids": evidence_ids,
                "clinical_verification": "not_independently_verified",
            }, ensure_ascii=False),
            evidence_ids=evidence_ids,
            tags=["medication", review_workflow, "caregiver_reported_professional_confirmation"],
            created_by_caregiver_id=caregiver_id,
        )
        db.add(audit_event)
        db.flush()

        new_assertion = None
        if confirmed_status is not None:
            new_assertion = create_assertion(
                db,
                CareAssertionCreate(
                person_id=person_id,
                subject_type="medication",
                subject_id=subject_id,
                field="medication_status",
                assertion_kind="current_state",
                asserted_value=confirmed_status,
                source_label="Caregiver-reported professional confirmation",
                source_text=(
                    f"Caregiver reports confirmation with the {confirmation_source}: "
                    f"{confirmation_details}"
                ),
                source_event_id=audit_event.id,
                evidence_ids=evidence_ids,
                review_after_days=review_days,
                epistemic_state="reported",
                created_by_caregiver_id=caregiver_id,
                updated_by_caregiver_id=caregiver_id,
            ),
            commit=False,
            source_context={
                "kind": "caregiver_reported_professional_confirmation",
                "confirmation_source": confirmation_source,
                "professional_confirmation_reported": True,
                "clinical_verification": "not_independently_verified",
                "clarification_question_id": question_id,
                "supersedes_assertion_ids": [str(row.id) for row in live_status_claims],
            },
            assertion_status="accepted",
        )
            db.flush()
        new_assertions = [new_assertion] if new_assertion is not None else []

        # Several open questions can legitimately refer to the same medication
        # status. Once one review supersedes that shared assertion, keep the
        # remaining questions open but rebase their source pointer to the new
        # accepted assertion. Their own evidence and unanswered state stay intact.
        superseded_status_ids = {
            str(row.id) for row in live_status_claims
            if str(row.field).casefold() in {"medication_status", "status"}
        }
        rebased_open_question_ids: list[str] = []
        if superseded_status_ids:
            sibling_questions = db.query(OpenQuestion).filter(
                OpenQuestion.person_id == person_id,
                OpenQuestion.subject_type == "medication",
                OpenQuestion.subject_id == subject_id,
                OpenQuestion.id != question_id,
                OpenQuestion.claim_id.in_(superseded_status_ids),
                OpenQuestion.status.in_(("open", "unresolved")),
            ).with_for_update().all()
            for sibling in sibling_questions:
                before_state = _open_question_state(sibling)
                previous_claim_id = str(sibling.claim_id)
                sibling.claim_id = str(new_assertion.id)
                sibling_context = sibling.context if isinstance(sibling.context, list) else []
                sibling.context = [
                    *sibling_context,
                    {
                        "source_kind": "related_medication_review_rebase",
                        "previous_claim_id": previous_claim_id,
                        "new_claim_id": str(new_assertion.id),
                        "triggering_question_id": question_id,
                        "rebased_at": now.isoformat(),
                        "interpretation": "question_remains_open_and_requires_its_own_confirmation",
                    },
                ]
                _record_open_question_revision(
                    db,
                    sibling,
                    before_state=before_state,
                    change_kind="source_assertion_rebased",
                    actor="related_medication_review_rebase",
                    changed_by_caregiver_id=caregiver_id,
                )
                rebased_open_question_ids.append(str(sibling.id))

        for field, value in confirmed_instructions.items():
            instruction_assertion = create_assertion(
                db,
                CareAssertionCreate(
                    person_id=person_id,
                    subject_type="medication",
                    subject_id=subject_id,
                    field=field,
                    assertion_kind="current_state",
                    asserted_value=value,
                    source_label="Caregiver-reported professional confirmation",
                    source_text=(
                        f"Caregiver reports confirmation with the {confirmation_source}: "
                        f"{confirmation_details} Confirmed {field}: {value}"
                    ),
                    source_event_id=audit_event.id,
                    evidence_ids=evidence_ids,
                    review_after_days=review_days,
                    epistemic_state="reported",
                    created_by_caregiver_id=caregiver_id,
                    updated_by_caregiver_id=caregiver_id,
                ),
                commit=False,
                source_context={
                    "kind": "caregiver_reported_professional_confirmation",
                    "confirmation_source": confirmation_source,
                    "professional_confirmation_reported": True,
                    "clinical_verification": "not_independently_verified",
                    "clarification_question_id": question_id,
                    "confirmed_field": field,
                },
                assertion_status="accepted",
            )
            db.flush()
            new_assertions.append(instruction_assertion)
            if new_assertion is None:
                new_assertion = instruction_assertion

        # Keep other open questions usable when this review replaces one of
        # their source instruction assertions. Rebase each question to the new
        # assertion for the same field; never point a dose question at a status claim.
        superseded_instruction_claims = [
            row for row in live_status_claims
            if str(row.field).casefold() not in {"medication_status", "status"}
        ]
        if superseded_instruction_claims:
            replacement_by_alias = {}
            for field, value in confirmed_instructions.items():
                replacement = next((item for item in new_assertions if str(item.field).casefold() == field), None)
                if replacement is not None:
                    for alias in instruction_aliases[field]:
                        replacement_by_alias[alias] = replacement
            superseded_instruction_ids = {str(item.id) for item in superseded_instruction_claims}
            sibling_questions = db.query(OpenQuestion).filter(
                OpenQuestion.person_id == person_id,
                OpenQuestion.subject_type == "medication",
                OpenQuestion.subject_id == subject_id,
                OpenQuestion.id != question_id,
                OpenQuestion.claim_id.in_(superseded_instruction_ids),
                OpenQuestion.status.in_(("open", "unresolved")),
            ).with_for_update().all()
            old_claim_by_id = {str(item.id): item for item in superseded_instruction_claims}
            for sibling in sibling_questions:
                old_claim = old_claim_by_id.get(str(sibling.claim_id))
                replacement = replacement_by_alias.get(str(old_claim.field).casefold()) if old_claim is not None else None
                if replacement is None:
                    continue
                before_state = _open_question_state(sibling)
                previous_claim_id = str(sibling.claim_id)
                sibling.claim_id = str(replacement.id)
                sibling_context = sibling.context if isinstance(sibling.context, list) else []
                sibling.context = [
                    *sibling_context,
                    {
                        "source_kind": "related_medication_instruction_review_rebase",
                        "previous_claim_id": previous_claim_id,
                        "new_claim_id": str(replacement.id),
                        "triggering_question_id": question_id,
                        "rebased_at": now.isoformat(),
                        "interpretation": "question_remains_open_and_requires_its_own_confirmation",
                    },
                ]
                _record_open_question_revision(
                    db,
                    sibling,
                    before_state=before_state,
                    change_kind="source_instruction_assertion_rebased",
                    actor="related_medication_instruction_review_rebase",
                    changed_by_caregiver_id=caregiver_id,
                )

        if new_assertion is None:
            raise HTTPException(status_code=422, detail="No medicine change was confirmed.")

        latest_answer_version = db.query(func.max(OpenQuestionAnswerEvent.answer_version)).filter(
            OpenQuestionAnswerEvent.question_id == question_id,
            OpenQuestionAnswerEvent.person_id == person_id,
        ).scalar()
        answer_version = int(latest_answer_version or 0) + 1
        answer_provenance = (
            f"Caregiver reports confirmation with the {confirmation_source}. "
            "This is a caregiver-reported account, not independent clinical verification."
        )
        answer_text = f"Medication status: {confirmed_status}." if confirmed_status is not None else "Medication instructions:"
        if confirmed_instructions:
            answer_text += " Confirmed instructions: " + "; ".join(
                f"{field}: {value}" for field, value in confirmed_instructions.items()
            )
        answer_event = OpenQuestionAnswerEvent(
            id=str(uuid.uuid4()),
            question_id=question_id,
            person_id=person_id,
            answer=answer_text,
            answer_provenance=answer_provenance + " " + confirmation_details,
            evidence_ids=evidence_ids,
            answer_version=answer_version,
            answered_by_caregiver_id=caregiver_id,
        )
        db.add(answer_event)
        question.status = "answered"
        question.answer = answer_text
        question.answer_provenance = answer_provenance
        question.answered_at = now
        question.answered_by_caregiver_id = caregiver_id
        question.closed_at = now
        question.closed_reason = (
            "Caregiver reports confirmation with the prescriber or pharmacist. "
            "SolenOS has not independently verified the clinical instruction."
        )
        review_event = OpenQuestionReviewEvent(
            question_id=question_id,
            person_id=person_id,
            answer_event_id=answer_event.id,
            answer_version=answer_version,
            decision="accepted",
            rationale=(
                "Accepted as a caregiver-reported account of professional confirmation. "
                "SolenOS has not independently verified the medicine status or instructions."
            ),
            reviewer_caregiver_id=caregiver_id,
            resulting_claim_id=new_assertion.id,
        )
        db.add(review_event)
        db.flush()

        execution = execute_care_continuity_reconciliation(
            db,
            person_id,
            workflow=review_workflow,
            source_assertion_id=new_assertion.id,
            source_evidence_ids=evidence_ids,
        )
        execution["stages"]["transaction"] = "committed"
        if execution.get("lifecycle_status") == "completed_in_caller_transaction":
            execution["stages"]["reconciliation"] = "committed"
        review_event.care_continuity_execution = execution
        db.commit()
        db.refresh(new_assertion)
        return {
            "medication_id": subject_id,
            "question_id": question_id,
            "review_workflow": review_workflow,
            "assertion_id": str(new_assertion.id),
            "assertion_ids": [str(row.id) for row in new_assertions],
            "confirmed_status": confirmed_status,
            "confirmed_instructions": confirmed_instructions,
            "superseded_assertion_ids": [str(row.id) for row in live_status_claims],
            "rebased_open_question_ids": rebased_open_question_ids,
            "answer_event_id": str(answer_event.id),
            "review_event_id": str(review_event.id),
            "care_continuity_execution": execution,
            "record_status": "caregiver_reviewed_report",
            "clinical_verification": "not_independently_verified",
            "message": (
                "The care record now reflects the medicine instructions you reported. The medicine status was not changed."
                if confirmed_status is None else
                "The care record now reflects the medicine status and instructions you reported."
                if confirmed_instructions else
                "The care record now reflects the medicine status you reported. The medicine instructions were not changed."
            ) + " SolenOS has not independently verified the prescription.",
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        logger.exception("Medication change review could not be committed")
        raise HTTPException(status_code=503, detail="The medication change review was not saved. The previous record remains unchanged.") from exc
    finally:
        if previous_defer is None:
            db.info.pop("defer_document_review_commit", None)
        else:
            db.info["defer_document_review_commit"] = previous_defer


def _is_verified_completed_event_correction(
    correction_row: dict[str, Any],
    verified_completed_correction_ids: set[str],
) -> bool:
    """Only a completed correction with a checked source link may replace an event."""
    correction_id = str(correction_row.get("id") or "")
    return (
        str(correction_row.get("processing_status") or "").casefold() == "completed"
        and bool(correction_id)
        and correction_id in verified_completed_correction_ids
    )


def _verified_event_correction_statuses(event_rows: list[dict[str, Any]]) -> dict[str, str]:
    """Return correction states only for links checked in this care-record scope."""
    verified: dict[str, str] = {}
    for event_row in event_rows:
        if not isinstance(event_row, dict) or event_row.get("correction_lineage_status") != "checked":
            continue
        linked = event_row.get("superseded_by_corrections")
        if not isinstance(linked, list):
            continue
        for correction in linked:
            if not isinstance(correction, dict) or not correction.get("id"):
                continue
            verified[str(correction["id"])] = str(correction.get("processing_status") or "unknown").casefold()
    return verified


def _current_care_source_label(row: dict, source_name: str, primary_source=None) -> str | None:
    """Return source type/context only, never reporter identity or document authorship."""
    return (
        row.get("source_label")
        or ("Caregiver report" if source_name == "action_outcomes" else None)
        or (
            "Caregiver report"
            if primary_source and primary_source.evidence_kind == "caregiver_report"
            else None
        )
    )


def _current_care_source_actors(row, primary_source=None):
    """Keep the person who recorded a source separate from its reporter.

    Recorder identity is derived only from explicit record-creation/upload
    metadata on this row. Reporter identity is never inferred from the
    recorder, uploader, or caregiver session; it may be inherited only from
    explicit reporter metadata on the row or its linked evidence.
    """
    recorded_by_caregiver_id = (
        row.get("recorded_by_caregiver_id")
        or row.get("created_by_caregiver_id")
        or row.get("uploaded_by_caregiver_id")
    )
    uploaded_by_caregiver_id = (
        row.get("uploaded_by_caregiver_id")
        or (getattr(primary_source, "uploaded_by_caregiver_id", None) if primary_source else None)
    )
    reported_by_caregiver_id = (
        row.get("reported_by_caregiver_id")
        or (getattr(primary_source, "reported_by_caregiver_id", None) if primary_source else None)
    )
    reported_by_label = (
        row.get("reported_by_label")
        or (getattr(primary_source, "reported_by_label", None) if primary_source else None)
    )
    observer_caregiver_id = (
        row.get("observer_caregiver_id")
        or (getattr(primary_source, "observer_caregiver_id", None) if primary_source else None)
    )
    observer_label = (
        row.get("observer_label")
        or (getattr(primary_source, "observer_label", None) if primary_source else None)
    )
    return {
        "recorded_by_caregiver_id": recorded_by_caregiver_id,
        "recorded_by_label": row.get("recorded_by_label"),
        "uploaded_by_caregiver_id": uploaded_by_caregiver_id,
        "reported_by_caregiver_id": reported_by_caregiver_id,
        "reported_by_label": reported_by_label,
        "observer_caregiver_id": observer_caregiver_id,
        "observer_label": observer_label,
    }


@router.get("/current-care")
def current_care_projection(
    request: Request,
    limit_per_source: int = Query(default=10, ge=1, le=50),
    source: str | None = None,
    db: Session = Depends(get_db),
):
    """Return a bounded caregiver-facing projection from existing scoped LCR sources.

    This is a read-only projection, not a new source of truth. It deliberately
    retains competing claims and labels source/status rather than inferring that
    the newest report is necessarily correct.
    """
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    if source is not None and source not in SOURCE_SPECS and source != "relationships":
        raise HTTPException(status_code=422, detail="Unknown care-history source")
    context = build_lcr_context(
        db,
        person_id,
        caregiver_id=caregiver_id,
        limit_per_source=limit_per_source,
        only_sources={source} if source else None,
    )
    # Decision/outcome follow-up must not infer absence from the small recent
    # page used by the current-care card. Run a separate bounded full-history
    # projection for these two sources only; >200 records remains explicitly
    # partial and cannot produce "no outcome recorded" conclusions.
    if source is None:
        decision_context = build_lcr_context(
            db,
            person_id,
            caregiver_id=caregiver_id,
            limit_per_source=200,
            include_all_history=True,
            only_sources={"decisions", "decision_outcomes"},
        )
        context["decision_support_projection"] = (
            decision_context.get("historical_understanding") or {}
        ).get("decision_support") or {}
    sources = context.get("sources") or {}
    candidate_evidence_ids: set[str] = set()
    for source_name, source_value in sources.items():
        for source_item in source_value.get("items") or []:
            if source_name == "evidence" and source_item.get("id"):
                candidate_evidence_ids.add(str(source_item["id"]))
            linked = source_item.get("evidence_ids")
            if isinstance(linked, list):
                candidate_evidence_ids.update(str(value) for value in linked if value)
            if source_name == "evidence_observations" and source_item.get("evidence_id"):
                candidate_evidence_ids.add(str(source_item["evidence_id"]))
    authorized_evidence_ids: set[str] = set()
    authorized_evidence_by_id: dict[str, Evidence] = {}
    evidence_authorization_status = "not_needed"
    if candidate_evidence_ids:
        try:
            with db.begin_nested():
                authorized_evidence_rows = _active_evidence_query(db, person_id).filter(
                    Evidence.id.in_(candidate_evidence_ids)
                ).all()
            authorized_evidence_by_id = {str(row.id): row for row in authorized_evidence_rows}
            authorized_evidence_ids = set(authorized_evidence_by_id)
            evidence_authorization_status = "checked"
        except SQLAlchemyError:
            # Never fall back to unscoped evidence or fail the entire care page.
            # Keep the parent care rows visible, but disclose that source links
            # could not be safely authorized for this response.
            evidence_authorization_status = "failed"
            for source_name, source_value in sources.items():
                source_items = source_value.get("items", []) if isinstance(source_value, dict) else []
                if any(
                    isinstance(item, dict)
                    and (
                        str(item.get("id") or "") in candidate_evidence_ids
                        or str(item.get("evidence_id") or "") in candidate_evidence_ids
                        or bool({str(value) for value in (item.get("evidence_ids") if isinstance(item.get("evidence_ids"), (list, tuple, set)) else []) if value} & candidate_evidence_ids)
                    )
                    for item in source_items
                ):
                    source_value.update({
                        "status": "partial",
                        "candidate_scan_complete": False,
                        "returned_history_complete": False,
                        "enrichment_status": "failed",
                        "error_code": "evidence_authorization_lookup_failed",
                        "interpretation_limit": "The care information was retrieved, but its source links could not be safely checked. Those links are not shown as verified.",
                    })
    current_items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    non_current_claims = {"blocked": 0, "unknown": 0}
    # A completed correction supersedes the corrected event in this current-care
    # projection only. The original event remains untouched in source history and
    # the Timeline. Pending/legacy corrections remain visible without replacing it.
    latest_event_corrections: dict[str, dict[str, Any]] = {}
    latest_completed_event_corrections: dict[str, dict[str, Any]] = {}
    # A correction can replace an event in the current projection only when
    # the event's person-scoped source relationship was independently checked.
    # A completed status by itself is not proof that the correction was linked.
    verified_correction_statuses = _verified_event_correction_statuses(
        (sources.get("events") or {}).get("items", [])
    )
    verified_linked_correction_ids = set(verified_correction_statuses)
    verified_completed_correction_ids = {
        correction_id for correction_id, status in verified_correction_statuses.items()
        if status == "completed"
    }
    for correction_row in (sources.get("corrections") or {}).get("items", []):
        if correction_row.get("target_type") != "care_event" or not correction_row.get("target_id"):
            continue
        target_id = str(correction_row["target_id"])
        previous = latest_event_corrections.get(target_id)
        if previous is None or str(correction_row.get("created_at") or "") >= str(previous.get("created_at") or ""):
            latest_event_corrections[target_id] = correction_row
        correction_id = str(correction_row.get("id") or "")
        # Completion is not enough: the correction must also have a verified,
        # person-scoped "corrects" relationship to this exact event.
        if _is_verified_completed_event_correction(correction_row, verified_completed_correction_ids):
            previous_completed = latest_completed_event_corrections.get(target_id)
            if previous_completed is None or str(correction_row.get("created_at") or "") >= str(previous_completed.get("created_at") or ""):
                latest_completed_event_corrections[target_id] = correction_row
    completed_corrected_event_ids = set(latest_completed_event_corrections)

    def add(source_name: str, row: dict[str, Any], kind: str, priority: int, *, require_open: bool = False) -> None:
        source_id = str(row.get("id") or "")
        if not source_id or (source_name, source_id) in seen:
            return
        raw_status = row.get("status") or row.get("lifecycle_status") or row.get("reconciliation_status") or row.get("assertion_status") or row.get("decision_status") or row.get("outcome_status") or row.get("epistemic_status")
        status = str(raw_status).strip().lower() if raw_status is not None else "status_unknown"
        closed_statuses = {"resolved", "completed", "closed", "reconciled", "withdrawn", "retracted", "superseded", "cancelled"}
        if require_open and status in closed_statuses:
            return
        if source_name == "facts" and row.get("superseded_by_fact_id"):
            return
        if source_name == "assertions":
            claim_currentness = str(row.get("dependency_currentness") or "unknown").casefold()
            if claim_currentness in {"blocked", "unknown"}:
                non_current_claims[claim_currentness] += 1
                return
            if status in {"retracted", "superseded", "withdrawn", "rejected"}:
                return

        title_fields = ("title", "topic", "question", "conflict_type", "fact_type", "field", "attribute", "subject_label", "follow_up_kind", "target_type",
                        "observation_category", "decision_text", "description", "event_type")
        description_fields = ("description", "question", "notes", "observation_content", "claim_content",
                              "availability_notes", "context", "fact_value", "asserted_value", "perspective_text",
                              "observed_value", "normalized_value", "value_text", "source_passage",
                              "ambiguity_note", "decision_text", "summary", "resolution", "decision_notes")
        title = next((str(row[k]).strip() for k in title_fields if isinstance(row.get(k), str) and row[k].strip()), kind)
        description = next((str(row[k]).strip() for k in description_fields if isinstance(row.get(k), str) and row[k].strip()), "")
        if source_name == "events" and str(row.get("event_type") or "").strip().lower() in {
            "daily_capture", "structured_daily_capture", "daily_care_entry",
        }:
            # Event descriptions are stored as a JSON envelope for provenance
            # and idempotency. Never show that internal envelope as caregiver
            # prose: project only the exact caregiver-entered note. The full
            # immutable envelope remains available in the source event history.
            try:
                capture_detail = json.loads(row.get("description") or "{}")
            except (TypeError, ValueError):
                capture_detail = {}
            if isinstance(capture_detail, dict):
                caregiver_note = capture_detail.get("notes")
                description = caregiver_note.strip() if isinstance(caregiver_note, str) else ""
        occurred_at = row.get("occurred_at") or row.get("observed_at") or row.get("effective_at") or row.get("event_time_text") or row.get("decided_at")
        recorded_at = row.get("recorded_at") or row.get("created_at") or row.get("uploaded_at") or row.get("asked_at")
        evidence_ids = row.get("evidence_ids")
        if not isinstance(evidence_ids, list):
            evidence_ids = row.get("source_ids") if isinstance(row.get("source_ids"), list) else []
        if source_name == "evidence_observations" and row.get("evidence_id"):
            evidence_ids = [str(row["evidence_id"])]
        evidence_ids = [
            str(value) for value in evidence_ids
            if value and str(value) in authorized_evidence_ids
        ]
        linked_sources = [
            authorized_evidence_by_id[evidence_id]
            for evidence_id in evidence_ids
            if evidence_id in authorized_evidence_by_id
        ]
        primary_source = linked_sources[0] if linked_sources else None
        source_label = _current_care_source_label(row, source_name, primary_source)
        origin_type = (
            row.get("source_type")
            or row.get("extraction_method")
            or (primary_source.source_type if primary_source else None)
            or "not_recorded"
        )
        epistemic_status = (
            ("reported" if source_name == "action_outcomes" else None)
            or row.get("epistemic_status")
            or row.get("epistemic_state")
            or row.get("assertion_status")
            or row.get("decision_status")
            or (primary_source.epistemic_status if primary_source else None)
            or "not_specified"
        )
        reported_at = row.get("reported_at") or (primary_source.reported_at if primary_source else None)
        claim_refs = row.get("claim_refs") or row.get("competing_claim_ids")
        if isinstance(claim_refs, str):
            try:
                claim_refs = json.loads(claim_refs)
            except (TypeError, json.JSONDecodeError):
                claim_refs = []
        if not isinstance(claim_refs, list):
            claim_refs = []
        current_items.append({
            "id": source_id,
            "kind": kind,
            "priority": priority,
            "title": title[:240],
            "description": description[:1600],
            "status": status,
            # Keep the canonical epistemic-state field alongside the legacy
            # presentation alias. Caregiver review must not upgrade a reported
            # assertion to independently verified information.
            "epistemic_state": epistemic_status,
            "epistemic_status": epistemic_status,
            "source_collection": source_name,
            "source_event_type": row.get("event_type") if source_name == "events" else None,
            "source_type": str(origin_type)[:80],
            "source_label": str(source_label)[:160] if source_label else "Source label not recorded",
            "information_status": row.get("information_status") if source_name in {"events", "corrections", "assertions"} else None,
            "dependency_currentness": row.get("dependency_currentness") if source_name == "assertions" else None,
            "dependency_blocking_claim_ids": row.get("dependency_blocking_claim_ids", []) if source_name == "assertions" else [],
            "dependency_unchecked_claim_ids": row.get("dependency_unchecked_claim_ids", []) if source_name == "assertions" else [],
            "correction_lineage_status": row.get("correction_lineage_status") if source_name in {"events", "corrections"} else None,
            "interpretation_limit": row.get("interpretation_limit") if source_name in {"events", "corrections", "assertions"} else None,
            "original_author": row.get("original_author") or (primary_source.original_author if primary_source else None),
            **_current_care_source_actors(row, primary_source),
            "original_source_reference": row.get("original_source_reference") or (primary_source.original_source_reference if primary_source else None),
            "occurred_at": occurred_at,
            "reported_at": reported_at,
            "due_at": row.get("due_at"),
            "recorded_at": recorded_at,
            "evidence_ids": evidence_ids[:50],
            "source_context": row.get("source_context") if source_name == "assertions" else None,
            "evidence_link_validation": (
                "same_care_record_evidence_reference_verified"
                if evidence_ids else "no_authorized_evidence_reference_returned"
            ),
            "claim_refs": claim_refs[:20],
            "claim_count": len(claim_refs),
            "related_record_type": ("care_decision" if source_name == "decision_outcomes" else "care_action" if source_name == "action_outcomes" else "follow_up" if source_name == "follow_up_outcomes" else None),
            "related_record_id": (row.get("decision_id") if source_name == "decision_outcomes" else row.get("action_id") if source_name == "action_outcomes" else row.get("related_record_id") if source_name == "follow_up_outcomes" else None),
            "decision_id": row.get("decision_id") if source_name == "decision_outcomes" else None,
            "decision_link_status": row.get("decision_link_status") if source_name == "decision_outcomes" else None,
            "supersedes_observation_id": row.get("supersedes_observation_id") if source_name == "evidence_observations" else None,
            "correction_rationale": row.get("correction_rationale") if source_name == "evidence_observations" else None,
            "source_span_start": row.get("source_span_start") if source_name == "evidence_observations" else None,
            "source_span_end": row.get("source_span_end") if source_name == "evidence_observations" else None,
            "source_passage": row.get("source_passage") if source_name == "evidence_observations" else None,
            "negated": row.get("negated") if source_name == "evidence_observations" else None,
            "hedge_marker": row.get("hedge_marker") if source_name == "evidence_observations" else None,
            "ambiguity_note": row.get("ambiguity_note") if source_name == "evidence_observations" else None,
            "extraction_method": row.get("extraction_method") if source_name == "evidence_observations" else None,
            "target_type": row.get("target_type") if source_name == "corrections" else None,
            "target_id": row.get("target_id") if source_name == "corrections" else None,
            "original_text": row.get("original_text") if source_name == "corrections" else None,
            "corrected_text": row.get("corrected_text") if source_name == "corrections" else None,
            "processing_status": row.get("processing_status") if source_name == "corrections" else None,
        })
        seen.add((source_name, source_id))

    # Highest priority first: unresolved disagreement, then explicit unknowns,
    # missing information and open questions. These are never auto-resolved.
    for row in (sources.get("reconciliations") or {}).get("items", []):
        add("reconciliations", row, "Reconciliation review", 0, require_open=True)
    for row in (sources.get("conflicts") or {}).get("items", []):
        add("conflicts", row, "Conflict", 0, require_open=True)
    for row in (sources.get("uncertainties") or {}).get("items", []):
        add("uncertainties", row, "Needs clarification", 1, require_open=True)
    for row in (sources.get("information_gaps") or {}).get("items", []):
        add("information_gaps", row, "Information missing", 2, require_open=True)
    for row in (sources.get("missing_information") or {}).get("items", []):
        add("missing_information", row, "Information missing", 2, require_open=True)
    for row in (sources.get("open_questions") or {}).get("items", []):
        add("open_questions", row, "Open question", 3, require_open=True)
    for row in (sources.get("follow_up_links") or {}).get("items", []):
        add("follow_up_links", row, "Follow-up", 4, require_open=True)
    for row in (sources.get("events") or {}).get("items", []):
        if str(row.get("id") or "") in completed_corrected_event_ids:
            continue
        event_type = str(row.get("event_type") or "").strip().lower()
        if event_type == "quick_daily_checkin":
            try:
                detail = json.loads(row.get("description") or "{}")
            except (TypeError, ValueError):
                detail = {}
            quick_check_in = detail.get("quick_check_in") if isinstance(detail, dict) else None
            if isinstance(quick_check_in, dict):
                # Expose caregiver-reported provenance and report time without
                # converting the report into a verified fact.
                row = {
                    **row,
                    "epistemic_status": "caregiver_reported",
                    "source_label": row.get("source_label") or "Caregiver report",
                    "reported_at": quick_check_in.get("caregiver_reported_at") or row.get("reported_at"),
                }
        needs_attention = row.get("attention_candidate") is True or row.get("follow_up_candidate") is True
        is_daily_capture = event_type in {"daily_capture", "structured_daily_capture", "daily_care_entry", "quick_daily_checkin"}
        if needs_attention:
            add("events", row, "Care event needing attention", 5, require_open=True)
        elif is_daily_capture:
            # Daily Care is a source event in the longitudinal view even when
            # no automated attention/follow-up flag was raised. It remains a
            # caregiver-recorded event, not a verified clinical fact.
            add("events", row, "Daily care entry", 6)

    def add_correction_projection(
        target_id: str,
        correction_row: dict[str, Any],
        *,
        completed: bool,
        lineage_verified: bool,
    ) -> None:
        processing_status = str(correction_row.get("processing_status") or "legacy_unverified").casefold()
        active_statuses = {"pending", "processing", "queued", "retrying", "retry_scheduled"}
        is_applied = completed and lineage_verified
        is_pending = processing_status in active_statuses and lineage_verified
        title = (
            "Corrected care report" if is_applied
            else "Correction awaiting update" if is_pending
            else "Earlier correction needs review"
        )
        if not lineage_verified:
            interpretation_limit = (
                "This correction is saved, but its link to the original report could not be verified. "
                "It has not replaced the original report."
            )
            information_status = "correction_lineage_unverified"
        elif is_pending:
            interpretation_limit = (
                "This correction is linked to the original report but has not finished processing. "
                "The original report remains available until the correction is applied."
            )
            information_status = "correction_pending"
        else:
            interpretation_limit = None
            information_status = "correction_applied" if is_applied else "correction_status_unverified"
        correction_projection = {
            **correction_row,
            "id": correction_row.get("id"),
            "title": title,
            "description": str(correction_row.get("corrected_text") or ""),
            "status": "current" if is_applied else processing_status if is_pending else "unverified",
            "epistemic_status": "caregiver_reported" if is_applied else "uncertain",
            "source_type": "caregiver_correction",
            "source_label": "Caregiver correction",
            "recorded_at": correction_row.get("created_at"),
            "target_type": "care_event",
            "target_id": target_id,
            "information_status": information_status,
            "correction_lineage_status": "checked" if lineage_verified else "unverified",
            "interpretation_limit": interpretation_limit,
        }
        add("corrections", correction_projection, title, 5)

    # Keep the last verified completed correction as current even if a newer
    # linked correction is still processing. An unlinked completed row is never
    # allowed to replace its source event or disappear from the caregiver view.
    for target_id, correction_row in latest_completed_event_corrections.items():
        correction_id = str(correction_row.get("id") or "")
        # This collection is already gated above, but keep the invariant local
        # to the projection call so future refactors cannot bypass it.
        if _is_verified_completed_event_correction(correction_row, verified_completed_correction_ids):
            add_correction_projection(target_id, correction_row, completed=True, lineage_verified=True)
    for target_id, correction_row in latest_event_corrections.items():
        correction_id = str(correction_row.get("id") or "")
        if correction_row.get("processing_status") == "completed" and correction_id in verified_completed_correction_ids:
            continue
        add_correction_projection(
            target_id,
            correction_row,
            completed=False,
            lineage_verified=correction_id in verified_linked_correction_ids,
        )

    for row in (sources.get("caregiver_observations") or {}).get("items", []):
        add("caregiver_observations", row, "Caregiver observation", 6)
    for row in (sources.get("facts") or {}).get("items", []):
        add("facts", row, "Recorded information", 7)
    # A single saved caregiver report can have both a structured-capture event
    # and a legacy daily-care wrapper. When both point to the exact same set of
    # source evidence, present one caregiver event while retaining every source
    # event ID for traceability. Different evidence sets and same-type events
    # remain separate; proximity alone never establishes duplication.
    capture_wrapper_types = {"structured_daily_capture", "daily_care_entry"}
    capture_groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for current_item in current_items:
        if current_item.get("source_collection") != "events":
            continue
        event_type = str(current_item.get("source_event_type") or "").strip().lower()
        evidence_key = tuple(sorted({
            str(value) for value in (current_item.get("evidence_ids") or []) if value
        }))
        if event_type not in capture_wrapper_types or not evidence_key:
            continue
        capture_groups.setdefault(evidence_key, []).append(current_item)

    merged_capture_item_ids: set[int] = set()
    for evidence_key, group in capture_groups.items():
        event_types = {str(item.get("source_event_type") or "").strip().lower() for item in group}
        if len(group) < 2 or not capture_wrapper_types.issubset(event_types):
            continue
        # Keep the richer original description; prefer the structured capture
        # only as a deterministic tie-breaker. No source event is deleted.
        primary = max(group, key=lambda item: (
            len(str(item.get("description") or "").strip()),
            str(item.get("source_event_type") or "").strip().lower() == "structured_daily_capture",
        ))
        generic_titles = {"structured daily capture", "daily care entry", "daily care update"}
        specific_title = next((
            str(item.get("title") or "").strip()
            for item in group
            if str(item.get("title") or "").strip().casefold() not in generic_titles
        ), None)
        primary["title"] = specific_title or "Daily care update"
        primary["source_event_type"] = "daily_capture_group"
        primary["source_record_ids"] = list(dict.fromkeys(str(item["id"]) for item in group))
        primary["evidence_ids"] = list(evidence_key)
        merged_capture_item_ids.update(id(item) for item in group if item is not primary)

    if merged_capture_item_ids:
        current_items = [item for item in current_items if id(item) not in merged_capture_item_ids]

    observation_rows = (sources.get("evidence_observations") or {}).get("items", [])
    superseded_observation_ids = {
        str(row.get("supersedes_observation_id"))
        for row in observation_rows
        if row.get("supersedes_observation_id")
    }
    # An observation extracted from a caregiver report is not a second,
    # independent care event. Keep the event as the top-level history item and
    # attach its structured extraction beneath it when the evidence link is
    # unambiguous. The observation remains separately persisted and auditable.
    event_items_by_evidence: dict[str, list[dict[str, Any]]] = {}
    for current_item in current_items:
        if current_item.get("source_collection") != "events":
            continue
        for evidence_id in current_item.get("evidence_ids") or []:
            event_items_by_evidence.setdefault(str(evidence_id), []).append(current_item)

    for row in observation_rows:
        # Current-care view shows the latest non-superseded version. Historical
        # versions remain in the immutable assessment trajectory and source endpoint.
        if str(row.get("id") or "") in superseded_observation_ids:
            continue
        evidence_id = str(row.get("evidence_id") or "")
        linked_events = event_items_by_evidence.get(evidence_id, []) if evidence_id else []
        if len(linked_events) == 1:
            linked_events[0].setdefault("derived_observations", []).append({
                "id": str(row.get("id") or ""),
                "observation_kind": row.get("observation_kind"),
                "epistemic_status": row.get("epistemic_status"),
                "subject_label": row.get("subject_label"),
                "attribute": row.get("attribute"),
                "value_text": row.get("value_text"),
                "normalized_value": row.get("normalized_value"),
                "units": row.get("units"),
                "context": row.get("context"),
                "observer_label": row.get("observer_label"),
                "observer_caregiver_id": row.get("observer_caregiver_id"),
                "observation_method": row.get("observation_method"),
                "observed_at": row.get("observed_at"),
                "reported_at": row.get("reported_at"),
                "recorded_at": row.get("recorded_at"),
                "source_span_start": row.get("source_span_start"),
                "source_span_end": row.get("source_span_end"),
                "source_passage": row.get("source_passage"),
                "negated": row.get("negated"),
                "hedge_marker": row.get("hedge_marker"),
                "ambiguity_note": row.get("ambiguity_note"),
                "extraction_method": row.get("extraction_method"),
                "extraction_version": row.get("extraction_version"),
                "supersedes_observation_id": row.get("supersedes_observation_id"),
                "correction_rationale": row.get("correction_rationale"),
            })
            continue
        add("evidence_observations", row, "Structured evidence observation", 7)
    for row in (sources.get("assertions") or {}).get("items", []):
        if row.get("assertion_kind") == "document_reviewed_observation":
            row = {
                **row,
                "epistemic_status": row.get("epistemic_status") or "caregiver_reported",
            }
        add("assertions", row, "Reported information", 8, require_open=True)
    for row in (sources.get("decisions") or {}).get("items", []):
        add("decisions", row, "Care decision", 9, require_open=True)

    # Completed outcomes remain part of the care history after an action closes,
    # but only when their parent decision resolves to this same care record.
    for row in (sources.get("decision_outcomes") or {}).get("items", []):
        if row.get("decision_link_status") != "verified_same_person":
            continue
        add("decision_outcomes", row, "Decision outcome", 10)
    for row in (sources.get("action_outcomes") or {}).get("items", []):
        add("action_outcomes", row, "Action outcome", 10)
    for row in (sources.get("follow_up_links") or {}).get("items", []):
        status = str(row.get("status") or "").strip().lower()
        if status in {"completed", "closed", "resolved"}:
            add("follow_up_outcomes", {**row, "id": row.get("id"), "status": status, "title": "Follow-up outcome", "description": row.get("notes") or row.get("follow_up_kind") or "Follow-up recorded", "related_record_id": row.get("source_id") or row.get("target_id")}, "Follow-up outcome", 10)

    # Preserve deterministic priority ordering. Within a priority, sort by the
    # time the care event happened; record time is a fallback/tie-breaker only.
    ordered = sorted(current_items, key=_current_care_projection_sort_key)

    # Attach the latest persisted evidence reviews without treating absence of a
    # review as a positive quality or freshness result.
    review_schema_available = inspect(db.connection()).has_table("evidence_review_records")
    referenced_evidence_ids = sorted({
        str(evidence_id)
        for item in ordered
        for evidence_id in (item.get("evidence_ids") or [])
        if evidence_id
    })
    latest_reviews: dict[tuple[str, str], EvidenceReviewRecord] = {}
    if review_schema_available and referenced_evidence_ids:
        review_rows = db.query(EvidenceReviewRecord).filter(
            EvidenceReviewRecord.person_id == person_id,
            EvidenceReviewRecord.evidence_id.in_(referenced_evidence_ids),
        ).order_by(EvidenceReviewRecord.created_at.desc(), EvidenceReviewRecord.id.desc()).all()
        for review in review_rows:
            latest_reviews.setdefault((str(review.evidence_id), review.review_type), review)

    for item in ordered:
        evidence_assessments = []
        for evidence_id in item.get("evidence_ids") or []:
            for review_type in ("quality", "reliability", "source_confidence", "freshness", "completeness"):
                review = latest_reviews.get((str(evidence_id), review_type))
                if review is not None:
                    evidence_assessments.append({
                        "evidence_id": str(evidence_id),
                        "review_type": review.review_type,
                        "outcome": review.outcome,
                        "rationale": review.rationale,
                        "policy_version": review.policy_version,
                        "reviewed_at": review.created_at.isoformat() if review.created_at else None,
                    })
        item["evidence_assessments"] = evidence_assessments
        item["evidence_assessment_coverage"] = (
            "persisted_reviews_available" if evidence_assessments
            else ("no_reviews_recorded" if review_schema_available else "unavailable_schema")
        )

    projection_limit = max(1, min(int(limit_per_source), 50))
    source_coverage = {
        name: {
            "status": value.get("status"),
            "dependency_review": value.get("dependency_review"),
            "returned_count": value.get("returned_count", 0),
            "candidate_count": value.get("candidate_count"),
            "has_more": value.get("has_more", False),
            "limit": value.get("limit", limit_per_source),
            "offset": value.get("offset", 0),
            "next_offset": value.get("next_offset"),
            "returned_history_complete": value.get("returned_history_complete", False),
            "error_code": value.get("error_code"),
            "enrichment_status": value.get("enrichment_status"),
            "interpretation_limit": value.get("interpretation_limit"),
            "required": SOURCE_SPECS.get(name, {}).get("required", False),
        }
        for name, value in sources.items()
    }
    five_views = build_lcr_five_views(
        items=ordered,
        source_coverage=source_coverage,
        retrieval_status=(
            "failed"
            if not any(value.get("status") in {"available", "empty"} for value in sources.values())
            and any(value.get("status") in {"failed", "partial", "unavailable_schema", "unavailable_scope"} for value in sources.values())
            else "partial"
            if context.get("failed_sources")
            or context.get("missing_required_sources")
            or context.get("missing_optional_sources")
            or evidence_authorization_status == "failed"
            or context.get("evidence_lineage", {}).get("status") in {"failed", "partial", "unavailable"}
            or context.get("evidence_lineage", {}).get("review_required") is True
            or any(non_current_claims.values())
            or any(
                isinstance(value.get("dependency_review"), dict)
                and value["dependency_review"].get("status") == "review_required"
                for value in sources.values()
            )
            else "empty" if not any(value.get("items") for value in sources.values()) else "available"
        ),
        history_coverage=context.get("history_coverage", "bounded_subset"),
        longitudinal_attribute_assessments=(
            (context.get("historical_understanding") or {}).get("longitudinal_attribute_assessments") or []
        ),
        non_current_claims=non_current_claims,
        open_loop_records=(sources.get("open_loop_records") or {}).get("items") or [],
        event_records=[
            row for row in ((sources.get("events") or {}).get("items") or [])
            if str(row.get("id") or "") not in completed_corrected_event_ids
        ],
        state_revisions=(sources.get("care_state_revisions") or {}).get("items") or [],
        change_analyses=(sources.get("change_analyses") or {}).get("items") or [],
        source_records=sources,
    )
    return {
        "person_id": person_id,
        "as_of": context.get("as_of"),
        "projection_type": "bounded_evidence_derived_current_care",
        "read_only": True,
        "history_coverage": context.get("history_coverage", "bounded_subset"),
        "schema_status": context.get("schema_status", "partial"),
        "retrieval_status": (
            "failed"
            if not any(value.get("status") in {"available", "empty"} for value in sources.values())
            and any(value.get("status") in {"failed", "partial", "unavailable_schema", "unavailable_scope"} for value in sources.values())
            else "partial"
            if context.get("failed_sources")
            or context.get("missing_required_sources")
            or context.get("missing_optional_sources")
            or evidence_authorization_status == "failed"
            or context.get("evidence_lineage", {}).get("status") in {"failed", "partial", "unavailable"}
            or context.get("evidence_lineage", {}).get("review_required") is True
            or any(non_current_claims.values())
            or any(
                isinstance(value.get("dependency_review"), dict)
                and value["dependency_review"].get("status") == "review_required"
                for value in sources.values()
            )
            else "empty" if not any(value.get("items") for value in sources.values()) else "available"
        ),
        "evidence_authorization_status": evidence_authorization_status,
        "evidence_lineage_status": context.get("evidence_lineage", {}).get("status", "not_assessed"),
        "evidence_lineage": {
            "status": context.get("evidence_lineage", {}).get("status", "not_assessed"),
            "review_required": context.get("evidence_lineage", {}).get("review_required", False),
            "scope_truncated": context.get("evidence_lineage", {}).get("scope_truncated", False),
            "groups": (context.get("evidence_lineage", {}).get("groups") or [])[:8],
            "duplicate_candidates": (context.get("evidence_lineage", {}).get("duplicate_candidates") or [])[:6],
            "interpretation_limit": context.get("evidence_lineage", {}).get("interpretation_limit"),
        },
        "non_current_claims": non_current_claims,
        "claim_currentness_status": (
            "blocked_or_unknown_claims_withheld"
            if any(non_current_claims.values()) else "checked"
        ),
        "missing_required_sources": context.get("missing_required_sources", []),
        "missing_optional_sources": context.get("missing_optional_sources", []),
        "items": ordered[:projection_limit],
        "item_count": min(len(ordered), projection_limit),
        "has_more": len(ordered) > projection_limit or any(
            bool((source or {}).get("has_more")) for source in sources.values()
        ),
        "outcomes": [
            item for item in ordered
            if item.get("source_collection") in {
                "decision_outcomes", "action_outcomes", "follow_up_outcomes",
            }
            and not (
                item.get("source_collection") == "decision_outcomes"
                and item.get("decision_link_status") != "verified_same_person"
            )
        ][:50],
        "decision_support": _caregiver_decision_support_projection(
            context.get("decision_support_projection")
            or ((context.get("historical_understanding") or {}).get("decision_support") or {})
        ),
        "longitudinal_attribute_assessments": (
            (context.get("historical_understanding") or {}).get("longitudinal_attribute_assessments") or []
        )[:12],
        "longitudinal_attribute_coverage": {
            "status": (
                "partial" if (
                    not ((context.get("historical_understanding") or {}).get("coverage") or {}).get("retrieval_scan_complete")
                    or not ((context.get("historical_understanding") or {}).get("coverage") or {}).get("retrieval_projection_complete")
                    or "longitudinal_attribute_assessments" in (
                        ((context.get("historical_understanding") or {}).get("coverage") or {}).get("truncated_sections", []) or []
                    )
                )
                else "available"
            ),
            "count": len(
                (context.get("historical_understanding") or {}).get("longitudinal_attribute_assessments") or []
            ),
            "total_count": (
                ((context.get("historical_understanding") or {}).get("coverage") or {})
                .get("projection_counts", {}).get("longitudinal_attribute_assessments")
            ),
            "has_more": "longitudinal_attribute_assessments" in (
                ((context.get("historical_understanding") or {}).get("coverage") or {})
                .get("truncated_sections", []) or []
            ),
            "limit": 12,
        },
        "person_understanding": _caregiver_person_understanding_projection(
            context.get("person_understanding")
        ),
        "caregiver_perspectives": _caregiver_shared_perspective_projection(
            ((context.get("historical_understanding") or {}).get("caregiver_perspectives") or {})
        ),
        "relationship_understanding": {
            "status": ((context.get("historical_understanding") or {}).get("relationships") or {}).get("status", "unknown"),
            "history_complete": ((context.get("historical_understanding") or {}).get("relationships") or {}).get("history_complete", False),
            "active_relationship_count": ((context.get("historical_understanding") or {}).get("relationships") or {}).get("active_relationship_count", 0),
            "active_relationships": ((context.get("historical_understanding") or {}).get("relationships") or {}).get("active_relationships", [])[:5],
            "interpretation_limit": ((context.get("historical_understanding") or {}).get("relationships") or {}).get("interpretation_limit"),
        },
        "outcomes_has_more": (
            sum(
                1 for item in ordered
                if item.get("source_collection") in {
                    "decision_outcomes", "action_outcomes", "follow_up_outcomes",
                }
            ) > 50
            or any(
                bool((sources.get(source_name) or {}).get("has_more"))
                for source_name in ("decision_outcomes", "action_outcomes", "follow_up_links")
            )
        ),
        "requested_sources": context.get("requested_sources", sorted(SOURCE_SPECS)),
        "failed_sources": sorted(
            name for name, value in sources.items()
            if value.get("status") in {"failed", "partial", "unavailable_schema", "unavailable_scope"}
        ),
        "source_coverage": source_coverage,
        "views": five_views,
        "notice": (
            "Some care claims were withheld because their source lineage is blocked or could not be checked. "
            "Review the underlying record history before relying on those claims. "
            if any(non_current_claims.values()) else ""
        ) + (
            "Some saved care information is temporarily withheld while a correction is reviewed. Its history is retained; the current view will update after review. "
            if any(
                isinstance(value.get("dependency_review"), dict)
                and value.get("dependency_review", {}).get("status") == "review_required"
                for value in sources.values()
            ) else ""
        ) + "This summary uses the care information currently available. Different reports are kept separate when they do not agree. It is not a diagnosis or medical advice.",
    }



@router.post("/observation-coverage", status_code=201)
def create_observation_coverage(payload: dict[str, Any], request: Request, db: Session = Depends(get_db)):
    """Persist an explicit observation-coverage interval under the authenticated person's identity."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "add_evidence")
    if not inspect(db.connection()).has_table("observation_coverage"):
        raise HTTPException(status_code=503, detail="Observation coverage storage is not available until schema migration completes")

    allowed = {"subject_type", "window_start", "window_end", "coverage_status", "source_evidence_ids", "rationale"}
    unknown = set(payload) - allowed
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unsupported observation-coverage fields: {sorted(unknown)}")
    try:
        validated = ObservationCoverageCreate(person_id=person_id, **payload)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc

    evidence_ids = validated.source_evidence_ids
    if len(evidence_ids) != len(set(evidence_ids)):
        raise HTTPException(status_code=422, detail="Duplicate source evidence IDs are not allowed")
    if evidence_ids:
        found = {
            str(row[0]) for row in _active_evidence_query(db, person_id).with_entities(Evidence.id).filter(
                Evidence.id.in_(evidence_ids),
            ).all()
        }
        if found != set(evidence_ids):
            raise HTTPException(status_code=422, detail="Every source evidence ID must belong to the authenticated person's care record")

    record = ObservationCoverage(
        id=str(uuid.uuid4()),
        person_id=person_id,
        subject_type=validated.subject_type,
        window_start=validated.window_start,
        window_end=validated.window_end,
        coverage_status=validated.coverage_status,
        source_evidence_ids=evidence_ids,
        rationale=validated.rationale,
        recorded_by_caregiver_id=caregiver_id,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return {
        "id": record.id,
        "person_id": record.person_id,
        "subject_type": record.subject_type,
        "window_start": _jsonable(record.window_start),
        "window_end": _jsonable(record.window_end),
        "coverage_status": record.coverage_status,
        "source_evidence_ids": list(record.source_evidence_ids or []),
        "rationale": record.rationale,
        "recorded_by_caregiver_id": record.recorded_by_caregiver_id,
        "created_at": _jsonable(record.created_at),
    }


@router.get("/observation-coverage")
def list_observation_coverage(
    request: Request,
    subject_type: str | None = None,
    limit: int = Query(default=100, ge=1, le=100),
    db: Session = Depends(get_db),
):
    """List only the authenticated person's recorded observation-coverage intervals."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    if not inspect(db.connection()).has_table("observation_coverage"):
        raise HTTPException(status_code=503, detail="Observation coverage storage is not available until schema migration completes")
    query = db.query(ObservationCoverage).filter(ObservationCoverage.person_id == person_id)
    if subject_type:
        query = query.filter(ObservationCoverage.subject_type == subject_type)
    rows = query.order_by(ObservationCoverage.window_start.desc(), ObservationCoverage.id.asc()).limit(limit + 1).all()
    return {
        "items": [
            {
                "id": row.id,
                "subject_type": row.subject_type,
                "window_start": _jsonable(row.window_start),
                "window_end": _jsonable(row.window_end),
                "coverage_status": row.coverage_status,
                "source_evidence_ids": list(row.source_evidence_ids or []),
                "rationale": row.rationale,
                "recorded_by_caregiver_id": row.recorded_by_caregiver_id,
                "created_at": _jsonable(row.created_at),
            }
            for row in rows[:limit]
        ],
        "count": min(len(rows), limit),
        "has_more": len(rows) > limit,
        "source_of_truth": "persisted_person_scoped_observation_coverage",
    }


@router.get("/observation-coverage/assessment")
def get_observation_coverage_assessment(
    request: Request,
    subject_type: str = Query(min_length=1, max_length=120),
    window_start: datetime = Query(),
    window_end: datetime = Query(),
    db: Session = Depends(get_db),
):
    """Assess recorded coverage; never infer that no event occurred during an unobserved interval."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    if not inspect(db.connection()).has_table("observation_coverage"):
        raise HTTPException(status_code=503, detail="Observation coverage storage is not available until schema migration completes")
    try:
        result = assess_observation_coverage(db, person_id, subject_type, window_start, window_end)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    result["records"] = [
        {
            "id": row.id,
            "subject_type": row.subject_type,
            "window_start": _jsonable(row.window_start),
            "window_end": _jsonable(row.window_end),
            "coverage_status": row.coverage_status,
            "source_evidence_ids": list(row.source_evidence_ids or []),
            "rationale": row.rationale,
            "recorded_by_caregiver_id": row.recorded_by_caregiver_id,
            "created_at": _jsonable(row.created_at),
        }
        for row in result["records"]
    ]
    result["window_start"] = _jsonable(result["window_start"])
    result["window_end"] = _jsonable(result["window_end"])
    result["source_of_truth"] = "persisted_person_scoped_observation_coverage"
    return result


def _situation_source_fingerprint(
    context: dict[str, Any],
    supplemental_state: dict[str, Any] | None = None,
) -> str:
    """Fingerprint every persisted input used by the assessment, excluding read clocks."""
    sources = context.get("sources") or {}
    stable_sources = {
        str(name): {
            "status": source.get("status"),
            "has_more": bool(source.get("has_more")),
            "limit": source.get("limit"),
            "items": source.get("items") or [],
        }
        for name, source in sorted(sources.items())
        if isinstance(source, dict)
    }
    material = {
        "schema_status": context.get("schema_status"),
        "missing_required_sources": sorted(context.get("missing_required_sources") or []),
        "missing_optional_sources": sorted(context.get("missing_optional_sources") or []),
        "sources": stable_sources,
        "supplemental_persisted_state": supplemental_state or {},
        "scope": "bounded_person_scoped_lcr_context_and_delta_state",
    }
    encoded = json.dumps(
        material, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _build_situation_understanding_assessment(db: Session, person_id: str, caregiver_id: str | None = None) -> dict[str, Any]:
    """Compose an explainable assessment from persisted LCR sources; never invent care facts."""
    context = build_lcr_context(db, person_id, caregiver_id=caregiver_id, limit_per_source=50)
    sources = context.get("sources") or {}

    # A bounded recent page must not hide older events that have explicit
    # evidence links. Keep the normal recent projection, then supplement it
    # with a bounded, person-scoped page of evidence-linked events so routine
    # unlinked records cannot displace a traceable care report.
    event_source = dict(sources.get("events") or {})
    event_items = list(event_source.get("items") or [])
    existing_event_ids = {
        str(item.get("id")) for item in event_items
        if isinstance(item, dict) and item.get("id")
    }
    supplemental_event_rows = []
    if event_source.get("has_more"):
        supplemental_event_rows = db.query(CareEvent).filter(
            CareEvent.person_id == person_id,
            CareEvent.evidence_ids.isnot(None),
            cast(CareEvent.evidence_ids, SQLText) != "[]",
        ).order_by(
            desc(CareEvent.occurred_at),
            desc(CareEvent.recorded_at),
            desc(CareEvent.id),
        ).limit(100).all()
    supplemental_events = [
        {
            "id": str(row.id),
            "event_type": row.event_type,
            "status": row.status,
            "occurred_at": row.occurred_at,
            "occurred_at_timezone": row.occurred_at_timezone,
            "recorded_at": row.recorded_at,
            "title": row.title,
            "description": row.description,
            "location": row.location,
            "evidence_ids": [str(value) for value in (row.evidence_ids or []) if value],
            "time_provenance": row.time_provenance,
            "location_provenance": row.location_provenance,
            "created_by_caregiver_id": row.created_by_caregiver_id,
            "significance_verdict": row.significance_verdict,
            "attention_candidate": row.attention_candidate,
            "follow_up_candidate": row.follow_up_candidate,
            "situation_id": row.situation_id,
        }
        for row in supplemental_event_rows
        if str(row.id) not in existing_event_ids
    ]
    if supplemental_events:
        event_source["items"] = [*event_items, *supplemental_events]
        event_source["count"] = max(
            int(event_source.get("count") or 0),
            len(event_source["items"]),
        )
        event_source["supplemental_evidence_linked_count"] = len(supplemental_events)
        event_source["selection_strategy"] = "recent_plus_evidence_linked_history"
        sources = {**sources, "events": event_source}
    # CareAssertion reconciliation writes source-linked conflicts to the
    # canonical contradictions table. The general LCR retrieval projection
    # also has a separate care_conflicts collection, so include these
    # assertion conflicts explicitly in the situation assessment rather than
    # silently omitting them from caregiver-facing conflict review.
    from app.models.uncertainty import Contradiction
    persisted_contradictions = db.query(Contradiction).filter(
        Contradiction.person_id == person_id,
        Contradiction.resolution_status.in_(
            ("unresolved", "reopened", "qualified", "partially_resolved")
        ),
    ).order_by(Contradiction.created_at.asc(), Contradiction.id.asc()).limit(100).all()
    conflict_source = dict(sources.get("conflicts") or {})
    conflict_items = list(conflict_source.get("items") or [])
    existing_conflict_ids = {
        str(item.get("id")) for item in conflict_items
        if isinstance(item, dict) and item.get("id")
    }
    for contradiction in persisted_contradictions:
        if str(contradiction.id) in existing_conflict_ids:
            continue
        conflict_items.append({
            "id": str(contradiction.id),
            "subject_type": contradiction.subject_type,
            "subject_id": contradiction.subject_id,
            "field": contradiction.field,
            "status": contradiction.resolution_status,
            "description": contradiction.description,
            "evidence_ids": list(contradiction.evidence_ids or []),
            "claim_refs": list(contradiction.source_assertion_ids or []),
            "source_label": "Competing saved care reports",
            "created_at": contradiction.created_at,
        })
    conflict_source["items"] = conflict_items
    conflict_source["count"] = len(conflict_items)
    sources = {**sources, "conflicts": conflict_source}
    candidate_evidence_ids: set[str] = set()
    for source_name, source_value in sources.items():
        for source_item in source_value.get("items") or []:
            if source_name == "evidence" and source_item.get("id"):
                candidate_evidence_ids.add(str(source_item["id"]))
            linked = source_item.get("evidence_ids")
            if isinstance(linked, list):
                candidate_evidence_ids.update(str(value) for value in linked if value)
            if source_name == "evidence_observations" and source_item.get("evidence_id"):
                candidate_evidence_ids.add(str(source_item["evidence_id"]))
    authorized_evidence_ids: set[str] = set()
    authorized_evidence_by_id: dict[str, Evidence] = {}
    if candidate_evidence_ids:
        authorized_evidence_rows = _active_evidence_query(db, person_id).filter(Evidence.id.in_(candidate_evidence_ids)).all()
        authorized_evidence_by_id = {
            str(row.id): row for row in authorized_evidence_rows
        }
        authorized_evidence_ids = set(authorized_evidence_by_id)
    source_domains = {
        "events": "current_state_reconstruction",
        "facts": "current_care_reality",
        "assertions": "care_context_reconstruction",
        "evidence_observations": "evidence_grounded_situation_understanding",
        "caregiver_observations": "functional_status_understanding",
        "caregiver_contexts": "caregiver_capacity_understanding",
        "caregiver_perspectives": "care_needs_understanding",
        "appointments": "care_context_awareness",
        "decision_outcomes": "longitudinal_care_understanding",
        "decisions": "situation_evolution_tracking",
        "uncertainties": "situation_confidence_assessment",
        "uncertainty_assessments": "situation_confidence_assessment",
        "information_gaps": "situation_prioritisation",
        "missing_information": "situation_prioritisation",
        "conflicts": "whole_situation_reasoning",
        "reconciliations": "cross_domain_care_reasoning",
        "provenance": "care_context_reconstruction",
        "timeline": "historical_state_reconstruction",
        "follow_up_links": "situation_reassessment",
        "open_loop_records": "open_loop_management",
    }
    evidence_ids: set[str] = set()
    domain_sources: dict[str, dict[str, Any]] = {}
    all_items: list[dict[str, Any]] = []
    for source_name, source in sources.items():
        rows = source.get("items") or []
        for row in rows:
            normalized_row = dict(row)
            # Structured observations store a single canonical evidence_id, while
            # projections expose a uniform evidence_ids list. Preserve that link
            # in every downstream LCR view instead of losing provenance at the
            # situation-understanding projection boundary.
            raw_linked_ids = row.get("evidence_ids")
            if not isinstance(raw_linked_ids, list):
                raw_linked_ids = []
            if source_name == "evidence_observations" and row.get("evidence_id"):
                raw_linked_ids = [str(row["evidence_id"])]
            normalized_row["evidence_ids"] = [
                str(value) for value in raw_linked_ids
                if value and str(value) in authorized_evidence_ids
            ]
            linked_sources = [
                authorized_evidence_by_id[evidence_id]
                for evidence_id in normalized_row["evidence_ids"]
                if evidence_id in authorized_evidence_by_id
            ]
            primary_source = linked_sources[0] if linked_sources else None
            normalized_row["source_label"] = (
                row.get("source_label")
                or row.get("author_label")
                or row.get("observer_label")
                or (primary_source.reported_by_label if primary_source else None)
                or (primary_source.original_author if primary_source else None)
                or (
                    "Caregiver report"
                    if primary_source and primary_source.evidence_kind == "caregiver_report"
                    else None
                )
            )
            normalized_row["source_type"] = (
                row.get("source_type")
                or (primary_source.source_type if primary_source else None)
                or "not_recorded"
            )
            normalized_row["epistemic_status"] = (
                row.get("epistemic_status")
                or row.get("epistemic_state")
                or (primary_source.epistemic_status if primary_source else None)
                or "not_specified"
            )
            normalized_row["reported_at"] = (
                row.get("reported_at")
                or (primary_source.reported_at if primary_source else None)
            )
            normalized_row["reported_by_caregiver_id"] = (
                row.get("reported_by_caregiver_id")
                or (primary_source.reported_by_caregiver_id if primary_source else None)
            )
            normalized_row["evidence_link_validation"] = (
                "same_care_record_evidence_reference_verified"
                if normalized_row["evidence_ids"]
                else "no_authorized_evidence_reference_returned"
            )
            all_items.append({"source": source_name, **normalized_row})
            evidence_ids.update(normalized_row["evidence_ids"])
        domain = source_domains.get(source_name)
        if domain:
            domain_sources.setdefault(domain, {"source_names": [], "record_count": 0, "source_statuses": []})
            domain_sources[domain]["source_names"].append(source_name)
            domain_sources[domain]["record_count"] += len(rows)
            domain_sources[domain]["source_statuses"].append(source.get("status", "unknown"))
    for domain, value in domain_sources.items():
        value["source_names"] = sorted(set(value["source_names"]))
        value["source_statuses"] = sorted(set(value["source_statuses"]))
        value["evidence_state"] = "supported_by_persisted_records" if value["record_count"] else "no_records_returned"
    # Link records across assessment domains only when they explicitly share a
    # persisted evidence ID. This is provenance linkage, not corroboration,
    # causation, or proof that the claims agree.
    records_by_evidence: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
    for item in all_items:
        linked_ids = item.get("evidence_ids")
        if not isinstance(linked_ids, list):
            linked_ids = [item["evidence_id"]] if item.get("source") == "evidence_observations" and item.get("evidence_id") else []
        for evidence_id in linked_ids:
            if not evidence_id:
                continue
            record_key = (str(item.get("source") or "unknown_source"), str(item.get("id") or ""))
            records_by_evidence.setdefault(str(evidence_id), {})[record_key] = item
    cross_domain_source_groups = []
    for evidence_id, linked_records in sorted(records_by_evidence.items()):
        records = list(linked_records.values())
        domains = sorted({
            source_domains.get(str(item.get("source") or ""), "unmapped_source")
            for item in records
        })
        mapped_domains = [domain for domain in domains if domain != "unmapped_source"]
        if len(records) < 2 or len(mapped_domains) < 2:
            continue
        domains = mapped_domains
        cross_domain_source_groups.append({
            "evidence_id": evidence_id,
            "domains": domains,
            "records": [
                {
                    "source": str(item.get("source") or "unknown_source"),
                    "record_id": str(item.get("id") or ""),
                    "title": str(item.get("title") or item.get("attribute") or item.get("event_type") or item.get("source") or "Care record")[:240],
                    "epistemic_status": item.get("epistemic_status") or item.get("epistemic_state") or "not_specified",
                    "event_time": item.get("occurred_at") or item.get("observed_at") or item.get("effective_at"),
                    "record_time": item.get("recorded_at") or item.get("created_at") or item.get("uploaded_at"),
                }
                for item in sorted(records, key=lambda value: (str(value.get("source") or ""), str(value.get("id") or "")))[:25]
            ],
            "record_count": len(records),
            "has_more_records": len(records) > 25,
            "link_type": "shared_source_evidence",
            "interpretation_limit": "Shared evidence establishes a provenance link only; it does not establish independent corroboration, factual agreement, temporal causation, or a clinical relationship.",
        })
    cross_domain_source_links = {
        "groups": cross_domain_source_groups[:100],
        "count": len(cross_domain_source_groups),
        "has_more": len(cross_domain_source_groups) > 100,
        "source_of_truth": "explicit_persisted_evidence_ids",
        "relationship_policy": "No relationship is inferred when records do not explicitly share a persisted evidence reference.",
    }

    open_statuses = {
        "open", "active", "pending", "unresolved", "needs_review", "not_started",
        "follow_up_pending", "waiting", "deferred", "blocked", "review_abandoned",
        "pending_closure_verification",
    }
    closed_statuses = {"resolved", "closed", "completed", "answered", "reconciled", "withdrawn", "retracted", "superseded", "cancelled", "dismissed", "not_applicable", "known"}
    attention_items = []
    uncertainty_items = []
    missing_items = []
    open_loops = []
    persisted_event_follow_up_sources = {
        str(item.get("source_id"))
        for item in all_items
        if item.get("source") == "open_loop_records"
        and item.get("source_type") == "events"
        and item.get("source_id")
        and str(item.get("status") or item.get("lifecycle_status") or "").lower() not in closed_statuses
    }
    assertion_source_items = (sources.get("assertions") or {}).get("items") or []
    reviewed_observation_ids = reviewed_baseline_observation_ids([
        item for item in assertion_source_items if isinstance(item, dict)
    ])
    baseline_items = []
    baseline_review_items = []
    open_loop_sources = {
        "conflicts": "conflict_review",
        "reconciliations": "reconciliation_review",
        "uncertainties": "clarification",
        "uncertainty_assessments": "uncertainty_review",
        "information_gaps": "missing_information",
        "missing_information": "missing_information",
        "open_questions": "unanswered_question",
        "follow_up_links": "follow_up",
        "open_loop_records": "persistent_open_loop",
    }
    for item in all_items:
        status = str(item.get("status") or item.get("lifecycle_status") or item.get("assertion_status") or "").lower()
        source = item["source"]
        assessment_context = item.get("context") if isinstance(item.get("context"), list) else []
        uncertainty_context_entry = next(
            (
                entry for entry in assessment_context
                if isinstance(entry, dict)
                and (
                    any(key in entry for key in ("limitations", "clarification_questions", "evidence_completeness"))
                    or isinstance(entry.get("analysis"), dict)
                )
            ),
            None,
        ) if source == "uncertainty_assessments" else None
        uncertainty_analysis = (
            uncertainty_context_entry.get("analysis")
            if isinstance(uncertainty_context_entry, dict) and isinstance(uncertainty_context_entry.get("analysis"), dict)
            else uncertainty_context_entry
        )
        summary_item = {
            "id": str(item.get("id") or ""),
            "source": source,
            "subject_type": item.get("subject_type"),
            "subject_id": item.get("subject_id"),
            "field": item.get("field"),
            "title": str(item.get("title") or item.get("topic") or item.get("question") or item.get("fact_type") or item.get("field") or item.get("attribute") or item.get("subject_label") or item.get("event_type") or source)[:240],
            "status": status or str(item.get("epistemic_state") or item.get("epistemic_status") or "not_recorded").lower(),
            "epistemic_status": item.get("epistemic_status") or item.get("epistemic_state") or item.get("assertion_status") or "not_specified",
            # Preserve the structured reason for an information gap. A generic
            # "missing" label loses the distinction between not provided,
            # outdated, conflicting, inaccessible and not yet assessed.
            "gap_reason": item.get("gap_reason"),
            "lifecycle_status": item.get("lifecycle_status") or item.get("status"),
            "description": item.get("description"),
            "attribute": item.get("attribute") or item.get("field"),
            "value_text": item.get("value_text") or item.get("asserted_value") or item.get("observed_value"),
            "source_passage": item.get("source_passage") or item.get("source_text"),
            "source_context": item.get("source_context") if isinstance(item.get("source_context"), dict) else None,
            "source_observation_id": item.get("id") if source == "evidence_observations" else (
                (item.get("source_context") or {}).get("source_observation_id")
                if isinstance(item.get("source_context"), dict) else None
            ),
            "source_event_id": item.get("source_event_id"),
            "evidence_ids": item.get("evidence_ids") or ([item.get("evidence_id")] if item.get("evidence_id") else []),
            "observed_at": item.get("observed_at") or item.get("occurred_at"),
            "observer_label": item.get("observer_label") or item.get("reported_by_label"),
            "negated": item.get("negated"),
            "hedge_marker": item.get("hedge_marker"),
            "ambiguity_note": item.get("ambiguity_note"),
            "extraction_method": item.get("extraction_method"),
            "expected_by": item.get("expected_by"),
            "resolution_date": item.get("resolution_date"),
            "source_label": item.get("source_label") or "Source label not recorded",
            "source_type": item.get("source_type") or "not_recorded",
            "reported_at": item.get("reported_at"),
            "reported_by_caregiver_id": item.get("reported_by_caregiver_id"),
            "evidence_link_validation": item.get("evidence_link_validation") or "no_authorized_evidence_reference_returned",
            "occurred_at": item.get("occurred_at") or item.get("observed_at") or item.get("effective_at"),
            "recorded_at": item.get("recorded_at") or item.get("created_at") or item.get("uploaded_at"),
            "evidence_ids": (
                item.get("evidence_ids") if isinstance(item.get("evidence_ids"), list)
                else [
                    str(reference.get("evidence_id"))
                    for reference in (item.get("evidence") or [])
                    if source == "open_loop_records"
                    and isinstance(reference, dict)
                    and isinstance(reference.get("evidence_id"), str)
                    and reference.get("evidence_id").strip()
                ] if source == "open_loop_records" and isinstance(item.get("evidence"), list)
                else [str(item["evidence_id"])] if source == "evidence_observations" and item.get("evidence_id")
                else []
            ),
            "version": item.get("version") if source == "open_loop_records" else None,
        }
        if source == "evidence_observations":
            summary_item["supersedes_observation_id"] = item.get("supersedes_observation_id")
            summary_item["correction_rationale"] = item.get("correction_rationale")
            summary_item["subject_label"] = item.get("subject_label")
            summary_item["attribute"] = item.get("attribute")
            summary_item["observed_value"] = item.get("normalized_value") or item.get("value_text")
            summary_item["units"] = item.get("units")
            summary_item["source_passage"] = item.get("source_passage")
            summary_item["source_span"] = {
                "start": item.get("source_span_start"),
                "end": item.get("source_span_end"),
            }
            summary_item["negated"] = item.get("negated")
            summary_item["hedge_marker"] = item.get("hedge_marker")
            summary_item["ambiguity_note"] = item.get("ambiguity_note")
            summary_item["extraction_method"] = item.get("extraction_method")
            summary_item["extraction_version"] = item.get("extraction_version")
        if source == "facts":
            # Normalize typed facts into the comparison contract and retain supersession.
            summary_item["attribute"] = item.get("fact_type")
            summary_item["observed_value"] = item.get("fact_value")
            summary_item["superseded_by_fact_id"] = item.get("superseded_by_fact_id")
        if uncertainty_analysis is not None:
            summary_item["uncertainty_analysis"] = uncertainty_analysis
        baseline_candidate = classify_baseline_candidate(source, item, status, reviewed_observation_ids)
        if baseline_candidate == "established":
            baseline_items.append({
                **summary_item,
                "baseline_basis": (
                    "caregiver_accepted_assertion"
                    if source == "assertions"
                    else "caregiver_authored_persisted_record"
                ),
                "interpretation_limit": "This is a caregiver-established description of what is usual for this person, not a medical assessment or population norm.",
            })
        elif baseline_candidate == "pending_review":
            baseline_review_items.append({
                **summary_item,
                "baseline_review_status": "caregiver_review_required",
                "review_reason": (
                    "An extracted observation cannot establish an individual baseline without caregiver review."
                    if source == "evidence_observations"
                    else "This record is marked as a possible baseline but does not yet have the required caregiver approval or authorship."
                ),
            })
        if source in {"conflicts", "reconciliations", "uncertainties", "uncertainty_assessments", "information_gaps", "missing_information", "open_questions"} and status not in closed_statuses:
            (uncertainty_items if source in {"conflicts", "reconciliations", "uncertainties", "uncertainty_assessments"} else missing_items).append(summary_item)

        # Open loops are a read-only projection of persisted unresolved items.
        # Do not infer an owner, deadline, clinical result, or completion state.
        if source in open_loop_sources and status not in closed_statuses:
            open_loops.append({
                **summary_item,
                "loop_type": str(item.get("loop_type") or open_loop_sources[source]),
                "description": str(item.get("description") or item.get("notes") or item.get("question") or item.get("topic") or "")[:1600],
                "owner": item.get("owner") or item.get("assigned_to") or item.get("owner_id") or item.get("owner_label") or item.get("owner_role"),
                "due_at": item.get("due_at") or item.get("deadline_at"),
                "recorded_status": status or "not_recorded",
                "status_confidence": "explicitly_recorded" if status in open_statuses else "unresolved_source_record_status_not_explicit",
                "uncertainty": item.get("uncertainty") if source == "open_loop_records" else None,
                "priority": item.get("priority") if source == "open_loop_records" else None,
                "priority_reasons": item.get("priority_reasons") if source == "open_loop_records" else None,
                "deferred_reason": item.get("deferred_reason") if source == "open_loop_records" else None,
                "review_at": item.get("review_at") if source == "open_loop_records" else None,
                "deadline_source": item.get("deadline_source") if source == "open_loop_records" else None,
                "consequence_of_delay": item.get("consequence_of_delay") if source == "open_loop_records" else None,
                "request_text": item.get("request_text") if source == "open_loop_records" else None,
                "verification_rule": item.get("verification_rule") if source == "open_loop_records" else None,
                "outcome_status": item.get("outcome_status") if source == "open_loop_records" else None,
                "closure_result": item.get("closure_result") if source == "open_loop_records" else None,
            })
        elif source == "events" and (item.get("attention_candidate") is True or item.get("follow_up_candidate") is True):
            attention_items.append(summary_item)
            # Once a caregiver has created a saved follow-up for this event,
            # show that saved item instead of a second, event-only copy.
            if str(item.get("id") or "") not in persisted_event_follow_up_sources:
                open_loops.append({
                    **summary_item,
                    "loop_type": "care_event_follow_up",
                    "description": str(item.get("description") or item.get("title") or "")[:1600],
                    "owner": item.get("owner") or item.get("assigned_to") or None,
                    "due_at": item.get("due_at"),
                    "recorded_status": status or "not_recorded",
                    "status_confidence": "explicit_follow_up_flag",
                })
        elif source == "follow_up_links" and status in open_statuses:
            attention_items.append(summary_item)
    # Observation coverage is distinct from event evidence: an unobserved interval
    # must never be represented as evidence that an event did not occur.
    coverage_table_available = inspect(db.connection()).has_table("observation_coverage")
    coverage_rows = []
    coverage_count = 0
    if coverage_table_available:
        coverage_count = db.query(func.count(ObservationCoverage.id)).filter(
            ObservationCoverage.person_id == person_id
        ).scalar() or 0
        coverage_rows = (
            db.query(ObservationCoverage)
            .filter(ObservationCoverage.person_id == person_id)
            .order_by(desc(ObservationCoverage.window_start), ObservationCoverage.id.asc())
            .limit(100)
            .all()
        )
    observation_coverage = {
        "items": [
            {
                "id": row.id,
                "subject_type": row.subject_type,
                "window_start": row.window_start,
                "window_end": row.window_end,
                "coverage_status": row.coverage_status,
                "source_evidence_ids": list(row.source_evidence_ids or []),
                "rationale": row.rationale,
                "recorded_at": row.created_at,
                "recorded_by_caregiver_id": row.recorded_by_caregiver_id,
                "interpretation_limit": "Observation coverage describes whether a domain was recorded as observed; it does not prove that an event did or did not occur.",
            }
            for row in coverage_rows
        ],
        "count": coverage_count,
        "has_more": coverage_count > len(coverage_rows),
        "status": "available" if coverage_table_available else "unavailable_schema",
        "source_of_truth": "persisted_person_scoped_observation_coverage",
        "absence_rule": "No coverage record means unknown, not no events.",
    }
    capability_specs = {
        "situation_understanding": ["events", "facts", "assertions", "evidence_observations", "caregiver_observations", "caregiver_contexts", "caregiver_perspectives", "decisions", "decision_outcomes", "timeline", "uncertainties", "uncertainty_assessments", "information_gaps", "conflicts"],
        "evidence_grounded_situation_understanding": ["evidence", "evidence_observations", "assertions", "provenance"],
        "current_care_reality": ["events", "facts", "assertions", "evidence_observations", "caregiver_observations", "caregiver_contexts"],
        "care_context_reconstruction": ["assertions", "evidence", "evidence_observations", "provenance", "events", "facts"],
        "whole_situation_reasoning": ["events", "facts", "assertions", "evidence_observations", "caregiver_observations", "caregiver_contexts", "appointments", "conflicts", "reconciliations"],
        "longitudinal_care_understanding": ["timeline", "events", "facts", "decisions", "decision_outcomes"],
        "cross_domain_care_reasoning": ["facts", "evidence_observations", "caregiver_observations", "caregiver_contexts", "reconciliations"],
        "care_context_awareness": ["living_record", "appointments", "caregiver_contexts", "caregiver_perspectives"],
        "functional_status_understanding": ["caregiver_observations", "facts", "assertions", "evidence_observations", "events"],
        "care_needs_understanding": ["information_gaps", "missing_information", "open_questions", "facts", "caregiver_observations"],
        "caregiver_capacity_understanding": ["caregiver_contexts", "caregiver_perspectives", "follow_up_links"],
        "dependency_understanding": ["facts", "caregiver_contexts", "caregiver_observations", "follow_up_links"],
        "environmental_context_understanding": ["caregiver_contexts", "caregiver_observations", "facts", "events"],
        "baseline_establishment": ["facts", "assertions", "evidence_observations", "caregiver_observations", "events"],
        "current_state_reconstruction": ["events", "facts", "assertions", "evidence_observations", "caregiver_observations"],
        "historical_state_reconstruction": ["timeline", "events", "decisions", "decision_outcomes", "corrections"],
        "situation_summarisation": ["events", "facts", "assertions", "evidence_observations", "decisions", "decision_outcomes", "uncertainties", "uncertainty_assessments", "conflicts"],
        "situation_prioritisation": ["conflicts", "reconciliations", "uncertainties", "information_gaps", "missing_information", "open_questions", "follow_up_links", "events"],
        "situation_reassessment": ["follow_up_links", "appointments", "information_gaps", "uncertainties", "events"],
        "situation_evolution_tracking": ["events", "facts", "decisions", "decision_outcomes", "timeline"],
        "situation_confidence_assessment": ["evidence", "evidence_observations", "provenance", "uncertainties", "uncertainty_assessments", "conflicts", "reconciliations", "assertions"],
        "situation_trajectory_reconstruction": ["timeline", "events", "facts", "decisions", "decision_outcomes", "caregiver_observations"],
    }
    capability_specs["observation_coverage_awareness"] = ["observation_coverage"]
    capabilities = {}
    for capability, source_names in capability_specs.items():
        records = sum(len((sources.get(source_name) or {}).get("items") or []) for source_name in source_names)
        unavailable = [source_name for source_name in source_names if (sources.get(source_name) or {}).get("status") == "unavailable_schema"]
        capabilities[capability] = {
            "source_names": source_names,
            "record_count": records,
            "evidence_state": "supported_by_persisted_records" if records else "insufficient_evidence",
            "unavailable_sources": unavailable,
        }
    capabilities["baseline_establishment"] = {
        "source_names": capability_specs["baseline_establishment"],
        "record_count": len(baseline_items),
        "pending_review_count": len(baseline_review_items),
        "evidence_state": "supported_by_persisted_records" if baseline_items else "awaiting_caregiver_review" if baseline_review_items else "insufficient_evidence",
        "unavailable_sources": [
            source_name for source_name in capability_specs["baseline_establishment"]
            if (sources.get(source_name) or {}).get("status") == "unavailable_schema"
        ],
        "interpretation_limit": "AI-extracted observations and unreviewed assertions cannot establish an individual baseline.",
    }
    capabilities["observation_coverage_awareness"] = {
        "source_names": ["observation_coverage"],
        "record_count": coverage_count,
        "evidence_state": "supported_by_persisted_records" if coverage_count else "insufficient_evidence",
        "unavailable_sources": [] if coverage_table_available else ["observation_coverage"],
    }
    # A source-linked chronology is not a causal explanation. Preserve event time and
    # record time separately, and leave temporal anchors unknown when not recorded.
    trajectory_sources = {
        "events", "timeline", "facts", "evidence_observations", "caregiver_observations", "caregiver_contexts",
        "caregiver_perspectives", "decisions", "decision_outcomes",
    }
    trajectory_entries = []
    for item in all_items:
        if item["source"] not in trajectory_sources:
            continue
        event_time = item.get("occurred_at") or item.get("observed_at") or item.get("effective_at")
        recorded_time = item.get("recorded_at") or item.get("created_at") or item.get("uploaded_at")
        if not event_time and not recorded_time:
            temporal_basis = "time_not_recorded"
        elif event_time:
            temporal_basis = "event_time_recorded"
        else:
            temporal_basis = "record_time_only"
        trajectory_entries.append({
            "source": item["source"],
            "domain": source_domains.get(item["source"], "unmapped_source"),
            "record_id": str(item.get("id") or ""),
            "title": str(item.get("title") or item.get("topic") or item.get("fact_type") or item.get("field") or item.get("attribute") or item.get("subject_label") or item.get("event_type") or item["source"])[:240],
            "epistemic_status": item.get("epistemic_status") or item.get("epistemic_state") or item.get("assertion_status") or "not_specified",
            "event_time": event_time,
            "recorded_at": recorded_time,
            "reported_at": item.get("reported_at"),
            "temporal_basis": temporal_basis,
            "context": item.get("context") or item.get("description") or item.get("notes"),
            "location": item.get("location"),
            "observer_label": item.get("observer_label") or item.get("reported_by_label"),
            "observation_method": item.get("observation_method"),
            "negated": item.get("negated") if item["source"] == "evidence_observations" else None,
            "hedge_marker": item.get("hedge_marker") if item["source"] == "evidence_observations" else None,
            "ambiguity_note": item.get("ambiguity_note") if item["source"] == "evidence_observations" else None,
            "evidence_ids": (item.get("evidence_ids") if isinstance(item.get("evidence_ids"), list) else [str(item["evidence_id"])] if item["source"] == "evidence_observations" and item.get("evidence_id") else []),
            "source_span": {"start": item.get("source_span_start"), "end": item.get("source_span_end")} if item["source"] == "evidence_observations" else None,
            "supersedes_observation_id": item.get("supersedes_observation_id") if item["source"] == "evidence_observations" else None,
            "correction_rationale": item.get("correction_rationale") if item["source"] == "evidence_observations" else None,
            "subject_label": item.get("subject_label") if item["source"] == "evidence_observations" else None,
            "attribute": item.get("attribute") if item["source"] == "evidence_observations" else None,
            "observed_value": (item.get("normalized_value") or item.get("value_text")) if item["source"] == "evidence_observations" else None,
            "interpretation_limit": "Source-linked chronology only; sequence does not establish causation.",
        })
    for row in coverage_rows:
        trajectory_entries.append({
            "source": "observation_coverage",
            "domain": "observation_coverage",
            "record_id": str(row.id),
            "title": f"{row.subject_type} observation coverage: {row.coverage_status}",
            "epistemic_status": "explicitly_recorded_coverage",
            "event_time": row.window_start,
            "recorded_at": row.created_at,
            "window_end": row.window_end,
            "coverage_status": row.coverage_status,
            "evidence_ids": list(row.source_evidence_ids or []),
            "temporal_basis": "explicit_observation_window",
            "interpretation_limit": "Observation coverage describes observation opportunity, not whether an event occurred or did not occur.",
        })
    trajectory_entries.sort(
        key=lambda entry: (
            str(entry.get("event_time") or entry.get("recorded_at") or ""),
            str(entry.get("recorded_at") or ""),
            entry["source"],
            entry["record_id"],
        )
    )
    # Report recency metadata without inventing a universal stale threshold. Different
    # care domains have different update cadences; timestamp presence is not freshness proof.
    source_freshness = {}
    def _recency_key(value):
        try:
            parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return (1, parsed.astimezone(timezone.utc).timestamp())
        except (TypeError, ValueError, OverflowError):
            return (0, str(value))

    for source_name, source in sources.items():
        rows = source.get("items") or []
        recorded_values = [
            (row.get("recorded_at") or row.get("created_at") or row.get("uploaded_at") or row.get("updated_at"))
            for row in rows
        ]
        recorded_values = [value for value in recorded_values if value is not None]
        event_values = [
            (row.get("occurred_at") or row.get("observed_at") or row.get("effective_at"))
            for row in rows
        ]
        event_values = [value for value in event_values if value is not None]
        source_status = source.get("status", "unknown")
        if source_status == "unavailable_schema":
            freshness_status = "unavailable"
        elif not rows:
            freshness_status = "no_records_returned"
        elif recorded_values:
            freshness_status = "record_time_available"
        else:
            freshness_status = "record_time_missing"
        source_freshness[source_name] = {
            "status": freshness_status,
            "record_count": len(rows),
            "records_with_record_time": len(recorded_values),
            "records_with_event_time": len(event_values),
            "latest_recorded_at": max(recorded_values, key=_recency_key) if recorded_values else None,
            "latest_event_at": max(event_values, key=_recency_key) if event_values else None,
            "staleness_assessment": "not_assessed_without_domain_specific_threshold",
            "interpretation_limit": "A timestamp establishes recorded time, not that the information remains current; no universal staleness interval is assumed.",
        }

    required_missing = context.get("missing_required_sources") or []
    optional_missing = context.get("missing_optional_sources") or []
    bounded_sources = sorted(
        source_name for source_name, source in sources.items() if source.get("has_more")
    )
    unlinked_record_count = sum(1 for item in all_items if not item.get("evidence_ids"))
    temporally_unanchored_count = sum(
        1 for entry in trajectory_entries
        if not entry.get("event_time") and not entry.get("recorded_at")
    )
    record_time_only_count = sum(
        1 for entry in trajectory_entries
        if not entry.get("event_time") and entry.get("recorded_at")
    )
    quality_dimensions = [
        {
            "dimension": "source_coverage",
            "status": "insufficient" if required_missing else "partial" if optional_missing or bounded_sources else "available",
            "basis": {
                "required_sources_unavailable": required_missing,
                "optional_sources_unavailable": optional_missing,
                "bounded_sources": bounded_sources,
            },
        },
        {
            "dimension": "evidence_linkage",
            "status": "unknown" if not all_items else "partial" if unlinked_record_count else "linked",
            "basis": {
                "records_examined": len(all_items),
                "records_without_explicit_evidence_link": unlinked_record_count,
                "distinct_linked_evidence_ids": len(evidence_ids),
            },
        },
        {
            "dimension": "temporal_anchoring",
            "status": "unknown" if not trajectory_entries else "partial" if temporally_unanchored_count or record_time_only_count else "event_time_anchored",
            "basis": {
                "trajectory_entries": len(trajectory_entries),
                "entries_without_any_timestamp": temporally_unanchored_count,
                "entries_with_record_time_only": record_time_only_count,
            },
        },
        {
            "dimension": "individual_baseline",
            "status": "explicitly_recorded" if baseline_items else "awaiting_caregiver_review" if baseline_review_items else "not_established",
            "basis": {
                "caregiver_established_baselines": len(baseline_items),
                "pending_caregiver_review": len(baseline_review_items),
            },
        },
        {
            "dimension": "unresolved_items",
            "status": "requires_review" if open_loops or uncertainty_items or missing_items else "no_open_items_recorded_not_proof_of_absence",
            "basis": {
                "open_loops": len(open_loops),
                "uncertainties_and_conflicts": len(uncertainty_items),
                "missing_information_items": len(missing_items),
            },
        },
    ]
    quality_blockers = []
    if required_missing:
        quality_blockers.append("required_source_unavailable")
    if optional_missing:
        quality_blockers.append("optional_source_unavailable")
    if bounded_sources:
        quality_blockers.append("source_history_bounded")
    if unlinked_record_count:
        quality_blockers.append("some_records_lack_explicit_evidence_links")
    if not baseline_items:
        quality_blockers.append("individual_baseline_not_established")
    if baseline_review_items:
        quality_blockers.append("individual_baseline_requires_caregiver_review")
    if temporally_unanchored_count:
        quality_blockers.append("trajectory_entries_without_any_timestamp")
    if record_time_only_count:
        quality_blockers.append("some_trajectory_entries_have_record_time_only")
    if not trajectory_entries:
        quality_blockers.append("no_attributable_trajectory_entries_returned")
    if open_loops or uncertainty_items or missing_items:
        quality_blockers.append("unresolved_information_requires_review")
    assessment_quality = {
        "status": "limitations_present" if quality_blockers else "source_checks_passed",
        "dimensions": quality_dimensions,
        "blocking_limitations": quality_blockers,
        "high_impact_conclusion_gate": "human_review_required",
        "assessment_use_status": "restricted_by_recorded_limitations" if quality_blockers else "bounded_source_review_only",
        "numeric_confidence": "not_provided; this deterministic scorecard is not a calibrated probability",
        "interpretation_policy": "No-records is not evidence of absence; source availability and record counts do not establish clinical truth.",
    }
    # Reuse persisted Delta Engine assessments; do not build a parallel change model.
    # Incomplete baseline or source coverage remains clarification-only.
    persisted_change_items = []
    persisted_change_history_bounded = False
    change_source_state = []
    baseline_source_state = []
    baseline_source_available = True
    baseline_source_complete = True
    baseline_ids = []
    baseline_by_id = {}
    relevant_changes = []
    inspector = inspect(db.connection())
    # The LCR context is intentionally bounded to recent rows per source. Its
    # visible page alone cannot detect a correction or insertion outside that
    # page. Use the append-only, person-scoped revision ledger as a compact
    # freshness watermark for every tracked care-state table.
    revision_tracking_state: dict[str, Any] = {"available": False}
    if inspector.has_table("care_state_revisions"):
        revision_columns = {
            column["name"] for column in inspector.get_columns("care_state_revisions")
        }
        if {"id", "person_id", "changed_at"}.issubset(revision_columns):
            revision_count, latest_changed_at, latest_revision_id = db.query(
                func.count(CareStateRevision.id),
                func.max(CareStateRevision.changed_at),
                func.max(CareStateRevision.id),
            ).filter(CareStateRevision.person_id == person_id).one()
            revision_tracking_state = {
                "available": True,
                "revision_count": int(revision_count or 0),
                "latest_changed_at": latest_changed_at,
                "latest_revision_id": latest_revision_id,
            }
        else:
            revision_tracking_state = {
                "available": False,
                "limitation": "care_state_revisions_schema_incomplete",
            }
    else:
        revision_tracking_state = {
            "available": False,
            "limitation": "care_state_revisions_table_unavailable",
        }

    change_table_available = inspector.has_table("changes")
    change_columns = {column["name"] for column in inspector.get_columns("changes")} if change_table_available else set()
    required_change_columns = {
        "id", "person_id", "is_active", "superseded_by_change_id", "created_at",
        "significance_verdict", "attention_candidate", "follow_up_candidate",
        "confirmation_status", "baseline_id", "baseline_coverage_status",
        "current_coverage_status", "evidence_ids", "subject_type", "change_type",
        "change_direction", "previous_state", "current_state", "explanation",
    }
    change_table_available = required_change_columns.issubset(change_columns)
    if change_table_available:
        active_change_rows = (
            db.query(Change)
            .filter(Change.person_id == person_id, Change.is_active.is_(True), Change.superseded_by_change_id.is_(None))
            .order_by(desc(Change.created_at), Change.id.asc())
            .limit(101)
            .all()
        )
        persisted_change_history_bounded = len(active_change_rows) > 100
        active_change_rows = active_change_rows[:100]
        # Fingerprint every active change row, not only candidates selected for
        # caregiver attention. Rejection, retirement, or a changed verdict must
        # invalidate an older situation snapshot too.
        change_source_state = [
            {
                "id": str(change.id),
                "updated_at": change.updated_at,
                "created_at": change.created_at,
                "is_active": bool(change.is_active),
                "superseded_by_change_id": change.superseded_by_change_id,
                "significance_verdict": getattr(change.significance_verdict, "value", change.significance_verdict),
                "attention_candidate": bool(change.attention_candidate),
                "follow_up_candidate": bool(change.follow_up_candidate),
                "confirmation_status": change.confirmation_status,
                "baseline_id": change.baseline_id,
                "baseline_coverage_status": change.baseline_coverage_status,
                "current_coverage_status": change.current_coverage_status,
                "evidence_ids": list(change.evidence_ids or []),
                "subject_type": change.subject_type,
                "subject_id": change.subject_id,
                "change_type": getattr(change.change_type, "value", change.change_type),
                "change_direction": getattr(change.change_direction, "value", change.change_direction),
                "previous_state": change.previous_state,
                "current_state": change.current_state,
                "explanation": change.explanation,
            }
            for change in active_change_rows
        ]
        for change in active_change_rows:
            verdict = getattr(change.significance_verdict, "value", change.significance_verdict)
            has_linked_assessment_reference = bool(getattr(change, "significance_assessment_id", None))
            if verdict not in {"meaningful_candidate", "insufficient_evidence"} and not has_linked_assessment_reference:
                continue
            if not (change.attention_candidate or change.follow_up_candidate or has_linked_assessment_reference):
                continue
            if str(change.confirmation_status or "").casefold() in {"rejected", "dismissed", "cancelled", "withdrawn", "superseded"}:
                continue
            relevant_changes.append(change)
        baseline_ids = sorted({str(change.baseline_id) for change in relevant_changes if change.baseline_id})
        baseline_by_id = {}
        baseline_table_available = inspector.has_table("baselines")
        baseline_columns = {column["name"] for column in inspector.get_columns("baselines")} if baseline_table_available else set()
        required_baseline_columns = {
            "id", "person_id", "coverage_status", "history_completeness",
            "is_stable", "is_active", "superseded_by_baseline_id",
        }
        baseline_schema_available = baseline_table_available and required_baseline_columns.issubset(baseline_columns)
        baseline_source_available = not relevant_changes or baseline_schema_available
        if baseline_ids and baseline_schema_available:
            # Select only the columns needed by the assessment. Querying the
            # mapped Baseline entity selects every mapped column and can fail
            # on older, partially migrated tables even when the required
            # comparison fields are present.
            baseline_rows = db.query(
                Baseline.id.label("id"),
                Baseline.coverage_status.label("coverage_status"),
                Baseline.history_completeness.label("history_completeness"),
                Baseline.is_stable.label("is_stable"),
                Baseline.is_active.label("is_active"),
                Baseline.superseded_by_baseline_id.label("superseded_by_baseline_id"),
            ).filter(
                Baseline.person_id == person_id,
                Baseline.id.in_(baseline_ids),
                Baseline.is_active.is_(True),
                Baseline.superseded_by_baseline_id.is_(None),
            ).all()
            baseline_by_id = {str(row.id): row for row in baseline_rows}
        baseline_source_complete = (
            baseline_source_available
            and all(change.baseline_id for change in relevant_changes)
            and len(baseline_by_id) == len(baseline_ids)
        )
        baseline_source_state = [
            {
                "id": str(row.id),
                "coverage_status": row.coverage_status,
                "history_completeness": row.history_completeness,
                "is_stable": bool(row.is_stable),
                "is_active": bool(row.is_active),
                "superseded_by_baseline_id": row.superseded_by_baseline_id,
            }
            for row in sorted(baseline_by_id.values(), key=lambda item: str(item.id))
        ]
        persisted_delta_status = (
            "insufficient" if not change_table_available
            else "partial" if persisted_change_history_bounded or not baseline_source_complete
            else "available"
        )
        quality_dimensions.append({
            "dimension": "persisted_delta_history",
            "status": persisted_delta_status,
            "basis": {
                "change_source_available": change_table_available,
                "active_changes_examined": len(change_source_state),
                "change_history_bounded": persisted_change_history_bounded,
                "baseline_source_available": baseline_source_available,
                "baseline_references_complete": baseline_source_complete,
                "referenced_baselines": len(baseline_ids),
            },
        })
        if not change_table_available:
            quality_blockers.append("persisted_change_history_unavailable")
        if persisted_change_history_bounded:
            quality_blockers.append("persisted_change_history_bounded")
        if relevant_changes and not baseline_source_complete:
            quality_blockers.append("persisted_change_baseline_incomplete")
        assessment_quality["status"] = "limitations_present" if quality_blockers else "source_checks_passed"
        assessment_quality["blocking_limitations"] = quality_blockers
        assessment_quality["assessment_use_status"] = (
            "restricted_by_recorded_limitations" if quality_blockers else "bounded_source_review_only"
        )
        source_record_ids = sorted({str(source_id) for change in relevant_changes for source_id in (change.evidence_ids or []) if source_id})
        event_by_id = {}
        assertion_by_id = {}
        observation_by_id = {}
        evidence_by_id = {}
        event_by_id = {}
        assertion_by_id = {}
        observation_by_id = {}
        evidence_by_id = {}
        if source_record_ids:
            event_by_id = {
                str(row.id): row for row in db.query(CareEvent).filter(
                    CareEvent.person_id == person_id, CareEvent.id.in_(source_record_ids)
                ).all()
            }
            assertion_by_id = {
                str(row.id): row for row in db.query(CareAssertion).filter(
                    CareAssertion.person_id == person_id, CareAssertion.id.in_(source_record_ids)
                ).all()
            }
            observation_by_id = {
                str(row.id): row for row in db.query(EvidenceObservation).filter(
                    EvidenceObservation.person_id == person_id, EvidenceObservation.id.in_(source_record_ids)
                ).all()
            }
            evidence_by_id = {
                str(row.id): row for row in _active_evidence_query(db, person_id).filter(Evidence.id.in_(source_record_ids)).all()
            }

        # Keep evidence confidence, significance and follow-up state as separate
        # persisted dimensions. Link each assessment to this exact change.
        significance_table_available = inspector.has_table("significance_assessments")
        significance_columns = {column["name"] for column in inspector.get_columns("significance_assessments")} if significance_table_available else set()
        required_significance_columns = {
            "id", "person_id", "subject_type", "subject_id", "target_type", "target_id",
            "verdict", "evidence_status", "evidence_confidence", "significance_confidence",
            "dimensions", "attention_candidate", "follow_up_candidate", "explanation",
            "is_active", "superseded_by_assessment_id",
        }
        significance_schema_available = required_significance_columns.issubset(significance_columns)
        significance_ids = sorted({
            str(getattr(change, "significance_assessment_id", ""))
            for change in active_change_rows if getattr(change, "significance_assessment_id", None)
        })
        significance_by_change_id = {}
        significance_status_by_change_id = {}
        for change in active_change_rows:
            assessment_id = str(getattr(change, "significance_assessment_id", "") or "")
            significance_status_by_change_id[str(change.id)] = (
                "not_recorded" if not assessment_id
                else "missing_or_inactive" if significance_schema_available
                else "schema_unavailable"
            )
        if significance_schema_available and significance_ids:
            significance_rows = db.query(
                SignificanceAssessment.id, SignificanceAssessment.subject_type,
                SignificanceAssessment.subject_id, SignificanceAssessment.target_type,
                SignificanceAssessment.target_id, SignificanceAssessment.verdict,
                SignificanceAssessment.evidence_status, SignificanceAssessment.evidence_confidence,
                SignificanceAssessment.significance_confidence, SignificanceAssessment.dimensions,
                SignificanceAssessment.attention_candidate, SignificanceAssessment.follow_up_candidate,
                SignificanceAssessment.explanation,
            ).filter(
                SignificanceAssessment.person_id == person_id,
                SignificanceAssessment.id.in_(significance_ids),
                SignificanceAssessment.is_active.is_(True),
                SignificanceAssessment.superseded_by_assessment_id.is_(None),
            ).all()
            assessment_by_id = {str(row.id): row for row in significance_rows}
            for change in active_change_rows:
                change_id = str(change.id)
                assessment_id = str(getattr(change, "significance_assessment_id", "") or "")
                assessment = assessment_by_id.get(assessment_id)
                if assessment is None:
                    continue
                if (
                    str(assessment.target_type or "") != "change"
                    or str(assessment.target_id or "") != change_id
                    or str(assessment.subject_type or "") != str(change.subject_type or "")
                    or str(assessment.subject_id or "") != str(change.subject_id or "")
                ):
                    significance_status_by_change_id[change_id] = "target_mismatch"
                    continue
                significance_by_change_id[change_id] = assessment
                significance_status_by_change_id[change_id] = "linked"

        # Find the latest persisted follow-up for each change, scoped to this person.
        open_loop_columns = {column["name"] for column in inspector.get_columns("open_loop_records")} if inspector.has_table("open_loop_records") else set()
        required_open_loop_columns = {"id", "person_id", "source_type", "source_id", "status", "outcome_status", "updated_at", "created_at"}
        linked_follow_up_by_change_id = {}
        if required_open_loop_columns.issubset(open_loop_columns) and active_change_rows:
            change_ids_for_follow_up = [str(change.id) for change in active_change_rows]
            ranked_follow_ups = db.query(
                OpenLoopRecord.id.label("id"),
                OpenLoopRecord.source_id.label("source_id"),
                OpenLoopRecord.status.label("status"),
                OpenLoopRecord.outcome_status.label("outcome_status"),
                OpenLoopRecord.dependency_review_required.label("dependency_review_required"),
                OpenLoopRecord.updated_at.label("updated_at"),
                func.row_number().over(
                    partition_by=OpenLoopRecord.source_id,
                    order_by=(desc(OpenLoopRecord.updated_at), desc(OpenLoopRecord.created_at), OpenLoopRecord.id.asc()),
                ).label("row_number"),
            ).filter(
                OpenLoopRecord.person_id == person_id,
                OpenLoopRecord.source_type == "persisted_change",
                OpenLoopRecord.source_id.in_(change_ids_for_follow_up),
            ).subquery()
            latest_follow_ups = db.query(
                ranked_follow_ups.c.id, ranked_follow_ups.c.source_id,
                ranked_follow_ups.c.status, ranked_follow_ups.c.outcome_status,
                ranked_follow_ups.c.updated_at,
            ).filter(ranked_follow_ups.c.row_number == 1).all()
            linked_follow_up_by_change_id = {str(row.source_id): row for row in latest_follow_ups}

        change_state_by_id = {str(row.get("id")): row for row in change_source_state}
        for change in active_change_rows:
            change_id = str(change.id)
            assessment = significance_by_change_id.get(change_id)
            linked_follow_up = linked_follow_up_by_change_id.get(change_id)
            state = change_state_by_id.get(change_id)
            if state is not None:
                state.update({
                    "significance_assessment_id": getattr(change, "significance_assessment_id", None),
                    "significance_assessment_status": significance_status_by_change_id.get(change_id, "not_recorded"),
                    "significance_verdict": getattr(getattr(assessment, "verdict", None), "value", getattr(assessment, "verdict", None)) if assessment else getattr(change.significance_verdict, "value", change.significance_verdict),
                    "attention_candidate": bool(assessment.attention_candidate) if assessment else bool(change.attention_candidate),
                    "follow_up_candidate": bool(assessment.follow_up_candidate) if assessment else bool(change.follow_up_candidate),
                    "significance_evidence_status": getattr(getattr(assessment, "evidence_status", None), "value", getattr(assessment, "evidence_status", None)) if assessment else None,
                    "significance_evidence_confidence": assessment.evidence_confidence if assessment else None,
                    "significance_confidence": assessment.significance_confidence if assessment else None,
                    "significance_dimensions": list(assessment.dimensions or []) if assessment else [],
                    "linked_follow_up_id": str(linked_follow_up.id) if linked_follow_up else None,
                    "linked_follow_up_status": str(linked_follow_up.status) if linked_follow_up else "not_recorded",
                    "linked_follow_up_outcome_status": str(linked_follow_up.outcome_status) if linked_follow_up else "not_recorded",
                    "linked_follow_up_dependency_review_required": bool(linked_follow_up.dependency_review_required) if linked_follow_up else False,
                })
        for change in relevant_changes:
            baseline = baseline_by_id.get(str(change.baseline_id)) if change.baseline_id else None
            source_refs = _change_source_refs(
                change,
                event_by_id=event_by_id,
                assertion_by_id=assertion_by_id,
                observation_by_id=observation_by_id,
                evidence_by_id=evidence_by_id,
            )
            assessment = significance_by_change_id.get(str(change.id))
            linked_follow_up = linked_follow_up_by_change_id.get(str(change.id))
            persisted_change_items.append({
                "id": str(change.id),
                "title": str(change.subject_type or "Recorded care change").replace("_", " ").capitalize(),
                "change_type": getattr(change.change_type, "value", change.change_type),
                "change_direction": getattr(change.change_direction, "value", change.change_direction),
                "significance_verdict": getattr(getattr(assessment, "verdict", None), "value", getattr(assessment, "verdict", None)) if assessment else getattr(change.significance_verdict, "value", change.significance_verdict),
                "significance_assessment_id": getattr(change, "significance_assessment_id", None),
                "significance_assessment_status": significance_status_by_change_id.get(str(change.id), "not_recorded"),
                "evidence_status": getattr(getattr(assessment, "evidence_status", None), "value", getattr(assessment, "evidence_status", None)) if assessment else "unknown",
                "evidence_confidence": assessment.evidence_confidence if assessment else None,
                "significance_confidence": assessment.significance_confidence if assessment else None,
                "assessment_dimensions": list(assessment.dimensions or []) if assessment else [],
                "attention_candidate": bool(assessment.attention_candidate) if assessment else bool(change.attention_candidate),
                "follow_up_candidate": bool(assessment.follow_up_candidate) if assessment else bool(change.follow_up_candidate),
                "action_status": str(linked_follow_up.status) if linked_follow_up else "not_recorded",
                "linked_follow_up_outcome_status": str(linked_follow_up.outcome_status) if linked_follow_up else "not_recorded",
                "linked_follow_up_dependency_review_required": bool(linked_follow_up.dependency_review_required) if linked_follow_up else False,
                "linked_follow_up_id": str(linked_follow_up.id) if linked_follow_up else None,
                "confirmation_status": change.confirmation_status,
                "previous_state": change.previous_state,
                "current_state": change.current_state,
                "explanation": change.explanation,
                "baseline_coverage_status": change.baseline_coverage_status or (baseline.coverage_status if baseline else None),
                "current_coverage_status": change.current_coverage_status,
                "baseline_is_stable": bool(baseline.is_stable) if baseline else False,
                "baseline_history_completeness": baseline.history_completeness if baseline else None,
                "expected_source_record_count": len(change.evidence_ids or []),
                "records": source_refs,
            })
    return {
        "schema_version": "situation-understanding.v1",
        "source_state_fingerprint": _situation_source_fingerprint(
            context,
            {
                "care_state_revision_tracking": revision_tracking_state,
                "change_source_available": change_table_available,
                "change_history_bounded": persisted_change_history_bounded,
                "active_changes": change_source_state,
                "referenced_baselines": baseline_source_state,
                "expected_baseline_ids": baseline_ids,
                "baseline_source_available": baseline_source_available,
                "baseline_source_complete": baseline_source_complete,
                "care_attention_policy_version": CARE_ATTENTION_POLICY_VERSION,
                "canonical_conflicts": conflict_items,
            },
        ),
        "person_id": str(person_id),
        "as_of": context.get("as_of"),
        "assessment_method": "deterministic_composition_of_persisted_lcr_sources",
        "read_only_source_of_truth": True,
        "history_coverage": context.get("history_coverage", "bounded_subset"),
        "schema_status": context.get("schema_status", "partial"),
        "missing_required_sources": required_missing,
        "missing_optional_sources": optional_missing,
        "coverage": {
            "sources_examined": len(sources),
            "sources_with_records": sum(1 for value in sources.values() if value.get("items")),
            "records_examined": len(all_items),
            "distinct_linked_evidence_ids": len(evidence_ids),
            "is_complete": (
                not required_missing
                and not optional_missing
                and not any(value.get("has_more") for value in sources.values())
                and change_table_available
                and not persisted_change_history_bounded
                and baseline_source_complete
            ),
        },
        "domains": domain_sources,
        "cross_domain_source_links": cross_domain_source_links,
        "capabilities": capabilities,
        "assessment_quality": assessment_quality,
        "freshness_assessment": {"sources": source_freshness, "policy": "Report recency metadata; do not label records stale without a domain-specific rule."},
        "current_care_reality": {
            "records": [item for item in all_items if item["source"] in {"facts", "events", "assertions", "evidence_observations", "caregiver_observations", "caregiver_contexts"}][:100],
            "notice": "Records are reported with their source status. A record or missing record is not, by itself, proof of clinical truth or absence.",
        },
        "longitudinal_context": {
            "historical_records": [item for item in all_items if item["source"] in {"timeline", "decision_outcomes", "decisions", "evidence_observations"}][:100],
            "bounded": True,
        },
        "baseline_assessment": {
            "status": "explicit_baseline_records_available" if baseline_items else "awaiting_caregiver_review" if baseline_review_items else "not_established",
            "items": baseline_items[:100],
            "count": len(baseline_items),
            "has_more": len(baseline_items) > 100,
            "pending_review_items": baseline_review_items[:100],
            "pending_review_count": len(baseline_review_items),
            "pending_review_has_more": len(baseline_review_items) > 100,
            "source_of_truth": "explicitly_marked_persisted_lcr_records",
            "limitation": "The earliest available record is not automatically the person's baseline; absence of an explicit baseline leaves baseline unknown.",
        },
        "observation_coverage": observation_coverage,
        "situation_trajectory": {
            "entries": trajectory_entries[:100],
            "count": len(trajectory_entries),
            "has_more": len(trajectory_entries) > 100,
            "ordering": "event_time_then_record_time; missing timestamps remain unanchored",
            "causal_inference": "not_performed",
            "source_of_truth": "persisted_lcr_records",
        },
        "care_attention": build_care_attention_assessment(
            records=all_items,
            open_loops=open_loops,
            uncertainties=uncertainty_items,
            missing_information=missing_items,
            baseline_items=baseline_items,
            persisted_changes=persisted_change_items,
            as_of=context.get("as_of"),
            source_coverage={
                "history_coverage": context.get("history_coverage", "bounded_subset"),
                "missing_required_sources": required_missing,
                "missing_optional_sources": optional_missing,
                "bounded_sources": bounded_sources,
                "persisted_change_source_available": change_table_available,
                "persisted_change_history_bounded": persisted_change_history_bounded,
                "persisted_baseline_source_available": baseline_source_available,
                "persisted_baseline_source_complete": baseline_source_complete,
            },
        ),
        "priorities": attention_items[:50],
        "open_loops": {
            "items": open_loops[:100],
            "count": len(open_loops),
            "has_more": len(open_loops) > 100,
            "source_of_truth": "persisted_lcr_records",
            "owner_assignment_policy": "only_explicitly_recorded",
            "deadline_policy": "only_explicitly_recorded",
            "completion_policy": "closed_only_by_persisted_closed_status",
            "notice": "Open loops are unresolved record-derived items, not invented tasks. Unknown owners, due dates, and outcomes remain unknown.",
        },
        "uncertainties_and_conflicts": uncertainty_items[:100],
        "missing_information": missing_items[:100],
        "confidence_assessment": {
            "overall": "not_calibrated",
            "basis": {
                "source_coverage": (
                    "partial"
                    if required_missing or optional_missing or not change_table_available
                    or persisted_change_history_bounded or not baseline_source_complete
                    else "available"
                ),
                "linked_evidence_ids": len(evidence_ids),
                "records_without_explicit_evidence_link": sum(1 for item in all_items if not item.get("evidence_ids")),
                "history_coverage": context.get("history_coverage", "bounded_subset"),
            },
            "limitations": ["No calibrated probability is asserted.", "Unavailable or bounded sources can omit relevant context.", "Reported claims and derived assessments are not automatically verified care facts."],
        },
        "notice": "This assessment composes existing persisted LCR sources. It does not diagnose, infer causation, or promote unreviewed claims into authoritative facts.",
    }


@router.get("/situation-understanding")
def get_situation_understanding(request: Request, db: Session = Depends(get_db)):
    """Return the latest persisted assessment for the session-scoped person."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    if not inspect(db.connection()).has_table("care_delta_runs"):
        raise HTTPException(status_code=503, detail="Care-continuity assessment storage is unavailable")
    table = _table(db, "care_delta_runs")
    row = db.execute(
        select(table).where(
            table.c.person_id == person_id,
            table.c.source == "situation_understanding_assessment",
        ).order_by(desc(table.c.created_at)).limit(1)
    ).mappings().first()
    if row is None:
        return {"person_id": person_id, "status": "not_assessed", "assessment": None}
    try:
        assessment = json.loads(row["delta_json"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=503, detail="Stored situation assessment is invalid") from exc
    # Rebuild the same bounded assessment inputs used by reassessment. A
    # fingerprint of LCR context alone misses changes to Delta Engine decisions
    # and referenced baselines, even though those records affect care attention.
    try:
        current_assessment = _build_situation_understanding_assessment(db, person_id, caregiver_id)
        current_fingerprint = current_assessment.get("source_state_fingerprint")
        stored_fingerprint = assessment.get("source_state_fingerprint") if isinstance(assessment, dict) else None
        if not stored_fingerprint:
            freshness_status = "legacy_snapshot_unfingerprinted"
        elif stored_fingerprint == current_fingerprint:
            freshness_status = "current_for_bounded_source_view"
        else:
            freshness_status = "source_changed_since_assessment"
    except Exception:
        # Freshness is a secondary check. A failure to rebuild the current
        # bounded source view must not hide the last successfully saved care
        # assessment from the caregiver. Mark it as potentially stale and let
        # the explicit reassessment endpoint retry the full computation.
        logger.exception("Situation assessment freshness check failed for session-scoped person %s", person_id)
        db.rollback()
        freshness_status = "freshness_check_unavailable"
    return {
        "person_id": person_id,
        "status": "available",
        "assessment_id": row["id"],
        "created_at": row["created_at"],
        "assessment": assessment,
        "source_freshness": {
            "status": freshness_status,
            "reassessment_recommended": freshness_status != "current_for_bounded_source_view",
            "source_of_truth": "current_person_scoped_lcr_context",
            "scope": "bounded_per_source_limit_50",
            "read_only": True,
            "limitation": (
                "The saved assessment is returned even when the latest freshness check cannot be completed. "
                "Treat it as potentially out of date and reassess before relying on it."
                if freshness_status == "freshness_check_unavailable"
                else "A matching fingerprint covers only the current bounded source view; it does not prove that all relevant sources exist or are complete."
            ),
        },
    }


@router.get("/situation-understanding/history")
def situation_understanding_history(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    """Return immutable, person-scoped assessment snapshots newest first."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    if not inspect(db.connection()).has_table("care_delta_runs"):
        raise HTTPException(status_code=503, detail="Care-continuity assessment storage is unavailable")
    table = _table(db, "care_delta_runs")
    rows = db.execute(
        select(table).where(
            table.c.person_id == person_id,
            table.c.source == "situation_understanding_assessment",
        ).order_by(desc(table.c.created_at)).limit(limit)
    ).mappings().all()
    items = []
    for row in rows:
        try:
            assessment = json.loads(row["delta_json"])
        except (TypeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=503, detail="Stored situation assessment is invalid") from exc
        items.append({
            "assessment_id": row["id"],
            "created_at": _jsonable(row["created_at"]),
            "assessment": assessment,
        })
    return {"person_id": person_id, "items": items, "count": len(items)}


@router.get("/situation-understanding/history/{assessment_id}")
def get_situation_understanding_snapshot(
    assessment_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Read one immutable snapshot only when it belongs to the session-scoped person."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    if not inspect(db.connection()).has_table("care_delta_runs"):
        raise HTTPException(status_code=503, detail="Care-continuity assessment storage is unavailable")
    table = _table(db, "care_delta_runs")
    row = db.execute(
        select(table).where(
            table.c.id == assessment_id,
            table.c.person_id == person_id,
            table.c.source == "situation_understanding_assessment",
        ).limit(1)
    ).mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Situation assessment snapshot was not found")
    try:
        assessment = json.loads(row["delta_json"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=503, detail="Stored situation assessment is invalid") from exc
    return {
        "person_id": person_id,
        "assessment_id": row["id"],
        "created_at": _jsonable(row["created_at"]),
        "assessment": assessment,
    }


@router.post("/situation-understanding/reassess")
def reassess_situation_understanding(request: Request, db: Session = Depends(get_db)):
    """Persist an evidence-derived snapshot; repeated identical assessments are deduplicated."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
    if not inspect(db.connection()).has_table("care_delta_runs"):
        raise HTTPException(status_code=503, detail="Care-continuity assessment storage is unavailable")
    table = _table(db, "care_delta_runs")
    try:
        from app.services.capture_review import backfill_structured_daily_capture_observations

        # Refresh is an explicit caregiver action. Persist the bounded
        # historical backfill before composing the new view so a later
        # assessment failure cannot discard newly linked details. The original
        # event and source record remain unchanged.
        backfill_structured_daily_capture_observations(db, person_id=person_id, limit=200)
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.exception("Structured Daily Care backfill failed for session-scoped person %s", person_id)
        raise HTTPException(status_code=503, detail="Saved care details could not be prepared for review") from exc
    assessment = _build_situation_understanding_assessment(db, person_id, caregiver_id)
    latest = db.execute(
        select(table).where(
            table.c.person_id == person_id,
            table.c.source == "situation_understanding_assessment",
        ).order_by(desc(table.c.created_at)).limit(1)
    ).mappings().first()
    if latest:
        try:
            previous_assessment = json.loads(latest.get("delta_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            previous_assessment = {}
        previous_comparison = dict(previous_assessment) if isinstance(previous_assessment, dict) else {}
        current_comparison = dict(assessment)
        # Compare semantic content, excluding the assessment clock.
        previous_comparison.pop("as_of", None)
        current_comparison.pop("as_of", None)
        # Care-attention carries its own evaluation clock. It is metadata, not
        # a source-state change; comparing it would create a new snapshot on
        # every identical reassessment and grow the audit table indefinitely.
        for comparison in (previous_comparison, current_comparison):
            care_attention = comparison.get("care_attention")
            if isinstance(care_attention, dict):
                # current_comparison is a shallow copy; replace the nested
                # mapping instead of mutating the response assessment itself.
                comparison["care_attention"] = {
                    key: value for key, value in care_attention.items()
                    if key != "as_of"
                }
        previous_records = {
            (str(item.get("source", "")), str(item.get("id", ""))): item
            for item in (previous_assessment.get("current_care_reality", {}).get("records", []) if isinstance(previous_assessment, dict) else [])
            if item.get("id")
        }
        current_records = {
            (str(item.get("source", "")), str(item.get("id", ""))): item
            for item in assessment.get("current_care_reality", {}).get("records", [])
            if item.get("id")
        }
        changes = []
        for key, current in current_records.items():
            prior = previous_records.get(key)
            if prior is None:
                changes.append({"change_type": "newly_included", "source": key[0], "record_id": key[1], "current": current, "previous": None})
            elif json.dumps(prior, sort_keys=True, default=str) != json.dumps(current, sort_keys=True, default=str):
                changes.append({"change_type": "record_updated", "source": key[0], "record_id": key[1], "current": current, "previous": prior})
        for key, prior in previous_records.items():
            if key not in current_records:
                changes.append({"change_type": "no_longer_in_current_projection", "source": key[0], "record_id": key[1], "current": None, "previous": prior})
        assessment["evolution_since_previous_assessment"] = {
            "comparison_available": True,
            "previous_assessment_id": latest["id"],
            "change_count": len(changes),
            "changes": changes[:200],
            "interpretation_limit": "Projection differences only. Removal from a bounded projection does not establish deletion or clinical improvement/deterioration.",
        }
        # Avoid a new snapshot when source content and coverage are semantically unchanged.
        previous_comparison.pop("evolution_since_previous_assessment", None)
        current_comparison.pop("evolution_since_previous_assessment", None)
        if previous_comparison == current_comparison and not changes:
            return {"person_id": person_id, "status": "unchanged", "assessment_id": latest["id"], "assessment": previous_assessment, "source_freshness": {"status": "current_for_bounded_source_view", "reassessment_recommended": False, "source_of_truth": "current_person_scoped_lcr_context", "scope": "bounded_per_source_limit_50", "read_only": True, "limitation": "A matching fingerprint covers only the current bounded source view; it does not prove that all relevant sources exist or are complete."}}
    else:
        assessment["evolution_since_previous_assessment"] = {
            "comparison_available": False,
            "previous_assessment_id": None,
            "change_count": 0,
            "changes": [],
            "interpretation_limit": "No earlier persisted assessment exists; no historical baseline is assumed.",
        }
    serialized = json.dumps(assessment, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    evidence_ids = sorted({
        str(evidence_id)
        for domain in assessment.get("current_care_reality", {}).get("records", [])
        for evidence_id in domain.get("evidence_ids", [])
        if evidence_id
    })
    now = datetime.now(timezone.utc)
    row = {
        "id": str(uuid.uuid4()),
        "person_id": person_id,
        "source": "situation_understanding_assessment",
        "event_date": now,
        "source_event_id": None,
        # This endpoint uses a reflected SQLAlchemy Table, which sees the
        # JSONList TypeDecorator's TEXT storage as plain TEXT. Serialize explicitly
        # rather than binding a Python list to a TEXT column.
        "evidence_ids": json.dumps(evidence_ids, separators=(",", ":")),
        "delta_json": serialized,
        "model_name": "deterministic-lcr-composition-v1",
        "created_by_caregiver_id": caregiver_id,
        "created_at": now,
    }
    try:
        db.execute(insert(table).values(**row))
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.exception("Situation assessment persistence failed for session-scoped person %s", person_id)
        raise HTTPException(status_code=503, detail="Situation assessment could not be persisted") from exc
    return {"person_id": person_id, "status": "created", "assessment_id": row["id"], "assessment": assessment, "source_freshness": {"status": "current_for_bounded_source_view", "reassessment_recommended": False, "source_of_truth": "current_person_scoped_lcr_context", "scope": "bounded_per_source_limit_50", "read_only": True, "limitation": "A matching fingerprint covers only the current bounded source view; it does not prove that all relevant sources exist or are complete."}}


@router.get("/summary")
def continuity_summary(request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    result = {"person_id": person_id, "sources": "existing evidence/events/changes/situations are reused",
              "resources": {}}
    # Reflect the inventory in bulk, then count in SQL. The old implementation
    # reflected every table separately and fetched every matching ID into Python,
    # causing the workspace's first care-continuity request to time out on larger
    # inventories. Keep the same keys and session-derived person scope.
    extra_resources = (
        ("open_questions", "open_questions"), ("information_gaps", "information_gaps"),
        ("changes", "changes"), ("situations", "situations"), ("events", "care_events"),
        ("evidence", "evidence"), ("temporal_contradictions", "temporal_contradictions"),
        ("uncertainty_assessments", "uncertainty_assessments"),
        ("significance_assessments", "significance_assessments"), ("delta_runs", "care_delta_runs"),
    )
    resource_to_table = dict(RESOURCES)
    resource_to_table.update(dict(extra_resources))
    table_names = list(dict.fromkeys(resource_to_table.values()))
    bind = db.get_bind()
    available_tables = set(inspect(bind).get_table_names())
    missing_tables = [name for name in table_names if name not in available_tables]
    if missing_tables:
        raise HTTPException(
            status_code=503,
            detail=f"Care-continuity schema is not ready: {missing_tables[0]}",
        )
    metadata = MetaData()
    metadata.reflect(bind=bind, only=table_names)
    for table_name in table_names:
        table = metadata.tables[table_name]
        if "person_id" not in table.c:
            raise HTTPException(
                status_code=503,
                detail=f"Care-continuity schema is not ready: {table_name}",
            )
    count_expressions = [
        select(func.count()).select_from(metadata.tables[table_name])
        .where(metadata.tables[table_name].c.person_id == person_id)
        .scalar_subquery().label(table_name)
        for table_name in table_names
    ]
    counts = dict(db.execute(select(*count_expressions)).mappings().one())
    for resource, table_name in resource_to_table.items():
        result["resources"][resource] = counts[table_name]
    return result

@router.get("/record-versions")
def list_record_versions(request: Request, limit: int = 50, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    versions = _table(db, "care_record_versions")
    records = _table(db, "living_care_records")
    query = (
        select(versions, records.c.person_id.label("person_id"))
        .join(records, versions.c.care_record_id == records.c.id)
        .where(records.c.person_id == person_id)
        .order_by(desc(versions.c.created_at))
    )
    rows = db.execute(query.limit(max(1, min(limit, 100)))).mappings().all()
    return [_jsonable(dict(row)) for row in rows]


@router.get("/record-snapshots")
def list_record_snapshots(request: Request, limit: int = 50, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    snapshots = _table(db, "care_record_snapshots")
    records = _table(db, "living_care_records")
    query = (
        select(snapshots, records.c.person_id.label("person_id"))
        .join(records, snapshots.c.care_record_id == records.c.id)
        .where(records.c.person_id == person_id)
        .order_by(desc(snapshots.c.as_of))
    )
    rows = db.execute(query.limit(max(1, min(limit, 100)))).mappings().all()
    return [_jsonable(dict(row)) for row in rows]


@router.get("/record-snapshots/as-of")
def reconstruct_record_snapshot_as_of(
    request: Request,
    as_of: datetime = Query(..., description="Return the latest saved full-record snapshot at or before this time"),
    db: Session = Depends(get_db),
):
    """Return the latest saved record-wide snapshot at or before a requested time.

    This endpoint returns only an explicitly saved snapshot. It does not fill gaps
    from current tables or claim that snapshots were captured after every write.
    """
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    as_of = as_of.replace(tzinfo=timezone.utc) if as_of.tzinfo is None else as_of.astimezone(timezone.utc)
    snapshots = _table(db, "care_record_snapshots")
    records = _table(db, "living_care_records")
    row = db.execute(
        select(snapshots)
        .join(records, snapshots.c.care_record_id == records.c.id)
        .where(
            records.c.person_id == person_id,
            snapshots.c.as_of <= as_of,
        )
        .order_by(desc(snapshots.c.as_of), desc(snapshots.c.created_at))
        .limit(1)
    ).mappings().first()
    if row is None:
        raise HTTPException(
            status_code=404,
            detail="No saved full-record snapshot exists at or before this time. This does not mean the care record was empty.",
        )

    snapshot_payload = row.get("snapshot_payload")
    if isinstance(snapshot_payload, str):
        try:
            snapshot_payload = json.loads(snapshot_payload)
        except (TypeError, json.JSONDecodeError) as exc:
            logger.exception("Saved care-record snapshot is not valid JSON")
            raise HTTPException(status_code=500, detail="Saved care history could not be read") from exc
    if not isinstance(snapshot_payload, dict):
        raise HTTPException(status_code=500, detail="Saved care history has an invalid format")

    encoded = json.dumps(snapshot_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    computed_digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    stored_digest = row.get("record_digest")
    if stored_digest and not hmac.compare_digest(str(stored_digest), computed_digest):
        logger.error("Care-record snapshot digest mismatch for snapshot %s", row.get("id"))
        raise HTTPException(status_code=500, detail="Saved care history failed its integrity check")

    tables = snapshot_payload.get("tables")
    tables = tables if isinstance(tables, dict) else {}
    return {
        "person_id": person_id,
        "care_record_id": row.get("care_record_id"),
        "snapshot_id": row.get("id"),
        "version_id": row.get("version_id"),
        "requested_as_of": as_of.isoformat(),
        "snapshot_as_of": row.get("as_of").isoformat() if row.get("as_of") else None,
        "record_digest": stored_digest,
        "integrity_status": "verified" if stored_digest else "not_available",
        "coverage_status": "saved_snapshot_only",
        "tables_captured": sorted(tables.keys()),
        "state": snapshot_payload,
        "interpretation_limit": (
            "This is the latest saved full-record snapshot at or before the requested time. "
            "It does not include changes made after that snapshot, prove the truth of saved information, "
            "or establish that every source and write path was captured."
        ),
    }


@router.get("/record-revisions")
def list_record_revisions(request: Request, limit: int = 50, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    revision_specs = (
        ("care_fact_revisions", "care_fact_id"),
        ("care_assertion_revisions", "assertion_id"),
        ("care_decision_revisions", "decision_id"),
        ("care_event_revisions", "event_id"),
        ("care_observation_revisions", "observation_id"),
        ("care_change_revisions", "change_id"),
        ("care_situation_revisions", "situation_id"),
        ("care_evidence_revisions", "evidence_id"),
    )
    inspector = inspect(db.connection())
    collected = []
    for table_name, target_column in revision_specs:
        if not inspector.has_table(table_name):
            continue
        table = _table(db, table_name)
        rows = db.execute(
            select(table).where(table.c.person_id == person_id)
            .order_by(desc(table.c.changed_at))
            .limit(max(1, min(limit, 100)))
        ).mappings().all()
        for row in rows:
            item = dict(row)
            target_id = item.pop(target_column, None)
            item["target_id"] = target_id
            item["revision_type"] = table_name
            changed_at = item.get("changed_at")
            if isinstance(changed_at, datetime):
                if changed_at.tzinfo is None:
                    changed_at = changed_at.replace(tzinfo=timezone.utc)
                sort_key = changed_at.timestamp()
            else:
                sort_key = 0
            collected.append((sort_key, item))
    collected.sort(key=lambda pair: pair[0], reverse=True)
    return [_jsonable(item) for _, item in collected[:max(1, min(limit, 100))]]


@router.post("/record-versions", status_code=201)
def create_record_version(payload: dict, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
    care_record_id = payload.get("care_record_id")
    if not care_record_id:
        raise HTTPException(status_code=422, detail="care_record_id is required")
    records = _table(db, "living_care_records")
    record = db.execute(
        select(records).where(records.c.id == care_record_id, records.c.person_id == person_id)
    ).mappings().first()
    if record is None:
        raise HTTPException(status_code=404, detail="Living Care Record was not found in this session")

    # Snapshot only canonical persisted rows belonging to the session's person.
    snapshot_tables = (
        "care_facts", "care_assertions", "care_events", "evidence", "changes", "situations",
        "care_state_revisions", "care_delta_runs", "care_delta_items", "care_decisions",
        "decision_outcomes", "care_timeline_entries", "care_follow_up_links",
        "care_review_decisions", "care_provenance_records", "care_uncertainties",
        "care_missing_information", "care_conflicts", "care_action_outcomes",
        "record_provenance", "record_provenance_links", "care_record_change_sets",
        "care_record_change_items", "care_corrections", "record_amendments",
        "record_amendment_items", "care_record_audit_log",
        "care_record_identifiers", "care_record_sections", "care_record_links", "care_record_status_history",
        "care_fact_revisions", "care_assertion_revisions", "care_decision_revisions", "care_event_revisions",
        "care_observation_revisions", "care_change_revisions", "care_situation_revisions", "care_evidence_revisions",
        "care_record_retractions", "care_record_restorations",
        "caregiver_contexts", "caregiver_perspectives", "caregiver_observations",
    )
    tables_payload = {}
    inspector = inspect(db.connection())
    for table_name in snapshot_tables:
        if not inspector.has_table(table_name):
            continue
        table = _table(db, table_name)
        if "person_id" not in table.c:
            continue
        query = select(table).where(table.c.person_id == person_id)
        if "created_at" in table.c:
            query = query.order_by(desc(table.c.created_at))
        rows = db.execute(query.limit(1000)).mappings().all()
        tables_payload[table_name] = [_jsonable(dict(row)) for row in rows]

    captured_at = datetime.now(timezone.utc)
    snapshot_payload = {"person_id": person_id, "captured_at": captured_at.isoformat(), "tables": tables_payload}
    encoded = json.dumps(snapshot_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    versions = _table(db, "care_record_versions")
    snapshots = _table(db, "care_record_snapshots")
    latest = db.execute(
        select(versions.c.version_number)
        .where(versions.c.care_record_id == care_record_id)
        .order_by(desc(versions.c.version_number))
        .limit(1)
    ).scalar_one_or_none()
    version_id = str(uuid.uuid4())
    snapshot_id = str(uuid.uuid4())
    version_number = int(latest or 0) + 1
    reason = str(payload.get("reason") or "care-continuity snapshot")[:2000]
    try:
        db.execute(insert(versions).values(
            id=version_id, care_record_id=care_record_id, version_number=version_number,
            record_digest=digest, snapshot_payload=snapshot_payload,
            created_by_caregiver_id=caregiver_id, reason=reason,
        ))
        db.execute(insert(snapshots).values(
            id=snapshot_id, care_record_id=care_record_id, version_id=version_id,
            as_of=captured_at, snapshot_payload=snapshot_payload, record_digest=digest,
            created_by_caregiver_id=caregiver_id,
        ))
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Record version could not be committed; refresh and retry") from exc
    return {"id": version_id, "care_record_id": care_record_id, "version_number": version_number,
            "snapshot_id": snapshot_id, "record_digest": digest, "captured_at": captured_at.isoformat(),
            "tables_captured": sorted(tables_payload.keys())}


def _person_scoped_rows(
    resource: str,
    person_id: str,
    request: Request,
    db: Session,
    limit: int = 100,
    offset: int = 0,
    stable_ascending: bool = False,
    field_prefix: str | None = None,
    before_recorded_at: datetime | None = None,
    before_id: str | None = None,
):
    scoped_person_id, _ = _scoped_identity(request, db)
    if str(person_id) != str(scoped_person_id):
        raise HTTPException(status_code=403, detail="This session is not authorised for that care record")
    table_name = RESOURCES.get(resource)
    if not table_name:
        raise HTTPException(status_code=404, detail="Unknown care-continuity resource")
    table = _table(db, table_name)
    if "person_id" not in table.c:
        raise HTTPException(status_code=422, detail="Resource is not person-scoped")
    query = select(table).where(table.c.person_id == scoped_person_id)
    if field_prefix is not None:
        if "field" not in table.c or not field_prefix.strip():
            raise HTTPException(status_code=422, detail="A valid assertion field prefix is required")
        query = query.where(table.c.field.startswith(field_prefix.strip(), autoescape=True))
    if (before_recorded_at is None) != (before_id is None):
        raise HTTPException(status_code=422, detail="Both assertion history cursor values are required")
    if before_recorded_at is not None:
        if before_recorded_at.tzinfo is None or before_recorded_at.utcoffset() is None:
            raise HTTPException(status_code=422, detail="Assertion history cursor must include a timezone")
        if "recorded_at" not in table.c or "id" not in table.c:
            raise HTTPException(status_code=422, detail="This resource does not support assertion history cursors")
        query = query.where(or_(
            table.c.recorded_at < before_recorded_at,
            and_(table.c.recorded_at == before_recorded_at, table.c.id < before_id),
        ))
    ordering_key = next(
        (key for key in ("recorded_at", "changed_at", "created_at", "updated_at") if key in table.c),
        None,
    )
    if ordering_key:
        query = query.order_by(
            (table.c[ordering_key].asc() if stable_ascending else desc(table.c[ordering_key])),
            (table.c.id.asc() if stable_ascending else desc(table.c.id)),
        )
    rows = db.execute(
        query.offset(max(0, offset)).limit(max(1, min(limit, 200)))
    ).mappings().all()
    return [_jsonable(dict(row)) for row in rows]


def _record_assertion_status_change_correction(
    db: Session,
    *,
    person_id: str,
    caregiver_id: str,
    assertion_id: str,
    previous_value: str,
    status: str,
    reason: str,
) -> Correction:
    """Create a mutation envelope so status changes invalidate typed dependents."""
    mutation_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    payload = {
        "mutation_id": mutation_id, "person_id": person_id,
        "caregiver_id": caregiver_id, "assertion_id": assertion_id,
        "status": status, "reason": reason, "recorded_at": now.isoformat(),
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    mutation = Correction(
        id=mutation_id, person_id=person_id, target_type="care_assertion",
        target_id=assertion_id, original_text=str(previous_value or ""),
        corrected_text="", reason=f"Assertion {status}: {reason}",
        caregiver_id=caregiver_id,
        idempotency_key=f"assertion-status:{assertion_id}:{status}:{mutation_id}",
        request_sha256=digest, processing_status="completed",
        processing_attempts=1, processed_at=now,
    )
    db.add(mutation)
    db.flush()
    return mutation


def _require_assertion_transition_applied(result, *, transition: str) -> None:
    """Reject stale conditional writes before appending history or reporting success."""
    if getattr(result, "rowcount", None) != 1:
        raise HTTPException(
            status_code=409,
            detail=f"This care detail changed while it was being reviewed. Refresh before {transition}.",
        )


@router.patch("/assertions/{assertion_id}/status")
def review_assertion_status(assertion_id: str, payload: dict[str, Any], request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
    defer_document_review_commit = bool(db.info.get("defer_document_review_commit"))
    assertions = _table(db, "care_assertions")
    row = db.execute(select(assertions).where(
        assertions.c.id == assertion_id,
        assertions.c.person_id == person_id,
    ).with_for_update()).mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Assertion not found")
    previous = _jsonable(dict(row))
    requested_status = str(payload.get("assertion_status") or "").strip()
    expected_status = payload.get("expected_assertion_status")
    if expected_status is not None and str(expected_status).strip() != str(previous.get("assertion_status") or ""):
        raise HTTPException(
            status_code=409,
            detail="This care detail changed after it was displayed. Refresh the latest version before reviewing it.",
        )
    expected_value = payload.get("expected_asserted_value")
    if expected_value is not None and str(expected_value) != str(previous.get("asserted_value") or ""):
        raise HTTPException(
            status_code=409,
            detail="The wording changed after it was displayed. Refresh the latest version before reviewing it.",
        )
    if "expected_review_after_days" in payload:
        expected_window = payload.get("expected_review_after_days")
        actual_window = previous.get("review_after_days")
        if expected_window is not None:
            try:
                expected_window = int(expected_window)
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail="The displayed review interval is invalid")
        if expected_window != actual_window:
            raise HTTPException(
                status_code=409,
                detail="The review interval changed after it was displayed. Refresh the latest version before reviewing it.",
            )

    # Withdrawal is a caregiver-authored lifecycle transition, not deletion.
    # It is deliberately separate from acceptance: only an already accepted
    # assertion can be withdrawn, and the caller must identify the exact state
    # they reviewed. The prior payload and reason are retained in the append-only
    # assertion revision ledger before the current projection is reconciled.
    if requested_status == "withdrawn":
        expected_status = str(payload.get("expected_assertion_status") or "").strip()
        reason = str(payload.get("reason") or "").strip()
        if expected_status != previous.get("assertion_status"):
            raise HTTPException(status_code=409, detail="This care detail changed after it was displayed. Review the latest version before withdrawing it")
        source_context = previous.get("source_context") if isinstance(previous.get("source_context"), dict) else {}
        is_person_voice = source_context.get("kind") == "persons_voice"
        if previous.get("assertion_status") not in ({"accepted", "caregiver_reviewed", "reported", "review_required"} if is_person_voice else {"accepted", "caregiver_reviewed"}):
            raise HTTPException(status_code=409, detail="Only an eligible care detail can be withdrawn")
        if len(reason) < 8 or len(reason) > 1000:
            raise HTTPException(status_code=422, detail="Add a withdrawal reason between 8 and 1,000 characters")
        try:
            connection = db.connection()
            if not inspect(connection).has_table("care_assertion_revisions"):
                raise HTTPException(status_code=503, detail="Care-record history is unavailable; this detail was not withdrawn")
            revisions = _table(db, "care_assertion_revisions")
            latest = db.execute(select(func.max(revisions.c.revision_number)).where(
                revisions.c.person_id == person_id,
                revisions.c.assertion_id == assertion_id,
            )).scalar()
            current = dict(previous)
            current["assertion_status"] = "withdrawn"
            current["updated_by_caregiver_id"] = caregiver_id
            values = {"assertion_status": "withdrawn"}
            if "updated_by_caregiver_id" in assertions.c:
                values["updated_by_caregiver_id"] = caregiver_id
            if "updated_at" in assertions.c:
                values["updated_at"] = datetime.now(timezone.utc)
            changed = db.execute(update(assertions).where(
                assertions.c.id == assertion_id,
                assertions.c.person_id == person_id,
                assertions.c.assertion_status == expected_status,
            ).values(**values))
            _require_assertion_transition_applied(changed, transition="withdrawing it")
            db.execute(insert(revisions).values(
                id=str(uuid.uuid4()),
                person_id=person_id,
                assertion_id=assertion_id,
                revision_number=int(latest or 0) + 1,
                previous_payload=previous,
                current_payload=current,
                revision_reason="Caregiver withdrew this care detail: " + reason,
                changed_by_caregiver_id=caregiver_id,
                changed_at=datetime.now(timezone.utc),
            ))
            mutation = _record_assertion_status_change_correction(
                db, person_id=person_id, caregiver_id=caregiver_id,
                assertion_id=assertion_id, previous_value=previous.get("asserted_value"),
                status="withdrawn", reason=reason,
            )
            execution = execute_care_continuity_reconciliation(
                db,
                person_id,
                workflow="care_assertion_review",
                source_caregiver_id=caregiver_id,
                correction_id=mutation.id,
                source_assertion_id=assertion_id,
                source_evidence_ids=previous.get("evidence_ids") or [],
            )
            db.commit()
            execution["stages"]["transaction"] = "committed"
            if execution.get("lifecycle_status") == "completed_in_caller_transaction":
                execution["stages"]["reconciliation"] = "committed"
            updated = db.execute(select(assertions).where(
                assertions.c.id == assertion_id,
                assertions.c.person_id == person_id,
            )).mappings().one()
            response = _jsonable(dict(updated))
            response["change_intelligence_status"] = (
                "degraded" if execution.get("lifecycle_status") == "degraded_in_caller_transaction" else "available"
            )
            response["care_continuity_execution"] = execution
            response["withdrawal_reason"] = reason
            return response
        except HTTPException:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            logger.exception("Care assertion withdrawal could not be persisted")
            raise HTTPException(status_code=503, detail="Care detail could not be withdrawn; the saved record was not changed") from exc

    if requested_status == "superseded":
        expected = str(payload.get("expected_assertion_status") or "").strip()
        reason = str(payload.get("reason") or "").strip()
        if expected != previous.get("assertion_status"):
            raise HTTPException(status_code=409, detail="This care detail changed after it was displayed. Review the latest version before superseding it")
        if previous.get("assertion_status") not in {"reported", "review_required", "accepted", "caregiver_reviewed"}:
            raise HTTPException(status_code=409, detail="Only a live medication report can be superseded")
        if len(reason) < 8 or len(reason) > 1000:
            raise HTTPException(status_code=422, detail="Add a reason between 8 and 1,000 characters")
        if not inspect(db.connection()).has_table("care_assertion_revisions"):
            raise HTTPException(status_code=503, detail="Care-record history is unavailable; this detail was not superseded")
        try:
            revisions = _table(db, "care_assertion_revisions")
            latest = db.execute(select(func.max(revisions.c.revision_number)).where(
                revisions.c.person_id == person_id,
                revisions.c.assertion_id == assertion_id,
            )).scalar()
            current_payload = dict(previous)
            current_payload["assertion_status"] = "superseded"
            current_payload["updated_by_caregiver_id"] = caregiver_id
            values = {"assertion_status": "superseded"}
            if "updated_by_caregiver_id" in assertions.c:
                values["updated_by_caregiver_id"] = caregiver_id
            if "updated_at" in assertions.c:
                values["updated_at"] = datetime.now(timezone.utc)
            changed = db.execute(update(assertions).where(
                assertions.c.id == assertion_id,
                assertions.c.person_id == person_id,
                assertions.c.assertion_status == expected,
            ).values(**values))
            if changed.rowcount != 1:
                raise HTTPException(status_code=409, detail="This care detail changed while it was being reviewed")
            db.execute(insert(revisions).values(
                id=str(uuid.uuid4()),
                person_id=person_id,
                assertion_id=assertion_id,
                revision_number=int(latest or 0) + 1,
                previous_payload=previous,
                current_payload=current_payload,
                revision_reason="Medication change review superseded this earlier report: " + reason,
                changed_by_caregiver_id=caregiver_id,
                changed_at=datetime.now(timezone.utc),
            ))
            if defer_document_review_commit:
                updated = db.execute(select(assertions).where(
                    assertions.c.id == assertion_id,
                    assertions.c.person_id == person_id,
                )).mappings().one()
                response = _jsonable(dict(updated))
                response["change_intelligence_status"] = "deferred"
                return response
            mutation = _record_assertion_status_change_correction(
                db, person_id=person_id, caregiver_id=caregiver_id,
                assertion_id=assertion_id, previous_value=previous.get("asserted_value"),
                status="superseded", reason=reason,
            )
            execution = execute_care_continuity_reconciliation(
                db,
                person_id,
                workflow="care_assertion_superseded",
                source_caregiver_id=caregiver_id,
                correction_id=mutation.id,
                source_assertion_id=assertion_id,
                source_evidence_ids=previous.get("evidence_ids") or [],
            )
            db.commit()
            execution["stages"]["transaction"] = "committed"
            if execution.get("lifecycle_status") == "completed_in_caller_transaction":
                execution["stages"]["reconciliation"] = "committed"
            updated = db.execute(select(assertions).where(
                assertions.c.id == assertion_id,
                assertions.c.person_id == person_id,
            )).mappings().one()
            response = _jsonable(dict(updated))
            response["change_intelligence_status"] = (
                "degraded" if execution.get("lifecycle_status") == "degraded_in_caller_transaction" else "available"
            )
            response["care_continuity_execution"] = execution
            return response
        except HTTPException:
            if not defer_document_review_commit:
                db.rollback()
            raise
        except Exception as exc:
            if not defer_document_review_commit:
                db.rollback()
            logger.exception("Assertion supersession could not be persisted")
            raise HTTPException(status_code=503, detail="Care detail could not be superseded") from exc

    source_context = previous.get("source_context") if isinstance(previous.get("source_context"), dict) else {}
    if source_context.get("source_kind") == "ai_interpretation":
        raise HTTPException(
            status_code=422,
            detail="An AI interpretation cannot be accepted as the person's expression or a verified care fact. Create a separately attributed caregiver or person statement if confirmed.",
        )
    if requested_status != "accepted":
        raise HTTPException(status_code=422, detail="This workflow only records an explicit caregiver review as accepted or withdrawn")
    if previous.get("assertion_status") in {"rejected", "retracted", "superseded", "withdrawn"}:
        raise HTTPException(status_code=409, detail="Rejected, retracted, superseded or withdrawn assertions cannot be accepted; preserve them and create a new assertion")
    review_days = payload.get("review_after_days", previous.get("review_after_days"))
    if review_days is not None:
        try:
            review_days = int(review_days)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="review_after_days must be a positive integer") from exc
        if review_days < 1 or review_days > 3650:
            raise HTTPException(status_code=422, detail="review_after_days must be between 1 and 3650")
    if previous.get("assertion_kind") == "current_state" and review_days is None:
        raise HTTPException(status_code=422, detail="Current-state assertions require a caregiver-selected review window")
    if previous.get("assertion_status") == "accepted" and previous.get("review_after_days") == review_days and not payload.get("force_review"):
        return previous
    if not inspect(db.connection()).has_table("care_assertion_revisions"):
        raise HTTPException(
            status_code=503,
            detail="Care-record history is unavailable; this detail was not accepted.",
        )

    source_context = previous.get("source_context") or {}
    if isinstance(source_context, dict) and source_context.get("baseline_update") is True:
        if "is_baseline" not in assertions.c:
            raise HTTPException(status_code=503, detail="Individual care baseline storage is unavailable; this detail was not accepted")
        if db.get_bind().dialect.name == "postgresql":
            lock_key = f"care-baseline:{person_id}:{previous.get('subject_type')}:{previous.get('subject_id')}:{previous.get('field')}:{caregiver_id}"
            db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                {"lock_key": lock_key},
            )
        earlier_baselines = db.execute(select(assertions).where(
            assertions.c.person_id == person_id,
            assertions.c.subject_type == previous.get("subject_type"),
            assertions.c.subject_id == previous.get("subject_id"),
            assertions.c.field == previous.get("field"),
            assertions.c.created_by_caregiver_id == caregiver_id,
            assertions.c.is_baseline.is_(True),
            assertions.c.assertion_status.in_(("accepted", "caregiver_reviewed")),
            assertions.c.id != assertion_id,
        ).with_for_update()).mappings().all()
        revisions = _table(db, "care_assertion_revisions")
        for earlier in earlier_baselines:
            before = _jsonable(dict(earlier))
            after = dict(before)
            after["assertion_status"] = "superseded"
            after["updated_by_caregiver_id"] = caregiver_id
            values = {"assertion_status": "superseded"}
            if "updated_by_caregiver_id" in assertions.c:
                values["updated_by_caregiver_id"] = caregiver_id
            if "updated_at" in assertions.c:
                values["updated_at"] = datetime.now(timezone.utc)
            db.execute(update(assertions).where(
                assertions.c.id == earlier["id"],
                assertions.c.person_id == person_id,
            ).values(**values))
            latest_previous_revision = db.execute(select(func.max(revisions.c.revision_number)).where(
                revisions.c.person_id == person_id,
                revisions.c.assertion_id == earlier["id"],
            )).scalar()
            db.execute(insert(revisions).values(
                id=str(uuid.uuid4()),
                person_id=person_id,
                assertion_id=earlier["id"],
                revision_number=int(latest_previous_revision or 0) + 1,
                previous_payload=before,
                current_payload=after,
                revision_reason="Caregiver confirmed a newer starting point; the earlier starting point remains in care history",
                changed_by_caregiver_id=caregiver_id,
                changed_at=datetime.now(timezone.utc),
            ))

    current = dict(previous)
    current["assertion_status"] = "accepted"
    current["review_after_days"] = review_days
    current["updated_by_caregiver_id"] = caregiver_id
    try:
        values = {"assertion_status": "accepted", "review_after_days": review_days}
        if "updated_by_caregiver_id" in assertions.c:
            values["updated_by_caregiver_id"] = caregiver_id
        if "updated_at" in assertions.c:
            values["updated_at"] = datetime.now(timezone.utc)
        db.execute(update(assertions).where(
            assertions.c.id == assertion_id,
            assertions.c.person_id == person_id,
        ).values(**values))
        revisions = _table(db, "care_assertion_revisions")
        latest = db.execute(select(func.max(revisions.c.revision_number)).where(
            revisions.c.person_id == person_id,
            revisions.c.assertion_id == assertion_id,
        )).scalar()
        db.execute(insert(revisions).values(
            id=str(uuid.uuid4()),
            person_id=person_id,
            assertion_id=assertion_id,
            revision_number=int(latest or 0) + 1,
            previous_payload=previous,
            current_payload=current,
            revision_reason="Caregiver explicitly reviewed the source-attributed assertion",
            changed_by_caregiver_id=caregiver_id,
            changed_at=datetime.now(timezone.utc),
        ))
        if defer_document_review_commit:
            updated = db.execute(select(assertions).where(
                assertions.c.id == assertion_id,
                assertions.c.person_id == person_id,
            )).mappings().one()
            response = _jsonable(dict(updated))
            response["change_intelligence_status"] = "deferred"
            return response

        execution = execute_care_continuity_reconciliation(
            db,
            person_id,
            workflow="care_assertion_review",
            source_assertion_id=assertion_id,
            source_evidence_ids=previous.get("evidence_ids") or [],
        )
        db.commit()
        execution["stages"]["transaction"] = "committed"
        if execution.get("lifecycle_status") == "completed_in_caller_transaction":
            execution["stages"]["reconciliation"] = "committed"
        updated = db.execute(select(assertions).where(
            assertions.c.id == assertion_id,
            assertions.c.person_id == person_id,
        )).mappings().one()
        response = _jsonable(dict(updated))
        response["change_intelligence_status"] = (
            "degraded" if execution.get("lifecycle_status") == "degraded_in_caller_transaction" else "available"
        )
        response["care_continuity_execution"] = execution
        return response
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        logger.exception("Assertion review could not be persisted")
        raise HTTPException(status_code=503, detail="Assertion review could not be persisted") from exc


@router.get("/dependency-reassessments")
def list_current_dependency_reassessments(
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    status: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    """List the current append-only state of correction-dependent consumers."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_responsibilities")
    if status is not None and status not in {
        "pending", "in_progress", "completed", "review_required", "failed",
        "no_longer_applicable", "reviewed_current", "reviewed_rejected", "reviewed_corrected",
    }:
        raise HTTPException(status_code=422, detail="Unknown reassessment status.")
    superseded_ids = select(CareDependencyReassessment.supersedes_id).where(
        CareDependencyReassessment.person_id == person_id,
        CareDependencyReassessment.supersedes_id.is_not(None),
    )
    query = db.query(CareDependencyReassessment).filter(
        CareDependencyReassessment.person_id == person_id,
        ~CareDependencyReassessment.id.in_(superseded_ids),
    )
    if status:
        query = query.filter(CareDependencyReassessment.outcome_status == status)
    total = query.count()
    rows = query.order_by(
        CareDependencyReassessment.created_at.desc(),
        CareDependencyReassessment.id.asc(),
    ).offset(offset).limit(limit).all()
    return {
        "person_id": person_id,
        "projection_type": "current_dependency_reassessment_work",
        "read_only": True,
        "items": [
            {
                "id": row.id,
                "correction_id": row.correction_id,
                "changed_record_type": row.changed_record_type,
                "changed_record_id": row.changed_record_id,
                "dependent_type": row.dependent_type,
                "dependent_id": row.dependent_id,
                "system_reconciliation_required": (
                    row.dependent_type == "__all_consumers__" or str(row.dependent_id) == "*"
                ),
                "consumer_kind": row.consumer_kind,
                "dependency_path": row.dependency_path or [],
                "prerequisite_revision_vector": row.prerequisite_revision_vector or [],
                "status": row.outcome_status,
                "status_semantics": (
                    "reviewed_dependency_outcome"
                    if row.outcome_status in {"reviewed_current", "reviewed_rejected", "reviewed_corrected"}
                    else "reassessment_workflow_state_only"
                ),
                "review_rationale": row.review_rationale,
                "reason_code": row.reason_code,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "supersedes_id": row.supersedes_id,
            }
            for row in rows
        ],
        "coverage": {
            "total_current_items": total,
            "returned_count": len(rows),
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(rows) < total,
        },
    }


@router.post("/dependency-reassessments/{reassessment_id}/transition")
def transition_current_dependency_reassessment(
    reassessment_id: str,
    payload: dict,
    request: Request,
    db: Session = Depends(get_db),
):
    """Advance one current reassessment by appending an immutable successor."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_responsibilities")
    current = db.query(CareDependencyReassessment).filter(
        CareDependencyReassessment.id == reassessment_id,
        CareDependencyReassessment.person_id == person_id,
    ).with_for_update().first()
    if current is None:
        raise HTTPException(status_code=404, detail="Reassessment not found.")
    if current.dependent_type == "__all_consumers__" or str(current.dependent_id) == "*":
        raise HTTPException(
            status_code=409,
            detail="A person-wide dependency barrier can only be cleared by complete system dependency re-enumeration.",
        )
    already_superseded = db.query(CareDependencyReassessment.id).filter(
        CareDependencyReassessment.person_id == person_id,
        CareDependencyReassessment.supersedes_id == current.id,
    ).first()
    if already_superseded:
        raise HTTPException(
            status_code=409,
            detail="This reassessment is no longer current. Refresh the reassessment queue.",
        )
    target_status = str(payload.get("status") or "").strip().casefold()
    rationale = str(payload.get("rationale") or "").strip()
    try:
        successor = transition_reassessment(
            db, current,
            target_status=target_status,
            caregiver_id=caregiver_id,
            rationale=rationale,
        )
        db.commit()
        db.refresh(successor)
    except ReassessmentTransitionError as exc:
        status_code = 409 if exc.code in {
            "transition_not_allowed", "transition_race",
            "prerequisite_changed", "prerequisite_revision_unavailable",
        } else 422
        raise HTTPException(status_code=status_code, detail={
            "code": exc.code, "message": str(exc),
        }) from exc
    return {
        "id": successor.id,
        "supersedes_id": successor.supersedes_id,
        "status": successor.outcome_status,
        "rationale": successor.review_rationale,
        "created_at": successor.created_at.isoformat() if successor.created_at else None,
        "append_only": True,
        "dependency_review_barrier_resolved": successor.outcome_status in {
            "reviewed_current", "reviewed_rejected", "reviewed_corrected",
        },
        "consumer_currentness_changed": False,
        "interpretation_limit": (
            "A reviewed_current, reviewed_rejected or reviewed_corrected outcome resolves this correction's review barrier through the recorded supersession chain. "
            "It does not independently verify a medical fact or override other unresolved dependencies."
            if successor.outcome_status in {"reviewed_current", "reviewed_rejected", "reviewed_corrected"}
            else "Completing workflow work without a reviewed outcome does not restore a dependent record's currentness. "
                 "The dependent consumer remains subject to its authoritative reconciliation workflow."
        ),
    }


@router.get("/temporal-reconstruction")
def reconstruct_temporal_event_history(
    request: Request,
    event_as_of: datetime = Query(..., description="Include events that occurred on or before this instant"),
    recorded_as_of: datetime = Query(..., description="Include only events recorded by this instant"),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    unanchored_offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    """Reconstruct event history using separate event-time and record-time cutoffs.

    This is a dual-time event projection, not a complete reconstruction of every
    LCR source. Events without a trustworthy event timestamp remain unanchored;
    events entered after recorded_as_of are reported separately to prevent
    hindsight from leaking into what the record knew at that time.
    """
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    if (
        event_as_of.tzinfo is None or event_as_of.utcoffset() is None
        or recorded_as_of.tzinfo is None or recorded_as_of.utcoffset() is None
    ):
        raise HTTPException(
            status_code=422,
            detail="event_as_of and recorded_as_of must include timezone offsets; no local timezone is inferred.",
        )
    event_cutoff = event_as_of.astimezone(timezone.utc)
    record_cutoff = recorded_as_of.astimezone(timezone.utc)
    retired = {"withdrawn", "retracted", "superseded", "deleted", "invalidated"}
    candidate_scan = db.query(CareEvent).filter(
        CareEvent.person_id == person_id,
        CareEvent.recorded_at <= record_cutoff,
    ).order_by(CareEvent.recorded_at.desc(), CareEvent.id.asc()).limit(5001).all()
    candidate_scan_truncated = len(candidate_scan) > 5000
    candidates = candidate_scan[:5000]
    candidate_ids = [str(row.id) for row in candidates]
    revisions = db.query(CareStateRevision).filter(
        CareStateRevision.person_id == person_id,
        CareStateRevision.target_type == "care_events",
        CareStateRevision.target_id.in_(candidate_ids) if candidate_ids else False,
        CareStateRevision.changed_at <= record_cutoff,
    ).order_by(
        CareStateRevision.changed_at.desc(),
        CareStateRevision.revision_number.desc(),
        CareStateRevision.id.desc(),
    ).limit(25001).all() if candidate_ids else []
    revision_scan_truncated = len(revisions) > 25000
    revisions = revisions[:25000]
    latest_revision: dict[str, CareStateRevision] = {}
    for revision in revisions:
        latest_revision.setdefault(str(revision.target_id), revision)

    historically_known: list[dict[str, Any]] = []
    unreconstructed: list[dict[str, Any]] = []
    for event in candidates:
        revision = latest_revision.get(str(event.id))
        snapshot: dict[str, Any] | None = None
        if revision is not None:
            if str(revision.change_kind or "").casefold() == "deleted":
                continue
            try:
                parsed = json.loads(revision.after_state) if isinstance(revision.after_state, str) else revision.after_state
                snapshot = parsed if isinstance(parsed, dict) else None
            except (TypeError, ValueError):
                snapshot = None
            if snapshot is None:
                unreconstructed.append({
                    "id": str(event.id), "title": event.title,
                    "reason": "The latest state revision before the record cutoff could not be read.",
                })
                continue
            historical_status = str(snapshot.get("status") or revision.change_kind or "").casefold()
            if revision.change_kind == "deleted" or historical_status in retired:
                continue
            values = {
                "id": str(event.id),
                "event_type": snapshot.get("event_type", event.event_type),
                "status": snapshot.get("status", revision.change_kind),
                "title": snapshot.get("title", event.title),
                "description": snapshot.get("description", event.description),
                "occurred_at": snapshot.get("occurred_at", event.occurred_at),
                "occurred_at_precision": snapshot.get("occurred_at_precision", event.occurred_at_precision),
                "occurred_at_timezone": snapshot.get("occurred_at_timezone", event.occurred_at_timezone),
                "recorded_at": event.recorded_at,
                "time_provenance": snapshot.get("time_provenance", event.time_provenance),
                "evidence_ids": list(snapshot.get("evidence_ids", event.evidence_ids) or []),
                "created_by_caregiver_id": event.created_by_caregiver_id,
            }
            historically_known.append(values)
            continue
        updated_at_utc = (
            event.updated_at.astimezone(timezone.utc)
            if event.updated_at is not None and event.updated_at.tzinfo is not None
            else event.updated_at.replace(tzinfo=timezone.utc)
            if event.updated_at is not None
            else None
        )
        if str(event.status or "").casefold() in retired or (
            updated_at_utc is not None and updated_at_utc > record_cutoff
        ):
            unreconstructed.append({
                "id": str(event.id), "title": event.title,
                "reason": "The event changed after the record cutoff, but no usable state revision exists for reconstruction.",
            })
            continue
        historically_known.append({
            "id": str(event.id), "event_type": event.event_type, "status": event.status,
            "title": event.title, "description": event.description,
            "occurred_at": event.occurred_at,
            "occurred_at_precision": event.occurred_at_precision,
            "occurred_at_timezone": event.occurred_at_timezone,
            "recorded_at": event.recorded_at, "time_provenance": event.time_provenance,
            "evidence_ids": list(event.evidence_ids or []),
            "created_by_caregiver_id": event.created_by_caregiver_id,
        })

    def _event_time(row: dict[str, Any]) -> datetime | None:
        value = row.get("occurred_at")
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            return None
        return value.astimezone(timezone.utc)

    trustworthy = [
        row for row in historically_known
        if row.get("occurred_at_precision") in {"exact", "approximate", "date"}
        and _event_time(row) is not None
        and _event_time(row) <= event_cutoff
    ]
    trustworthy.sort(key=lambda row: (_event_time(row), row.get("recorded_at") or datetime.min.replace(tzinfo=timezone.utc), str(row["id"])), reverse=True)
    occurred_count = len(trustworthy)
    events = trustworthy[offset:offset + limit + 1]
    truncated = len(events) > limit
    events = events[:limit]
    unanchored_all = [
        row for row in historically_known
        if row.get("occurred_at") is None
        or row.get("occurred_at_precision") not in {"exact", "approximate", "date"}
        or _event_time(row) is None
    ]
    unanchored_all.sort(
        key=lambda row: (row.get("recorded_at") or datetime.min.replace(tzinfo=timezone.utc), str(row["id"])),
        reverse=True,
    )
    unanchored_count = len(unanchored_all)
    unanchored = unanchored_all[unanchored_offset:unanchored_offset + limit + 1]
    unanchored_truncated = len(unanchored) > limit
    unanchored = unanchored[:limit]
    late_recorded_candidates = db.query(CareEvent).filter(
        CareEvent.person_id == person_id,
        CareEvent.recorded_at > record_cutoff,
        CareEvent.occurred_at.is_not(None),
        CareEvent.occurred_at_precision.in_(("exact", "approximate", "date")),
        CareEvent.occurred_at <= event_cutoff,
    ).limit(5001).all()
    later_recorded_count = len(late_recorded_candidates)
    caregiver_labels = {
        str(row.id): str(row.name)
        for row in db.query(Caregiver.id, Caregiver.name).filter(
            Caregiver.person_id == person_id,
        ).all()
        if row.id and row.name
    }
    return {
        "person_id": person_id,
        "projection_type": "dual_time_event_history",
        "read_only": True,
        "event_time_cutoff": event_cutoff.isoformat(),
        "record_time_cutoff": record_cutoff.isoformat(),
        "temporal_semantics": {
            "event_time": "When the care event is recorded as having occurred.",
            "record_time": "When SolenOS recorded the event in this care record.",
            "hindsight_exclusion": "Events recorded after recorded_as_of are excluded from the reconstructed known-at-that-time event list.",
            "unanchored_policy": "Events without an occurred_at value or without a trusted event-time precision are not assigned an event time; any stored unverified timestamp is shown separately.",
        },
        "events": [
            {
                "id": row.id,
                "event_type": row.event_type,
                "status": row.status,
                "title": row.title,
                "description": row.description,
                "occurred_at": row.occurred_at.isoformat() if row.occurred_at else None,
                "occurred_at_precision": row.occurred_at_precision,
                "occurred_at_timezone": row.occurred_at_timezone,
                "recorded_at": row.recorded_at.isoformat() if row.recorded_at else None,
                "time_provenance": row.time_provenance,
                "evidence_ids": list(row.evidence_ids or []),
                "recorded_by_label": caregiver_labels.get(str(row.created_by_caregiver_id), "Caregiver not identified"),
            }
            for row in events
        ],
        "unanchored_events": [
            {
                "id": row["id"],
                "event_type": row.get("event_type"),
                "status": row.get("status"),
                "title": row.get("title"),
                "description": row.get("description"),
                "occurred_at": None,
                "unverified_occurred_at": row.get("occurred_at").isoformat() if isinstance(row.get("occurred_at"), datetime) else row.get("occurred_at"),
                "occurred_at_precision": row.get("occurred_at_precision"),
                "recorded_at": row.get("recorded_at").isoformat() if row.get("recorded_at") else None,
                "time_provenance": row.get("time_provenance"),
                "evidence_ids": list(row.get("evidence_ids") or []),
                "recorded_by_label": caregiver_labels.get(
                    str(row.get("created_by_caregiver_id") or ""),
                    "Caregiver not identified",
                ),
            }
            for row in unanchored
        ],
        "historical_state_unavailable": unreconstructed[:limit],
        "historical_state_unavailable_count": len(unreconstructed),
        "historical_state_unavailable_has_more": len(unreconstructed) > limit,
        "coverage": {
            "event_count_before_limit": occurred_count,
            "returned_event_count": len(events),
            "has_more": truncated,
            "next_offset": offset + len(events) if truncated else None,
            "candidate_scan_truncated": candidate_scan_truncated,
            "unanchored_event_count": unanchored_count,
            "unanchored_returned_count": len(unanchored),
            "unanchored_has_more": unanchored_truncated,
            "next_unanchored_offset": unanchored_offset + len(unanchored) if unanchored_truncated else None,
            "historical_state_unavailable_count": len(unreconstructed),
            "candidate_scan_limit": 5000,
            "candidate_scan_truncated": candidate_scan_truncated,
            "revision_scan_limit": 25000,
            "revision_scan_truncated": revision_scan_truncated,
            "late_recorded_scan_limit": 5000,
            "late_recorded_scan_truncated": len(late_recorded_candidates) > 5000,
            "historical_state_reconstruction": "revision_backed_or_explicitly_unavailable",
            "state_at_record_cutoff": "The latest person-scoped care-event revision at or before the record cutoff is used; records whose prior state cannot be verified are withheld and listed separately.",
            "events_occurred_by_event_cutoff_but_recorded_later": later_recorded_count,
            "source_scope": "person_scoped_care_events",
            "complete_for_all_lcr_sources": False,
        },
        "notice": (
            "This is an event-history reconstruction only. It does not reconstruct medication, assertion, appointment, decision or other LCR state. "
            "Event time and record time are kept separate; missing event times and later-entered events are not silently assigned to the historical view."
        ),
    }


@router.get("/assertions/{person_id}")
def list_person_assertions(
    person_id: str,
    request: Request,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    field_prefix: str | None = Query(default=None, max_length=120),
    before_recorded_at: datetime | None = Query(default=None),
    before_id: str | None = Query(default=None, max_length=128),
    db: Session = Depends(get_db),
):
    scoped_person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, scoped_person_id, caregiver_id, "view_lcr")
    if str(person_id) != str(scoped_person_id):
        raise HTTPException(status_code=403, detail="This session is not authorised for that care record")
    rows = _person_scoped_rows(
        "assertions", person_id, request, db,
        limit=limit, offset=offset, field_prefix=field_prefix,
        before_recorded_at=before_recorded_at, before_id=before_id,
    )
    if not rows:
        return rows
    try:
        connection = db.connection()
        if not inspect(connection).has_table("care_assertion_revisions"):
            for row in rows:
                row["revision_history_status"] = "unavailable_schema"
            return rows
        revisions = _table(db, "care_assertion_revisions")
        assertion_ids = [str(row["id"]) for row in rows if row.get("id")]
        revision_rows = db.execute(
            select(revisions).where(
                revisions.c.person_id == person_id,
                revisions.c.assertion_id.in_(assertion_ids),
            ).order_by(
                desc(revisions.c.changed_at),
                desc(revisions.c.revision_number),
            )
        ).mappings().all() if assertion_ids else []
        latest_by_assertion: dict[str, dict[str, Any]] = {}
        for revision in revision_rows:
            assertion_id = str(revision["assertion_id"])
            if assertion_id in latest_by_assertion:
                continue
            latest_by_assertion[assertion_id] = {
                "revision_number": revision.get("revision_number"),
                "revision_reason": revision.get("revision_reason"),
                "changed_at": revision.get("changed_at"),
            }
        for row in rows:
            row["latest_revision"] = latest_by_assertion.get(str(row.get("id") or ""))
            row["revision_history_status"] = "available"
        return rows
    except Exception:
        logger.exception("Care assertion revision history could not be loaded")
        for row in rows:
            row["latest_revision"] = None
            row["revision_history_status"] = "unavailable"
        return rows


@router.get("/revisions/{person_id}")
def list_person_revisions(person_id: str, request: Request, limit: int = 100, db: Session = Depends(get_db)):
    scoped_person_id, caregiver_id = _scoped_identity(request, db)
    if str(person_id) != str(scoped_person_id):
        raise HTTPException(status_code=403, detail="This session is not authorised for that care record")
    require_caregiver_permission(db, scoped_person_id, caregiver_id, "view_lcr")
    return _person_scoped_rows("state-revisions", person_id, request, db, limit)


@router.get("/state-revisions/{target_type}/{target_id}/as-of")
def reconstruct_state_as_of(
    target_type: str,
    target_id: str,
    request: Request,
    as_of: datetime = Query(..., description="Return the latest persisted target revision at or before this instant"),
    db: Session = Depends(get_db),
):
    """Reconstruct one target's recorded state from its immutable revision history."""
    person_id, _caregiver_id = _scoped_identity(request, db)
    as_of = as_of.replace(tzinfo=timezone.utc) if as_of.tzinfo is None else as_of.astimezone(timezone.utc)
    if not target_type.strip() or not target_id.strip():
        raise HTTPException(status_code=422, detail="Target type and ID are required")
    row = db.query(CareStateRevision).filter(
        CareStateRevision.person_id == person_id,
        CareStateRevision.target_type == target_type,
        CareStateRevision.target_id == target_id,
        CareStateRevision.changed_at <= as_of,
    ).order_by(
        desc(CareStateRevision.revision_number),
        desc(CareStateRevision.changed_at),
    ).first()
    if row is None:
        raise HTTPException(
            status_code=404,
            detail="No revision is recorded for this target at or before the requested instant; this does not establish that the target did not exist.",
        )
    try:
        reconstructed = json.loads(row.after_state) if row.after_state else None
    except (TypeError, json.JSONDecodeError) as exc:
        logger.exception("Historical care-state snapshot is not valid JSON")
        raise HTTPException(status_code=500, detail="Stored historical state could not be reconstructed") from exc
    return {
        "person_id": person_id,
        "target_type": row.target_type,
        "target_id": row.target_id,
        "requested_as_of": as_of.isoformat(),
        "revision_number": row.revision_number,
        "change_kind": row.change_kind,
        "state": reconstructed,
        "evidence_ids": list(row.evidence_ids or []),
        "recorded_change_at": row.changed_at.isoformat() if row.changed_at else None,
        "historical_state_source": "persisted_care_state_revision",
        "interpretation_limit": (
            "This reconstructs the last recorded revision at or before the requested instant. "
            "It does not establish facts that were never persisted or prove the truth of the stored content."
        ),
    }


@router.get("/state-reconstruction/as-of")
def reconstruct_recorded_state_as_of(
    request: Request,
    as_of: datetime = Query(..., description="Reconstruct the latest persisted revision per target at or before this instant"),
    limit: int = Query(default=200, ge=1, le=500),
    db: Session = Depends(get_db),
):
    """Return a bounded historical projection from recorded target revisions.

    This is deliberately labelled partial: targets or changes that never created
    a CareStateRevision cannot be reconstructed from this endpoint.
    """
    person_id, _caregiver_id = _scoped_identity(request, db)
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise HTTPException(
            status_code=422,
            detail="as_of must include a timezone offset; no local timezone is inferred.",
        )
    as_of = as_of.astimezone(timezone.utc)
    ranked = (
        db.query(
            CareStateRevision.id.label("revision_id"),
            func.row_number().over(
                partition_by=(CareStateRevision.target_type, CareStateRevision.target_id),
                order_by=(desc(CareStateRevision.changed_at), desc(CareStateRevision.revision_number)),
            ).label("target_rank"),
        )
        .filter(
            CareStateRevision.person_id == person_id,
            CareStateRevision.changed_at <= as_of,
        )
        .subquery()
    )
    rows = (
        db.query(CareStateRevision)
        .join(ranked, CareStateRevision.id == ranked.c.revision_id)
        .filter(ranked.c.target_rank == 1)
        .order_by(CareStateRevision.target_type.asc(), CareStateRevision.target_id.asc())
        .limit(limit + 1)
        .all()
    )
    truncated = len(rows) > limit
    rows = rows[:limit]
    linked_ids = sorted({
        str(evidence_id)
        for row in rows
        for evidence_id in (row.evidence_ids or [])
        if evidence_id
    })
    authorized_ids = set()
    if linked_ids:
        authorized_ids = set(
            db.query(Evidence.id).filter(
                Evidence.person_id == person_id,
                Evidence.id.in_(linked_ids),
            ).all()
        )
        authorized_ids = {str(item[0]) for item in authorized_ids}

    items = []
    for row in rows:
        try:
            state = json.loads(row.after_state) if row.after_state else None
        except (TypeError, json.JSONDecodeError) as exc:
            logger.exception("Historical care-state snapshot is not valid JSON")
            raise HTTPException(status_code=500, detail="Stored historical state could not be reconstructed") from exc
        evidence_ids = [str(value) for value in (row.evidence_ids or []) if str(value) in authorized_ids]
        items.append({
            "target_type": row.target_type,
            "target_id": row.target_id,
            "revision_number": row.revision_number,
            "change_kind": row.change_kind,
            "state": None if row.change_kind == "deleted" else state,
            "evidence_ids": evidence_ids,
            "evidence_link_validation": (
                "same_care_record_evidence_reference_verified"
                if evidence_ids else "no_authorized_evidence_reference_returned"
            ),
            "recorded_change_at": row.changed_at.isoformat() if row.changed_at else None,
            "changed_by_caregiver_id": row.changed_by_caregiver_id,
        })
    schema_inspector = inspect(db.get_bind())
    evidence_review_history = []
    claim_assessment_history = []
    evidence_review_history_status = "unavailable_schema"
    claim_assessment_history_status = "unavailable_schema"
    append_only_history_truncated = False
    review_rows = []
    assessment_rows = []
    authorized_review_reviewer_ids = set()
    authorized_assessment_reviewer_ids = set()
    try:
        review_history_columns = {
            column["name"] for column in schema_inspector.get_columns(EvidenceReviewRecord.__tablename__)
        } if schema_inspector.has_table(EvidenceReviewRecord.__tablename__) else set()
    except Exception:
        review_history_columns = set()
    try:
        claim_assessment_columns = {
            column["name"] for column in schema_inspector.get_columns(EvidenceClaimAssessment.__tablename__)
        } if schema_inspector.has_table(EvidenceClaimAssessment.__tablename__) else set()
    except Exception:
        claim_assessment_columns = set()

    if {
        "id", "person_id", "evidence_id", "review_type", "outcome", "rationale",
        "criteria", "policy_version", "reviewed_by_caregiver_id", "created_at",
    }.issubset(review_history_columns):
        review_rows = (
            db.query(EvidenceReviewRecord)
            .join(Evidence, Evidence.id == EvidenceReviewRecord.evidence_id)
            .filter(
                EvidenceReviewRecord.person_id == person_id,
                Evidence.person_id == person_id,
                EvidenceReviewRecord.created_at <= as_of,
            )
            .order_by(EvidenceReviewRecord.created_at.asc(), EvidenceReviewRecord.id.asc())
            .limit(limit + 1)
            .all()
        )
        append_only_history_truncated = append_only_history_truncated or len(review_rows) > limit
        review_rows = review_rows[:limit]
        review_reviewer_ids = {
            str(row.reviewed_by_caregiver_id)
            for row in review_rows if row.reviewed_by_caregiver_id
        }
        if review_reviewer_ids:
            authorized_review_reviewer_ids = {
                str(value) for (value,) in db.query(Caregiver.id).filter(
                    Caregiver.person_id == person_id,
                    Caregiver.id.in_(review_reviewer_ids),
                ).all()
            }
        evidence_review_history_status = "available" if review_rows else "empty"
        evidence_review_history = [{
            "review_id": str(row.id),
            "evidence_id": str(row.evidence_id),
            "review_type": row.review_type,
            "outcome": row.outcome,
            "rationale": row.rationale,
            "criteria": list(row.criteria or []),
            "policy_version": row.policy_version,
            "source_attribution_snapshot": row.source_attribution_snapshot,
            "reviewed_by_caregiver_id": (
                str(row.reviewed_by_caregiver_id)
                if row.reviewed_by_caregiver_id and str(row.reviewed_by_caregiver_id) in authorized_review_reviewer_ids else None
            ),
            "reviewer_scope_validation": (
                "same_person_verified"
                if row.reviewed_by_caregiver_id and str(row.reviewed_by_caregiver_id) in authorized_review_reviewer_ids
                else "reviewer_not_verified"
            ),
            "created_at": row.created_at.isoformat() if row.created_at else None,
        } for row in review_rows]

    if {
        "id", "person_id", "claim_id", "claim_version", "status", "rationale",
        "policy_version", "evidence_links", "reviewed_by_caregiver_id", "created_at",
    }.issubset(claim_assessment_columns):
        assessment_rows = (
            db.query(EvidenceClaimAssessment)
            .join(CareAssertion, CareAssertion.id == EvidenceClaimAssessment.claim_id)
            .filter(
                EvidenceClaimAssessment.person_id == person_id,
                CareAssertion.person_id == person_id,
                EvidenceClaimAssessment.created_at <= as_of,
            )
            .order_by(EvidenceClaimAssessment.created_at.asc(), EvidenceClaimAssessment.id.asc())
            .limit(limit + 1)
            .all()
        )
        append_only_history_truncated = append_only_history_truncated or len(assessment_rows) > limit
        assessment_rows = assessment_rows[:limit]
        assessment_reviewer_ids = {
            str(row.reviewed_by_caregiver_id)
            for row in assessment_rows if row.reviewed_by_caregiver_id
        }
        if assessment_reviewer_ids:
            authorized_assessment_reviewer_ids = {
                str(value) for (value,) in db.query(Caregiver.id).filter(
                    Caregiver.person_id == person_id,
                    Caregiver.id.in_(assessment_reviewer_ids),
                ).all()
            }
        assessment_evidence_ids = set()
        for row in assessment_rows:
            for link in row.evidence_links or []:
                if isinstance(link, str) and link.strip():
                    assessment_evidence_ids.add(link.strip())
                elif isinstance(link, dict):
                    evidence_id = link.get("evidence_id") or link.get("id")
                    if evidence_id:
                        assessment_evidence_ids.add(str(evidence_id))
        authorized_assessment_evidence_ids = set()
        if assessment_evidence_ids:
            authorized_assessment_evidence_ids = {
                str(value) for (value,) in db.query(Evidence.id).filter(
                    Evidence.person_id == person_id,
                    Evidence.id.in_(assessment_evidence_ids),
                ).all()
            }
        superseded_assessment_ids = {
            str(row.supersedes_assessment_id)
            for row in assessment_rows if row.supersedes_assessment_id
        }
        authorized_superseded_assessment_ids = set()
        if superseded_assessment_ids:
            authorized_superseded_assessment_ids = {
                str(value) for (value,) in db.query(EvidenceClaimAssessment.id).filter(
                    EvidenceClaimAssessment.person_id == person_id,
                    EvidenceClaimAssessment.id.in_(superseded_assessment_ids),
                ).all()
            }
        superseded_claim_ids = {
            str(row.superseded_by_claim_id)
            for row in assessment_rows if row.superseded_by_claim_id
        }
        authorized_superseded_claim_ids = set()
        if superseded_claim_ids:
            authorized_superseded_claim_ids = {
                str(value) for (value,) in db.query(CareAssertion.id).filter(
                    CareAssertion.person_id == person_id,
                    CareAssertion.id.in_(superseded_claim_ids),
                ).all()
            }
        claim_assessment_history_status = "available" if assessment_rows else "empty"
        for row in assessment_rows:
            linked_evidence = []
            for link in row.evidence_links or []:
                if isinstance(link, str):
                    evidence_id = link.strip()
                    relationship = None
                    scope_note = None
                    source_passage = None
                elif isinstance(link, dict):
                    evidence_id = str(link.get("evidence_id") or link.get("id") or "").strip()
                    relationship = link.get("relationship")
                    scope_note = link.get("scope_note")
                    source_passage = link.get("source_passage")
                else:
                    continue
                if evidence_id and evidence_id in authorized_assessment_evidence_ids:
                    linked_evidence.append({
                        "evidence_id": evidence_id,
                        "relationship": relationship,
                        "scope_note": scope_note,
                        "source_passage": source_passage,
                    })
            claim_assessment_history.append({
                "assessment_id": str(row.id),
                "claim_id": str(row.claim_id),
                "claim_version": row.claim_version,
                "status": row.status,
                "rationale": row.rationale,
                "policy_version": row.policy_version,
                "supersedes_assessment_id": (
                    str(row.supersedes_assessment_id)
                    if row.supersedes_assessment_id and str(row.supersedes_assessment_id) in authorized_superseded_assessment_ids else None
                ),
                "superseded_by_claim_id": (
                    str(row.superseded_by_claim_id)
                    if row.superseded_by_claim_id and str(row.superseded_by_claim_id) in authorized_superseded_claim_ids else None
                ),
                "evidence_links": linked_evidence,
                "reviewed_by_caregiver_id": (
                    str(row.reviewed_by_caregiver_id)
                    if row.reviewed_by_caregiver_id and str(row.reviewed_by_caregiver_id) in authorized_assessment_reviewer_ids else None
                ),
                "reviewer_scope_validation": (
                    "same_person_verified"
                    if row.reviewed_by_caregiver_id and str(row.reviewed_by_caregiver_id) in authorized_assessment_reviewer_ids
                    else "reviewer_not_verified"
                ),
                "created_at": row.created_at.isoformat() if row.created_at else None,
            })

    freshness_history = []
    completeness_history = []
    freshness_history_status = "unavailable_schema"
    completeness_history_status = "unavailable_schema"
    try:
        freshness_columns = {
            column["name"] for column in schema_inspector.get_columns(EvidenceFreshnessAssessment.__tablename__)
        } if schema_inspector.has_table(EvidenceFreshnessAssessment.__tablename__) else set()
        freshness_policy_columns = {
            column["name"] for column in schema_inspector.get_columns(EvidenceFreshnessPolicy.__tablename__)
        } if schema_inspector.has_table(EvidenceFreshnessPolicy.__tablename__) else set()
    except Exception:
        freshness_columns = set()
        freshness_policy_columns = set()
    freshness_required = {
        "id", "person_id", "evidence_id", "policy_id", "policy_version", "freshness_status",
        "source_time", "source_time_kind", "assessed_at", "age_days", "rationale", "assessed_by_caregiver_id",
    }
    freshness_policy_required = {"id", "person_id", "domain_key", "policy_version"}
    if freshness_required.issubset(freshness_columns) and freshness_policy_required.issubset(freshness_policy_columns):
        freshness_rows = (
            db.query(EvidenceFreshnessAssessment)
            .join(Evidence, Evidence.id == EvidenceFreshnessAssessment.evidence_id)
            .join(EvidenceFreshnessPolicy, EvidenceFreshnessPolicy.id == EvidenceFreshnessAssessment.policy_id)
            .filter(
                EvidenceFreshnessAssessment.person_id == person_id,
                Evidence.person_id == person_id,
                EvidenceFreshnessPolicy.person_id == person_id,
                EvidenceFreshnessAssessment.assessed_at <= as_of,
            )
            .order_by(EvidenceFreshnessAssessment.assessed_at.asc(), EvidenceFreshnessAssessment.id.asc())
            .limit(limit + 1)
            .all()
        )
        append_only_history_truncated = append_only_history_truncated or len(freshness_rows) > limit
        freshness_rows = freshness_rows[:limit]
        freshness_policy_ids = {str(row.policy_id) for row in freshness_rows}
        freshness_policy_by_id = {
            str(policy.id): policy for policy in db.query(EvidenceFreshnessPolicy).filter(
                EvidenceFreshnessPolicy.person_id == person_id,
                EvidenceFreshnessPolicy.id.in_(freshness_policy_ids),
            ).all()
        } if freshness_policy_ids else {}
        freshness_reviewer_ids = {
            str(row.assessed_by_caregiver_id) for row in freshness_rows if row.assessed_by_caregiver_id
        }
        authorized_freshness_reviewer_ids = set()
        if freshness_reviewer_ids:
            authorized_freshness_reviewer_ids = {
                str(value) for (value,) in db.query(Caregiver.id).filter(
                    Caregiver.person_id == person_id,
                    Caregiver.id.in_(freshness_reviewer_ids),
                ).all()
            }
        freshness_history_status = "available" if freshness_rows else "empty"
        freshness_history = [{
            "assessment_id": str(row.id),
            "evidence_id": str(row.evidence_id),
            "policy_id": str(row.policy_id),
            "policy_version": row.policy_version,
            "policy_domain": freshness_policy_by_id[row.policy_id].domain_key if str(row.policy_id) in freshness_policy_by_id else None,
            "policy_max_age_days": freshness_policy_by_id[row.policy_id].max_age_days if str(row.policy_id) in freshness_policy_by_id else None,
            "policy_historical_after_days": freshness_policy_by_id[row.policy_id].historical_after_days if str(row.policy_id) in freshness_policy_by_id else None,
            "policy_rationale": freshness_policy_by_id[row.policy_id].rationale if str(row.policy_id) in freshness_policy_by_id else None,
            "freshness_status": row.freshness_status,
            "source_time": row.source_time.isoformat() if row.source_time else None,
            "source_time_kind": row.source_time_kind,
            "age_days": row.age_days,
            "rationale": row.rationale,
            "assessed_by_caregiver_id": (
                str(row.assessed_by_caregiver_id)
                if row.assessed_by_caregiver_id and str(row.assessed_by_caregiver_id) in authorized_freshness_reviewer_ids else None
            ),
            "reviewer_scope_validation": (
                "same_person_verified"
                if row.assessed_by_caregiver_id and str(row.assessed_by_caregiver_id) in authorized_freshness_reviewer_ids
                else "reviewer_not_verified"
            ),
            "assessed_at": row.assessed_at.isoformat() if row.assessed_at else None,
        } for row in freshness_rows]

    try:
        completeness_columns = {
            column["name"] for column in schema_inspector.get_columns(EvidenceCompletenessAssessment.__tablename__)
        } if schema_inspector.has_table(EvidenceCompletenessAssessment.__tablename__) else set()
        completeness_policy_columns = {
            column["name"] for column in schema_inspector.get_columns(EvidenceCompletenessPolicy.__tablename__)
        } if schema_inspector.has_table(EvidenceCompletenessPolicy.__tablename__) else set()
    except Exception:
        completeness_columns = set()
        completeness_policy_columns = set()
    completeness_required = {
        "id", "person_id", "policy_id", "policy_version", "subject_type", "subject_id",
        "assessment_status", "required_fields", "satisfied_fields", "missing_fields",
        "evidence_ids", "rationale", "assessment_basis", "semantic_sufficiency",
        "assessed_by_caregiver_id", "assessed_at",
    }
    completeness_policy_required = {"id", "person_id", "domain_key", "purpose_key", "policy_version"}
    if completeness_required.issubset(completeness_columns) and completeness_policy_required.issubset(completeness_policy_columns):
        completeness_rows = (
            db.query(EvidenceCompletenessAssessment)
            .join(EvidenceCompletenessPolicy, EvidenceCompletenessPolicy.id == EvidenceCompletenessAssessment.policy_id)
            .filter(
                EvidenceCompletenessAssessment.person_id == person_id,
                EvidenceCompletenessPolicy.person_id == person_id,
                EvidenceCompletenessAssessment.assessed_at <= as_of,
            )
            .order_by(EvidenceCompletenessAssessment.assessed_at.asc(), EvidenceCompletenessAssessment.id.asc())
            .limit(limit + 1)
            .all()
        )
        append_only_history_truncated = append_only_history_truncated or len(completeness_rows) > limit
        completeness_rows = completeness_rows[:limit]
        completeness_policy_ids = {str(row.policy_id) for row in completeness_rows}
        completeness_policy_by_id = {
            str(policy.id): policy for policy in db.query(EvidenceCompletenessPolicy).filter(
                EvidenceCompletenessPolicy.person_id == person_id,
                EvidenceCompletenessPolicy.id.in_(completeness_policy_ids),
            ).all()
        } if completeness_policy_ids else {}
        completeness_reviewer_ids = {
            str(row.assessed_by_caregiver_id) for row in completeness_rows if row.assessed_by_caregiver_id
        }
        authorized_completeness_reviewer_ids = set()
        if completeness_reviewer_ids:
            authorized_completeness_reviewer_ids = {
                str(value) for (value,) in db.query(Caregiver.id).filter(
                    Caregiver.person_id == person_id,
                    Caregiver.id.in_(completeness_reviewer_ids),
                ).all()
            }
        completeness_evidence_ids = {
            str(evidence_id)
            for row in completeness_rows
            for evidence_id in (row.evidence_ids or [])
            if evidence_id
        }
        completeness_subject_evidence_ids = {
            str(row.subject_id)
            for row in completeness_rows
            if str(row.subject_type or "").casefold() in {"evidence", "care_evidence"} and row.subject_id
        }
        completeness_evidence_ids.update(completeness_subject_evidence_ids)
        authorized_completeness_evidence_ids = set()
        if completeness_evidence_ids:
            authorized_completeness_evidence_ids = {
                str(value) for (value,) in db.query(Evidence.id).filter(
                    Evidence.person_id == person_id,
                    Evidence.id.in_(completeness_evidence_ids),
                ).all()
            }
        completeness_subject_assertion_ids = {
            str(row.subject_id)
            for row in completeness_rows
            if str(row.subject_type or "").casefold() in {"assertion", "care_assertion"} and row.subject_id
        }
        authorized_completeness_assertion_ids = set()
        if completeness_subject_assertion_ids:
            authorized_completeness_assertion_ids = {
                str(value) for (value,) in db.query(CareAssertion.id).filter(
                    CareAssertion.person_id == person_id,
                    CareAssertion.id.in_(completeness_subject_assertion_ids),
                ).all()
            }
        completeness_subject_event_ids = {
            str(row.subject_id)
            for row in completeness_rows
            if str(row.subject_type or "").casefold() in {"event", "care_event"} and row.subject_id
        }
        authorized_completeness_event_ids = set()
        if completeness_subject_event_ids:
            authorized_completeness_event_ids = {
                str(value) for (value,) in db.query(CareEvent.id).filter(
                    CareEvent.person_id == person_id,
                    CareEvent.id.in_(completeness_subject_event_ids),
                ).all()
            }
        completeness_history_status = "available" if completeness_rows else "empty"
        completeness_history = []
        for row in completeness_rows:
            subject_type = str(row.subject_type or "").casefold()
            subject_id = str(row.subject_id or "")
            if subject_type in {"evidence", "care_evidence"}:
                subject_valid = subject_id in authorized_completeness_evidence_ids
            elif subject_type in {"assertion", "care_assertion"}:
                subject_valid = subject_id in authorized_completeness_assertion_ids
            elif subject_type in {"event", "care_event"}:
                subject_valid = subject_id in authorized_completeness_event_ids
            else:
                subject_valid = False
            if not subject_valid:
                continue
            completeness_history.append({
            "assessment_id": str(row.id),
            "policy_id": str(row.policy_id),
            "policy_version": row.policy_version,
            "policy_domain": completeness_policy_by_id[row.policy_id].domain_key if str(row.policy_id) in completeness_policy_by_id else None,
            "policy_purpose": completeness_policy_by_id[row.policy_id].purpose_key if str(row.policy_id) in completeness_policy_by_id else None,
            "policy_rationale": completeness_policy_by_id[row.policy_id].rationale if str(row.policy_id) in completeness_policy_by_id else None,
            "subject_type": row.subject_type,
            "subject_id": subject_id,
            "subject_scope_validation": "same_person_verified",
            "assessment_status": row.assessment_status,
            "required_fields": list(row.required_fields or []),
            "satisfied_fields": list(row.satisfied_fields or []),
            "missing_fields": list(row.missing_fields or []),
            "evidence_ids": [
                str(evidence_id) for evidence_id in (row.evidence_ids or [])
                if str(evidence_id) in authorized_completeness_evidence_ids
            ],
            "rationale": row.rationale,
            "assessment_basis": row.assessment_basis,
            "semantic_sufficiency": row.semantic_sufficiency,
            "assessed_by_caregiver_id": (
                str(row.assessed_by_caregiver_id)
                if row.assessed_by_caregiver_id and str(row.assessed_by_caregiver_id) in authorized_completeness_reviewer_ids else None
            ),
            "reviewer_scope_validation": (
                "same_person_verified"
                if row.assessed_by_caregiver_id and str(row.assessed_by_caregiver_id) in authorized_completeness_reviewer_ids
                else "reviewer_not_verified"
            ),
            "assessed_at": row.assessed_at.isoformat() if row.assessed_at else None,
            })
        completeness_history_status = "available" if completeness_history else "empty"

    correction_history = []
    dependency_reassessment_history = []
    correction_history_status = "unavailable_schema"
    dependency_reassessment_history_status = "unavailable_schema"
    try:
        correction_columns = {
            column["name"] for column in schema_inspector.get_columns(Correction.__tablename__)
        } if schema_inspector.has_table(Correction.__tablename__) else set()
    except Exception:
        correction_columns = set()
    correction_required = {
        "id", "person_id", "target_type", "target_id", "original_text",
        "corrected_text", "reason", "caregiver_id", "created_at",
    }
    if correction_required.issubset(correction_columns):
        correction_rows = (
            db.query(Correction)
            .filter(
                Correction.person_id == person_id,
                Correction.created_at <= as_of,
            )
            .order_by(Correction.created_at.asc(), Correction.id.asc())
            .limit(limit + 1)
            .all()
        )
        append_only_history_truncated = append_only_history_truncated or len(correction_rows) > limit
        correction_rows = correction_rows[:limit]
        correction_actor_ids = {
            str(row.caregiver_id) for row in correction_rows if row.caregiver_id
        }
        authorized_correction_actor_ids = set()
        if correction_actor_ids:
            authorized_correction_actor_ids = {
                str(value) for (value,) in db.query(Caregiver.id).filter(
                    Caregiver.person_id == person_id,
                    Caregiver.id.in_(correction_actor_ids),
                ).all()
            }
        correction_history_status = "available" if correction_rows else "empty"
        correction_history = [{
            "correction_id": str(row.id),
            "target_type": row.target_type,
            "target_id": row.target_id,
            "original_text": row.original_text,
            "corrected_text": row.corrected_text,
            "reason": row.reason,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "recorded_by_caregiver_id": (
                str(row.caregiver_id)
                if row.caregiver_id and str(row.caregiver_id) in authorized_correction_actor_ids else None
            ),
            "recorder_scope_validation": (
                "same_person_verified"
                if row.caregiver_id and str(row.caregiver_id) in authorized_correction_actor_ids
                else "recorder_not_verified"
            ),
            "interpretation_limit": (
                "This is the immutable correction request as recorded. It does not by itself prove that downstream reassessment completed."
            ),
        } for row in correction_rows]

    try:
        dependency_columns = {
            column["name"] for column in schema_inspector.get_columns(CareDependencyReassessment.__tablename__)
        } if schema_inspector.has_table(CareDependencyReassessment.__tablename__) else set()
    except Exception:
        dependency_columns = set()
    dependency_required = {
        "id", "person_id", "correction_id", "changed_record_type", "changed_record_id",
        "dependent_type", "dependent_id", "consumer_kind", "outcome_status",
        "supersedes_id", "reason_code", "review_rationale", "created_by_caregiver_id", "created_at",
    }
    if dependency_required.issubset(dependency_columns) and correction_required.issubset(correction_columns):
        dependency_rows = (
            db.query(CareDependencyReassessment)
            .join(Correction, Correction.id == CareDependencyReassessment.correction_id)
            .filter(
                CareDependencyReassessment.person_id == person_id,
                Correction.person_id == person_id,
                CareDependencyReassessment.created_at <= as_of,
                Correction.created_at <= as_of,
            )
            .order_by(
                CareDependencyReassessment.created_at.asc(),
                CareDependencyReassessment.id.asc(),
            )
            .limit(limit + 1)
            .all()
        )
        append_only_history_truncated = append_only_history_truncated or len(dependency_rows) > limit
        dependency_rows = dependency_rows[:limit]
        dependency_by_id = {str(row.id): row for row in dependency_rows}
        dependency_actor_ids = {
            str(row.created_by_caregiver_id)
            for row in dependency_rows if row.created_by_caregiver_id
        }
        authorized_dependency_actor_ids = set()
        if dependency_actor_ids:
            authorized_dependency_actor_ids = {
                str(value) for (value,) in db.query(Caregiver.id).filter(
                    Caregiver.person_id == person_id,
                    Caregiver.id.in_(dependency_actor_ids),
                ).all()
            }
        dependency_reassessment_history_status = "available" if dependency_rows else "empty"
        for row in dependency_rows:
            prior = dependency_by_id.get(str(row.supersedes_id)) if row.supersedes_id else None
            supersession_valid = bool(
                prior is not None
                and str(prior.person_id) == person_id
                and str(prior.correction_id) == str(row.correction_id)
                and str(prior.dependent_type) == str(row.dependent_type)
                and str(prior.dependent_id) == str(row.dependent_id)
                and str(prior.changed_record_type) == str(row.changed_record_type)
                and str(prior.changed_record_id) == str(row.changed_record_id)
                and str(prior.consumer_kind) == str(row.consumer_kind)
                and str(prior.outcome_status) == "review_required"
            )
            dependency_reassessment_history.append({
                "reassessment_id": str(row.id),
                "correction_id": str(row.correction_id),
                "changed_record_type": row.changed_record_type,
                "changed_record_id": row.changed_record_id,
                "dependent_type": row.dependent_type,
                "dependent_id": row.dependent_id,
                "consumer_kind": row.consumer_kind,
                "outcome_status": row.outcome_status,
                "supersedes_id": str(row.supersedes_id) if supersession_valid else None,
                "supersession_scope_validation": (
                    "same_consumer_verified" if supersession_valid
                    else "not_applicable" if not row.supersedes_id
                    else "supersession_scope_not_verified"
                ),
                "reason_code": row.reason_code,
                "review_rationale": row.review_rationale,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "recorded_by_caregiver_id": (
                    str(row.created_by_caregiver_id)
                    if row.created_by_caregiver_id and str(row.created_by_caregiver_id) in authorized_dependency_actor_ids else None
                ),
                "recorder_scope_validation": (
                    "same_person_verified"
                    if row.created_by_caregiver_id and str(row.created_by_caregiver_id) in authorized_dependency_actor_ids
                    else "recorder_not_verified"
                ),
            })

    return {
        "person_id": person_id,
        "requested_as_of": as_of.isoformat(),
        "reconstruction_type": "bounded_latest_revision_per_target",
        "coverage_status": "partial_revision_history",
        "temporal_semantics": {
            "as_of_basis": "recorded_change_at",
            "event_time_role": "preserved_in_each_revision_snapshot",
            "late_arrival_rule": (
                "A revision recorded after the requested instant is excluded even when its event time is earlier."
            ),
            "answers_event_time_question": False,
        },
        "target_count": len(items),
        "truncated": truncated,
        "items": items,
        "append_only_history": {
            "corrections": correction_history,
            "corrections_status": correction_history_status,
            "dependency_reassessments": dependency_reassessment_history,
            "dependency_reassessments_status": dependency_reassessment_history_status,
            "evidence_reviews": evidence_review_history,
            "evidence_reviews_status": evidence_review_history_status,
            "claim_assessments": claim_assessment_history,
            "claim_assessments_status": claim_assessment_history_status,
            "freshness_assessments": freshness_history,
            "freshness_assessments_status": freshness_history_status,
            "completeness_assessments": completeness_history,
            "completeness_assessments_status": completeness_history_status,
            "truncated": append_only_history_truncated,
        },
        "interpretation_limit": (
            "This projection reconstructs targets with persisted care_state_revisions, immutable correction requests, dependency reassessment outcomes, and the append-only review and assessment streams explicitly listed above at or before the requested instant. "
            "It is not a complete historical Living Care Record, does not establish unrecorded facts, and does not prove the truth of stored content."
        ),
    }


@router.get("/outcomes/{person_id}")
def list_person_outcomes(
    person_id: str,
    request: Request,
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    scoped_person_id, caregiver_id = _scoped_identity(request, db)
    if str(person_id) != str(scoped_person_id):
        raise HTTPException(status_code=403, detail="This session is not authorised for that care record")
    require_caregiver_permission(db, scoped_person_id, caregiver_id, "view_lcr")
    return _person_scoped_rows(
        "action-outcomes", person_id, request, db, limit, offset, stable_ascending=True,
    )


@router.get("/contradictions/{person_id}")
def list_person_contradictions(person_id: str, request: Request, limit: int = 100, db: Session = Depends(get_db)):
    scoped_person_id, caregiver_id = _scoped_identity(request, db)
    if str(person_id) != str(scoped_person_id):
        raise HTTPException(status_code=403, detail="This session is not authorised for that care record")
    require_caregiver_permission(db, scoped_person_id, caregiver_id, "view_lcr")
    return _person_scoped_rows("contradictions", person_id, request, db, limit)


@router.get("/freshness/{person_id}")
def list_person_assertion_freshness(
    person_id: str,
    request: Request,
    limit: int = 100,
    before_recorded_at: datetime | None = None,
    before_id: str | None = None,
    db: Session = Depends(get_db),
):
    scoped_person_id, caregiver_id = _scoped_identity(request, db)
    if str(person_id) != str(scoped_person_id):
        raise HTTPException(status_code=403, detail="This session is not authorised for that care record")
    require_caregiver_permission(db, scoped_person_id, caregiver_id, "view_lcr")
    rows = _person_scoped_rows(
        "assertions", person_id, request, db, limit,
        before_recorded_at=before_recorded_at,
        before_id=before_id,
    )
    reviewed_at_by_assertion = {}
    if rows and inspect(db.connection()).has_table("care_assertion_revisions"):
        revision_table = _table(db, "care_assertion_revisions")
        assertion_ids = [str(row.get("id")) for row in rows if row.get("id")]
        if assertion_ids:
            review_rows = db.execute(
                select(
                    revision_table.c.assertion_id,
                    revision_table.c.changed_at,
                ).where(
                    revision_table.c.person_id == scoped_person_id,
                    revision_table.c.assertion_id.in_(assertion_ids),
                    revision_table.c.revision_reason == "Caregiver explicitly reviewed the source-attributed assertion",
                ).order_by(
                    revision_table.c.changed_at.asc(),
                    revision_table.c.id.asc(),
                )
            ).mappings().all()
            for review_row in review_rows:
                reviewed_at_by_assertion[str(review_row["assertion_id"])] = review_row["changed_at"]
    now = datetime.now(timezone.utc)
    output = []
    for row in rows:
        kind = str(row.get("assertion_kind") or "current_state")
        status = str(row.get("assertion_status") or "reported")
        window = row.get("review_after_days")
        reviewed_at = reviewed_at_by_assertion.get(str(row.get("id")))
        is_reviewed = status in {"accepted", "caregiver_reviewed"}
        timestamp = reviewed_at if is_reviewed else (row.get("recorded_at") or row.get("observed_at"))
        age_days = None
        if timestamp:
            try:
                parsed = timestamp if isinstance(timestamp, datetime) else datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                age_days = max(0, int((now - parsed.astimezone(timezone.utc)).total_seconds() // 86400))
            except (TypeError, ValueError):
                age_days = None
        if status in {"rejected", "retracted", "superseded", "withdrawn"}:
            freshness_status = "historical"
            explanation = "This detail is not part of the current care information."
        elif kind == "time_bound_observation":
            freshness_status = "time_bound_observation"
            explanation = "This is a time-bound observation, not a claim of current state."
        elif not is_reviewed:
            freshness_status = "not_reviewed"
            explanation = "A caregiver has not reviewed this report as a current care detail."
        elif reviewed_at is None:
            freshness_status = "undetermined"
            explanation = "The caregiver review date is not available in the saved history; freshness cannot be determined."
        elif age_days is None:
            freshness_status = "undetermined"
            explanation = "The saved caregiver review time cannot be read; freshness cannot be determined."
        elif window is None:
            freshness_status = "undetermined"
            explanation = "No caregiver-selected review interval is recorded; freshness is undetermined."
        elif age_days <= int(window):
            freshness_status = "within_review_window"
            explanation = "The assertion is within its explicitly recorded caregiver-selected review window; this does not independently verify the assertion."
        else:
            freshness_status = "needs_confirmation"
            explanation = "The caregiver-selected review interval has elapsed; confirmation is needed before treating this as current."
        output.append({
            "assertion_id": row.get("id"),
            "status": freshness_status,
            "age_days": age_days,
            "review_after_days": window,
            "reviewed_at": _jsonable(reviewed_at),
            "explanation": explanation,
        })
    return output


@router.post("/next-questions/{person_id}")
def list_persisted_next_questions(person_id: str, request: Request, db: Session = Depends(get_db)):
    scoped_person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, scoped_person_id, caregiver_id, "view_lcr")
    if str(person_id) != str(scoped_person_id):
        raise HTTPException(status_code=403, detail="This session is not authorised for that care record")

    # Use the ORM model so JSONList fields are decoded consistently on SQLite
    # and PostgreSQL. Keep the same strict necessity gate used by every other
    # caregiver-facing clarification projection.
    from app.models.uncertainty import OpenQuestion
    from app.services.care_continuity import has_caregiver_visible_answerer, has_valid_caregiver_necessity

    rows = db.query(OpenQuestion).filter(
        OpenQuestion.person_id == scoped_person_id,
        OpenQuestion.necessity == "necessary",
        OpenQuestion.status.in_(["open", "unanswered", "pending"]),
    ).order_by(OpenQuestion.asked_at.desc(), OpenQuestion.id.asc()).all()

    output = []
    for question in rows:
        if not has_caregiver_visible_answerer(question):
            continue
        if not has_valid_caregiver_necessity(question, db, scoped_person_id):
            continue
        output.append({
            "question": question.question or "Persisted open question",
            "subject_type": question.subject_type or "care_record",
            "subject_id": question.subject_id or scoped_person_id,
            "priority": str(getattr(question.priority, "value", question.priority) or "informational"),
            "intended_answerer_role": question.intended_answerer_role or "not_known",
            "intended_answerer_label": question.intended_answerer_label,
            "necessity_rationale": question.necessity_rationale,
            "reason": "This question is persisted as open; no answer is recorded.",
            "evidence_ids": list(question.evidence_ids or []),
            "source_kind": "open_question",
            "source_id": question.id,
            "source_ids": [question.id],
            "persisted_question_id": question.id,
        })
    # Open information gaps remain internal care memory. They are not
    # caregiver questions unless the necessity assessment promotes them into
    # a source-linked OpenQuestion above.
    return output


@router.patch("/follow-up-links/{follow_up_id}")
def update_follow_up_link(
    follow_up_id: str,
    payload: dict[str, Any],
    request: Request,
    db: Session = Depends(get_db),
):
    """Update a person's follow-up; completion requires evidence and a timestamp."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_responsibilities")
    table = _table(db, "care_follow_up_links")
    allowed = WRITABLE["follow-up-links"] - {"source_type", "source_id", "target_type", "target_id", "follow_up_kind"}
    changes = {key: value for key, value in payload.items() if key in allowed}
    if not changes:
        raise HTTPException(status_code=422, detail="No supported follow-up fields supplied")
    try:
        current = db.execute(
            select(table).where(
                table.c.id == follow_up_id,
                table.c.person_id == person_id,
            ).with_for_update()
        ).mappings().first()
        if current is None:
            raise HTTPException(status_code=404, detail="Follow-up not found")
        merged = dict(current)
        merged.update(changes)
        if changes.get("owner_caregiver_id"):
            caregivers = _table(db, "caregivers")
            owner = db.execute(select(caregivers.c.id).where(
                caregivers.c.id == changes["owner_caregiver_id"],
                caregivers.c.person_id == person_id,
            )).first()
            if owner is None:
                raise HTTPException(status_code=404, detail="Follow-up owner was not found in this care record")
        if str(merged.get("status") or "").strip().lower() == "completed":
            evidence_ids = merged.get("evidence_ids") or []
            if not isinstance(evidence_ids, list) or not evidence_ids:
                raise HTTPException(status_code=422, detail="A follow-up cannot be completed without linked evidence")
            if not merged.get("completed_at"):
                raise HTTPException(status_code=422, detail="A completed follow-up requires its completion time")
        if "evidence_ids" in changes:
            evidence_ids = changes["evidence_ids"]
            if not isinstance(evidence_ids, list) or any(not isinstance(item, str) or not item.strip() for item in evidence_ids):
                raise HTTPException(status_code=422, detail="evidence_ids must be a list of non-empty evidence IDs")
            if len(evidence_ids) != len(set(evidence_ids)):
                raise HTTPException(status_code=422, detail="evidence_ids cannot contain duplicates")
            if evidence_ids:
                found = {
                    str(value) for (value,) in _active_evidence_query(db, person_id).with_entities(Evidence.id).filter(
                        Evidence.id.in_(evidence_ids),
                    ).all()
                }
                if found != set(evidence_ids):
                    raise HTTPException(status_code=404, detail="One or more linked evidence records were not found in this care record")
        for key, value in list(changes.items()):
            column = table.c.get(key)
            if column is not None and isinstance(column.type, SQLDateTime) and isinstance(value, str):
                try:
                    changes[key] = datetime.fromisoformat(value.replace("Z", "+00:00"))
                except ValueError as exc:
                    raise HTTPException(status_code=422, detail=f"{key} must be a valid ISO-8601 datetime") from exc
            elif column is not None and isinstance(value, (list, dict)) and not isinstance(column.type, SQLJSON):
                if not isinstance(column.type, SQLText):
                    raise HTTPException(status_code=422, detail=f"{key} must match the persisted column type")
                changes[key] = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if "updated_at" in table.c:
            changes["updated_at"] = datetime.now(timezone.utc)
        db.execute(update(table).where(
            table.c.id == follow_up_id,
            table.c.person_id == person_id,
        ).values(**changes))
        updated = db.execute(select(table).where(
            table.c.id == follow_up_id,
            table.c.person_id == person_id,
        )).mappings().one()
        _append_unified_core_source_revision(
            db,
            person_id,
            caregiver_id,
            "care_follow_up_links",
            dict(updated),
            change_kind="updated",
            before_state=_jsonable(dict(current)),
        )
        db.commit()
        return _jsonable(dict(updated))
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Follow-up update could not be committed") from exc


@router.patch("/{resource}/{record_id}")
def update_care_continuity_resource(
    resource: str,
    record_id: str,
    payload: dict[str, Any],
    request: Request,
    db: Session = Depends(get_db),
):
    """Correct a caregiver observation or update a decision with an immutable revision."""
    if resource not in {"decisions", "caregiver-observations"}:
        raise HTTPException(status_code=404, detail="This care-continuity resource has no update workflow")
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "correct_records")

    if resource == "caregiver-observations":
        allowed = WRITABLE["caregiver-observations"]
        changes = {key: value for key, value in payload.items() if key in allowed}
        if not changes:
            raise HTTPException(status_code=422, detail="No supported observation fields supplied")
        table = _table(db, RESOURCES["caregiver-observations"])
        try:
            current_row = db.execute(
                select(table).where(
                    table.c.id == record_id,
                    table.c.person_id == person_id,
                ).with_for_update()
            ).mappings().first()
            if current_row is None:
                raise HTTPException(status_code=404, detail="Observation not found")

            # Keep the user-facing description and the persisted source wording
            # synchronized without replacing the observation's original history.
            if "description" in changes:
                if not isinstance(changes["description"], str) or not changes["description"].strip():
                    raise HTTPException(status_code=422, detail="description must be a non-empty string")
                if "observation_content" in table.c:
                    changes["observation_content"] = changes["description"]

            if "observation_type" in changes:
                raw_type = str(changes["observation_type"] or "").strip().casefold()
                allowed_types = {item.value.casefold(): item.name for item in ObservationType}
                allowed_types.update({item.name.casefold(): item.name for item in ObservationType})
                normalized_type = allowed_types.get(raw_type)
                if normalized_type is None:
                    raise HTTPException(status_code=422, detail="Unsupported observation type")
                changes["observation_type"] = normalized_type

            if "observed_at" in changes:
                observed_at = changes["observed_at"]
                if isinstance(observed_at, str) and observed_at.strip():
                    try:
                        observed_at = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
                    except ValueError as exc:
                        raise HTTPException(status_code=422, detail="observed_at must be a valid ISO-8601 datetime") from exc
                if observed_at is not None and not isinstance(observed_at, datetime):
                    raise HTTPException(status_code=422, detail="observed_at must be a valid ISO-8601 datetime")
                changes["observed_at"] = observed_at
                if "event_time" in table.c:
                    changes["event_time"] = observed_at

            if "evidence_ids" in changes:
                evidence_ids = changes["evidence_ids"]
                if not isinstance(evidence_ids, list) or any(not isinstance(item, str) or not item.strip() for item in evidence_ids):
                    raise HTTPException(status_code=422, detail="evidence_ids must be a list of non-empty evidence IDs")
                if len(evidence_ids) != len(set(evidence_ids)):
                    raise HTTPException(status_code=422, detail="evidence_ids cannot contain duplicates")
                if evidence_ids:
                    found = {
                        str(value) for (value,) in _active_evidence_query(db, person_id).with_entities(Evidence.id).filter(
                            Evidence.id.in_(evidence_ids),
                        ).all()
                    }
                    if found != set(evidence_ids):
                        raise HTTPException(status_code=404, detail="One or more linked evidence records were not found in this care record")

            changes = {key: value for key, value in changes.items() if key in table.c}
            if not changes:
                raise HTTPException(status_code=422, detail="No supported observation fields supplied")
            before = _jsonable(dict(current_row))
            if "updated_at" in table.c:
                changes["updated_at"] = datetime.now(timezone.utc)
            db.execute(
                update(table).where(
                    table.c.id == record_id,
                    table.c.person_id == person_id,
                ).values(**changes)
            )
            updated_row = db.execute(
                select(table).where(
                    table.c.id == record_id,
                    table.c.person_id == person_id,
                )
            ).mappings().one()
            _append_revision_for_change_item(
                db,
                person_id,
                caregiver_id,
                {
                    "target_type": "caregiver_observation",
                    "target_id": record_id,
                    "operation": "updated",
                    "before_value": before,
                    "after_value": _jsonable(dict(updated_row)),
                },
            )
            db.commit()
            return _jsonable(dict(updated_row))
        except HTTPException:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            raise HTTPException(status_code=409, detail="Observation update and revision could not be committed") from exc

    if resource != "decisions":
        raise HTTPException(status_code=404, detail="This care-continuity resource has no update workflow")
    allowed = WRITABLE["decisions"]
    changes = {key: value for key, value in payload.items() if key in allowed}
    if not changes:
        raise HTTPException(status_code=422, detail="No supported decision fields supplied")

    table = _table(db, RESOURCES["decisions"])
    revision_table = _table(db, "care_decision_revisions")
    try:
        current_row = db.execute(
            select(table).where(
                table.c.id == record_id,
                table.c.person_id == person_id,
            ).with_for_update()
        ).mappings().first()
        if current_row is None:
            raise HTTPException(status_code=404, detail="Decision not found")

        for key, value in list(changes.items()):
            column = table.c.get(key)
            if column is None:
                changes.pop(key)
                continue
            if value is None:
                continue
            if isinstance(column.type, SQLDateTime) and isinstance(value, str):
                try:
                    changes[key] = datetime.fromisoformat(value.replace("Z", "+00:00"))
                except ValueError as exc:
                    raise HTTPException(status_code=422, detail=f"{key} must be a valid ISO-8601 datetime") from exc
            elif key == "evidence_ids":
                if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
                    raise HTTPException(status_code=422, detail="evidence_ids must be a list of non-empty evidence IDs")
                if len(value) != len(set(value)):
                    raise HTTPException(status_code=422, detail="evidence_ids cannot contain duplicates")
                if value:
                    found = {
                        str(item) for (item,) in _active_evidence_query(db, person_id).with_entities(Evidence.id).filter(
                            Evidence.id.in_(value),
                        ).all()
                    }
                    if found != set(value):
                        raise HTTPException(status_code=404, detail="One or more linked evidence records were not found in this care record")
            elif isinstance(value, (list, dict)) and not isinstance(column.type, SQLJSON):
                if not isinstance(column.type, SQLText):
                    raise HTTPException(status_code=422, detail=f"{key} must match the persisted column type")
                changes[key] = json.dumps(value, ensure_ascii=False, separators=(",", ":"))

        if not changes:
            raise HTTPException(status_code=422, detail="No supported decision fields supplied")
        before = _jsonable(dict(current_row))
        changes["updated_at"] = datetime.now(timezone.utc) if "updated_at" in table.c else None
        changes = {key: value for key, value in changes.items() if key in table.c and value is not None}
        db.execute(
            update(table).where(
                table.c.id == record_id,
                table.c.person_id == person_id,
            ).values(**changes)
        )
        updated_row = db.execute(
            select(table).where(
                table.c.id == record_id,
                table.c.person_id == person_id,
            )
        ).mappings().one()
        _append_revision_for_change_item(
            db,
            person_id,
            caregiver_id,
            {
                "target_type": "care_decision",
                "target_id": record_id,
                "operation": "updated",
                "before_value": before,
                "after_value": _jsonable(dict(updated_row)),
            },
        )
        db.commit()
        return _jsonable(dict(updated_row))
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Decision update and revision could not be committed") from exc


@router.get("/{resource}")
def list_resource(
    resource: str,
    request: Request,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    if resource not in RESOURCES:
        raise HTTPException(status_code=404, detail="Unknown care-continuity resource")
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    table = _table(db, RESOURCES[resource])
    query = select(table).where(table.c.person_id == person_id)
    if resource == "evidence":
        can_view_documents = True
        try:
            require_caregiver_permission(
                db, person_id, caregiver_id, "view_documents",
                request_id=getattr(request.state, "request_id", None),
            )
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            can_view_documents = False
        if not can_view_documents:
            query = query.where(~document_evidence_predicate(table))
    elif resource in {"caregiver-observations", "caregiver-perspectives"}:
        # These tables contain private caregiver-authored viewpoints. A
        # person-level view_lcr grant is not permission to read another
        # caregiver's private observations or perspectives.
        owner_column = table.c.get("caregiver_id")
        reported_by_column = table.c.get("reported_by_caregiver_id")
        visibility_column = table.c.get("information_visibility")
        promoted_column = table.c.get("is_promoted_to_shared")

        profile_id = None
        profiles_table = (
            _table(db, "caregiver_profiles")
            if inspect(db.connection()).has_table("caregiver_profiles")
            else None
        )
        if (
            owner_column is not None
            and profiles_table is not None
            and {"id", "person_id", "session_caregiver_id"}.issubset(profiles_table.c.keys())
        ):
            profile_id = db.execute(
                select(profiles_table.c.id).where(
                    profiles_table.c.person_id == person_id,
                    profiles_table.c.session_caregiver_id == caregiver_id,
                ).limit(1)
            ).scalar_one_or_none()

        shared_conditions = []
        if visibility_column is not None:
            shared_conditions.append(
                func.lower(cast(visibility_column, SQLText)) == "shared"
            )
        if promoted_column is not None:
            shared_conditions.append(promoted_column.is_(True))
        shared_row = and_(*shared_conditions) if shared_conditions else false()

        profile_match = (
            owner_column == str(profile_id)
            if owner_column is not None and profile_id is not None
            else false()
        )
        reporter_match = (
            reported_by_column == str(caregiver_id)
            if reported_by_column is not None
            else false()
        )
        if owner_column is not None and reported_by_column is not None:
            own_private_owner = or_(
                and_(profile_match, reporter_match),
                and_(profile_match, reported_by_column.is_(None)),
                and_(owner_column.is_(None), reporter_match),
            )
        elif owner_column is not None:
            own_private_owner = profile_match
        elif reported_by_column is not None:
            own_private_owner = reporter_match
        else:
            own_private_owner = false()
        own_private_row = (
            and_(
                own_private_owner,
                func.lower(cast(visibility_column, SQLText)) == "private",
            )
            if visibility_column is not None
            else own_private_owner
        )
        query = query.where(or_(shared_row, own_private_row))
    elif resource == "caregiver-contexts":
        # Context rows have no share control. Require a positive match to the
        # authenticated caregiver and reject contradictory profile/session IDs.
        owner_column = table.c.get("caregiver_id")
        reported_by_column = table.c.get("reported_by_caregiver_id")
        profile_id = None
        profiles_table = (
            _table(db, "caregiver_profiles")
            if inspect(db.connection()).has_table("caregiver_profiles")
            else None
        )
        if (
            owner_column is not None
            and profiles_table is not None
            and {"id", "person_id", "session_caregiver_id"}.issubset(profiles_table.c.keys())
        ):
            profile_id = db.execute(
                select(profiles_table.c.id).where(
                    profiles_table.c.person_id == person_id,
                    profiles_table.c.session_caregiver_id == caregiver_id,
                ).limit(1)
            ).scalar_one_or_none()

        profile_match = (
            owner_column == str(profile_id)
            if owner_column is not None and profile_id is not None
            else None
        )
        reporter_match = (
            reported_by_column == str(caregiver_id)
            if reported_by_column is not None
            else None
        )
        ownership_conditions = []
        if profile_match is not None and reporter_match is not None:
            ownership_conditions.extend([
                or_(profile_match, owner_column.is_(None)),
                or_(reporter_match, reported_by_column.is_(None)),
                or_(profile_match, reporter_match),
            ])
        elif profile_match is not None:
            ownership_conditions.append(profile_match)
        elif reporter_match is not None:
            ownership_conditions.append(reporter_match)
            if owner_column is not None and profile_id is None:
                ownership_conditions.append(owner_column.is_(None))
        query = query.where(
            and_(*ownership_conditions) if ownership_conditions else false()
        )
    ordering = []
    # Decision history is paged oldest-first on immutable keys. Caregiver
    # updates cannot move a decision across an offset page boundary.
    if resource == "decisions":
        if "created_at" in table.c:
            ordering.append(table.c.created_at.asc())
        if "id" in table.c:
            ordering.append(table.c.id.asc())
    else:
        # Revision sequence is the authoritative order for revisions of a given
        # care item. Timestamps can tie or lose ordering precision across database
        # backends, so use the monotonic revision number before timestamp fallback.
        if "revision_number" in table.c:
            ordering.append(desc(table.c.revision_number))
        if "created_at" in table.c:
            ordering.append(desc(table.c.created_at))
        elif "changed_at" in table.c:
            ordering.append(desc(table.c.changed_at))
        elif "updated_at" in table.c:
            ordering.append(desc(table.c.updated_at))
        if "id" in table.c:
            ordering.append(desc(table.c.id))
    if ordering:
        query = query.order_by(*ordering)
    rows = db.execute(
        query.offset(max(0, offset)).limit(max(1, min(limit, 100)))
    ).mappings().all()
    return [_jsonable(dict(row)) for row in rows]

@router.get("/facts/{fact_id}/evidence-integrity")
def get_fact_evidence_integrity(fact_id: str, request: Request, db: Session = Depends(get_db)):
    """Return persisted claim links and duplicate-content candidates without claiming independence."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    facts = _table(db, "care_facts")
    fact = db.execute(
        select(facts.c.id).where(facts.c.id == fact_id, facts.c.person_id == person_id)
    ).first()
    if fact is None:
        raise HTTPException(status_code=404, detail="Claim not found")

    links = _table(db, "care_fact_evidence")
    link_rows = db.execute(
        select(links.c.evidence_id, links.c.evidence_role, links.c.source_span)
        .where(links.c.person_id == person_id, links.c.fact_id == fact_id)
        .order_by(links.c.evidence_id.asc())
    ).all()
    evidence_ids = [str(row.evidence_id) for row in link_rows]
    evidence_rows = _active_evidence_query(db, person_id).filter(Evidence.id.in_(evidence_ids or ["__no_evidence__"])).all()
    evidence_by_id = {str(row.id): row for row in evidence_rows}
    latest_reliability_reviews: dict[str, EvidenceReviewRecord] = {}
    if inspect(db.connection()).has_table("evidence_review_records") and evidence_ids:
        review_rows = db.query(EvidenceReviewRecord).filter(
            EvidenceReviewRecord.person_id == person_id,
            EvidenceReviewRecord.evidence_id.in_(evidence_ids),
            EvidenceReviewRecord.review_type == "reliability",
        ).order_by(EvidenceReviewRecord.created_at.desc(), EvidenceReviewRecord.id.desc()).all()
        for review in review_rows:
            latest_reliability_reviews.setdefault(str(review.evidence_id), review)

    groups: dict[str, list[str]] = {}
    fingerprint_reviews: dict[str, set[str]] = {}
    records = []
    for link in link_rows:
        evidence = evidence_by_id.get(str(link.evidence_id))
        if evidence is None:
            records.append({
                "evidence_id": str(link.evidence_id),
                "link_role": link.evidence_role,
                "integrity_status": "linked_evidence_missing",
                "source_independence": "not_established",
            })
            continue
        normalized = re.sub(r"\s+", " ", (evidence.source_text or "").strip().casefold())
        fingerprint = hashlib.sha256(normalized.encode("utf-8")).hexdigest() if normalized else None
        if fingerprint:
            ids_for_fingerprint = groups.setdefault(fingerprint, [])
            if str(evidence.id) not in ids_for_fingerprint:
                ids_for_fingerprint.append(str(evidence.id))
        review = latest_reliability_reviews.get(str(evidence.id))
        independence_review = "not_reviewed"
        if review is not None:
            for criterion in review.criteria or []:
                if isinstance(criterion, dict) and criterion.get("criterion") == "independent corroboration":
                    independence_review = str(criterion.get("result") or "not_assessed")
                    break
        if fingerprint:
            fingerprint_reviews.setdefault(fingerprint, set()).add(independence_review)
        records.append({
            "evidence_id": evidence.id,
            "link_role": link.evidence_role,
            "source_type": evidence.source_type or evidence.type,
            "uploaded_by_caregiver_id": evidence.uploaded_by_caregiver_id,
            "uploaded_at": evidence.uploaded_at.isoformat() if evidence.uploaded_at else None,
            "time_provenance": evidence.time_provenance,
            "source_span": link.source_span,
            "content_fingerprint": fingerprint,
            "integrity_status": "available",
            "source_independence": independence_review,
            "source_independence_review_id": review.id if review is not None else None,
            "source_independence_review_policy": review.policy_version if review is not None else None,
        })
    duplicate_fingerprints = {fingerprint for fingerprint, ids in groups.items() if len(ids) > 1}
    duplicate_content_groups = [
        {"fingerprint": fingerprint, "evidence_ids": ids, "interpretation": "Same normalized source text; do not count these records as independent corroboration without source review."}
        for fingerprint, ids in groups.items() if len(ids) > 1
    ]
    near_duplicate_analysis = _near_duplicate_candidates(list(evidence_by_id.values()))
    reviewed_independent_fingerprints = {
        fingerprint for fingerprint, results in fingerprint_reviews.items()
        if "independent_source_linked" in results
        and "copied_or_same_origin" not in results
        and fingerprint not in duplicate_fingerprints
    }
    if len(reviewed_independent_fingerprints) >= 2:
        corroboration_status = "reviewed_multiple_distinct_sources_candidate"
    elif len(reviewed_independent_fingerprints) == 1:
        corroboration_status = "only_one_reviewed_source_candidate"
    else:
        corroboration_status = "not_established"
    return {
        "person_id": person_id,
        "fact_id": fact_id,
        "linked_evidence_count": len(records),
        "distinct_nonempty_content_count": len(groups),
        "duplicate_content_candidates": duplicate_content_groups,
        "near_duplicate_analysis": near_duplicate_analysis,
        "independent_corroboration_status": corroboration_status,
        "interpretation_limit": "Different text does not prove independent origin. Identical normalized text is a duplicate-content candidate, not proof of copying. Near-duplicate candidates are heuristic text comparisons, not proof of copying. Reviewed source-independence labels are human review claims, not proof that the underlying claim is true.",
        "evidence": records,
    }


@router.post("/{resource}", status_code=201)
def create_resource(resource: str, payload: dict, request: Request, db: Session = Depends(get_db)):
    if resource not in WRITABLE:
        raise HTTPException(status_code=404, detail="Unknown or read-only care-continuity resource")
    person_id, caregiver_id = _scoped_identity(request, db)
    permission = "correct_records" if resource in {"corrections", "amendments", "record-retractions", "record-restorations", "integrity-resolutions", "review-decisions"} else "add_evidence"
    require_caregiver_permission(db, person_id, caregiver_id, permission)
    allowed = WRITABLE[resource]
    data = {key: value for key, value in payload.items() if key in allowed}
    if not data:
        raise HTTPException(status_code=422, detail="No supported care-continuity fields supplied")
    required = {
        "facts": ("subject_type", "fact_type", "fact_value"),
        "assertions": ("subject_type", "subject_id", "field", "asserted_value", "source_label"),
        "fact-evidence": ("fact_id", "evidence_id"),
        "relationships": ("source_type", "source_id", "relationship_type", "target_type", "target_id"),
        "delta-items": ("delta_run_id", "item_type"),
        "integrity-findings": ("finding_type", "description"),
        "integrity-resolutions": ("finding_id", "resolution_status"),
        "decisions": ("title", "decision_text"),
        "decision-outcomes": ("decision_id", "outcome_status"),
        "reconciliations": ("target_type", "target_id", "reconciliation_status"),
        "follow-up-links": ("source_type", "source_id", "target_type", "target_id"),
        "review-decisions": ("target_type", "target_id", "review_decision"),
        "provenance": ("target_type", "target_id", "source_type"),
        "timeline": ("source_type", "source_id", "entry_type", "title"),
        "change-assessments": ("change_id",),
        "caregiver-contexts": ("context_type", "context_payload"),
        "caregiver-perspectives": ("topic", "perspective_text"),
        "caregiver-observations": ("observation_category", "description"),
        "living-records": (),
        "record-provenance": ("source_type",),
        "record-provenance-links": ("provenance_id", "target_type", "target_id"),
        "record-change-sets": ("operation",),
        "record-change-items": ("change_set_id", "target_type", "target_id", "operation"),
        "corrections": ("target_type", "target_id", "corrected_value", "correction_reason"),
        "amendments": ("amendment_type", "reason"),
        "amendment-items": ("amendment_id", "target_type", "target_id"),
        "record-audit": ("actor_type", "action"),
        "uncertainties": ("question", "uncertainty_type"),
        "missing-information": ("topic", "description"),
        "conflicts": ("conflict_type", "description"),
        "action-outcomes": ("action_id", "action_type", "outcome_status"),
        "outcomes": ("action_id", "action_type", "outcome_status"),
        "record-identifiers": ("care_record_id", "identifier_type", "identifier_fingerprint"),
        "record-sections": ("care_record_id", "section_key", "section_payload"),
        "record-links": ("source_record_id", "target_record_id", "relationship"),
        "record-retractions": ("care_record_id", "target_type", "target_id", "reason"),
        "record-restorations": ("care_record_id", "retraction_id", "reason"),
    }[resource]
    missing = [key for key in required if data.get(key) is None or data.get(key) == ""]
    if missing:
        raise HTTPException(status_code=422, detail={"missing_fields": missing})
    if resource == "decision-outcomes" and data.get("client_reference_id"):
        reference_id = data["client_reference_id"]
        if not isinstance(reference_id, str) or not reference_id.strip() or len(reference_id) > 120:
            raise HTTPException(status_code=422, detail="client_reference_id must be a non-empty string of at most 120 characters")
        outcomes_table = _table(db, "decision_outcomes")
        existing = db.execute(select(outcomes_table).where(
            outcomes_table.c.person_id == person_id,
            outcomes_table.c.client_reference_id == reference_id,
        )).mappings().first()
        if existing is not None:
            existing_evidence_ids = existing.get("evidence_ids") or []
            if isinstance(existing_evidence_ids, str):
                try:
                    existing_evidence_ids = json.loads(existing_evidence_ids)
                except (TypeError, ValueError):
                    existing_evidence_ids = []
            requested_evidence_ids = data.get("evidence_ids") or []
            existing_source_event_ids = existing.get("source_event_ids") or []
            if isinstance(existing_source_event_ids, str):
                try:
                    existing_source_event_ids = json.loads(existing_source_event_ids)
                except (TypeError, ValueError):
                    existing_source_event_ids = []
            requested_source_event_ids = data.get("source_event_ids") or []
            if (
                str(existing.get("decision_id")) != str(data.get("decision_id"))
                or str(existing.get("outcome_status")) != str(data.get("outcome_status"))
                or (existing.get("description") or "") != (data.get("description") or "")
                or bool(existing.get("is_intended_outcome")) != bool(data.get("is_intended_outcome"))
                or sorted(map(str, existing_evidence_ids)) != sorted(map(str, requested_evidence_ids))
                or sorted(map(str, existing_source_event_ids)) != sorted(map(str, requested_source_event_ids))
            ):
                raise HTTPException(status_code=409, detail="This outcome capture reference was already used for different content")
            return _jsonable(dict(existing))
    if resource == "decisions" and data.get("client_reference_id"):
        reference_id = data["client_reference_id"]
        if not isinstance(reference_id, str) or not reference_id.strip() or len(reference_id) > 120:
            raise HTTPException(status_code=422, detail="client_reference_id must be a non-empty string of at most 120 characters")
        decisions_table = _table(db, "care_decisions")
        existing = db.execute(select(decisions_table).where(
            decisions_table.c.person_id == person_id,
            decisions_table.c.client_reference_id == reference_id,
        )).mappings().first()
        if existing is not None:
            existing_evidence_ids = existing.get("evidence_ids") or []
            if isinstance(existing_evidence_ids, str):
                try:
                    existing_evidence_ids = json.loads(existing_evidence_ids)
                except (TypeError, ValueError):
                    existing_evidence_ids = []
            requested_evidence_ids = data.get("evidence_ids") or []
            if (
                existing.get("title") != data.get("title")
                or existing.get("decision_text") != data.get("decision_text")
                or str(existing.get("decision_status") or "") != str(data.get("decision_status") or "")
                or (existing.get("context") or "") != (data.get("context") or "")
                or sorted(map(str, existing_evidence_ids)) != sorted(map(str, requested_evidence_ids))
            ):
                raise HTTPException(status_code=409, detail="This decision capture reference was already used for different content")
            return _jsonable(dict(existing))
    if resource == "follow-up-links" and str(data.get("status") or "").strip().lower() == "completed":
        evidence_ids = data.get("evidence_ids")
        if not isinstance(evidence_ids, list) or not evidence_ids:
            raise HTTPException(
                status_code=422,
                detail="A follow-up cannot be marked completed without linked evidence",
            )
        if not data.get("completed_at"):
            raise HTTPException(
                status_code=422,
                detail="A completed follow-up requires its completion time",
            )
    if resource == "assertions":
        # The reflected legacy table stores evidence_ids as non-null TEXT and
        # has no database default. Omitted optional links must be persisted as
        # an empty JSON array, not SQL NULL.
        data.setdefault("evidence_ids", [])
        epistemic_state = str(data.get("epistemic_state") or "reported").strip().lower()
        if epistemic_state not in {"reported", "observed", "verified", "inferred", "uncertain", "conflicting", "missing"}:
            raise HTTPException(status_code=422, detail="Unsupported assertion epistemic state")
        if epistemic_state in {"verified", "inferred", "conflicting", "missing"}:
            raise HTTPException(
                status_code=422,
                detail="Verified, inferred, conflicting and missing states must be produced by their authorized review or reconciliation workflow",
            )
        if epistemic_state == "observed" and (
            not data.get("observed_at")
            or not (data.get("source_text") or data.get("evidence_ids"))
        ):
            raise HTTPException(
                status_code=422,
                detail="Observed assertions require an observation time and source text or linked evidence",
            )
        data["epistemic_state"] = epistemic_state
        if "is_baseline" in data and not isinstance(data["is_baseline"], bool):
            raise HTTPException(status_code=422, detail="is_baseline must be true or false")
        replace_baseline = data.pop("replace_baseline", False)
        if not isinstance(replace_baseline, bool):
            raise HTTPException(status_code=422, detail="replace_baseline must be true or false")
        if replace_baseline and not str(data.get("field") or "").startswith("dementia_profile."):
            raise HTTPException(status_code=422, detail="Baseline replacement is only available for the individual care profile")
        if data.get("is_baseline") is True and not replace_baseline:
            raise HTTPException(status_code=422, detail="A starting point must be saved through the individual care profile")
        assertion_kind = data.get("assertion_kind", "current_state")
        if assertion_kind not in {"current_state", "time_bound_observation", "document_reviewed_observation"}:
            raise HTTPException(status_code=422, detail="Unsupported assertion kind")
        data["assertion_kind"] = assertion_kind
        # A newly submitted assertion is always a report. Confirmation requires
        # a separate reviewed transition and cannot be set by the caller.
        data["assertion_status"] = "reported"
        review_days = data.get("review_after_days")
        if review_days is not None:
            try:
                review_days = int(review_days)
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=422, detail="review_after_days must be a positive integer") from exc
            if review_days < 1 or review_days > 3650:
                raise HTTPException(status_code=422, detail="review_after_days must be between 1 and 3650")
            data["review_after_days"] = review_days
        person_voice_context = data.get("source_context") if isinstance(data.get("source_context"), dict) else {}
        is_person_voice = person_voice_context.get("kind") == "persons_voice"
        is_person_voice_field = str(data.get("field") or "").startswith("persons_voice.")
        if is_person_voice_field != is_person_voice:
            raise HTTPException(status_code=422, detail="Person's Voice fields require explicit Person's Voice source attribution")
        if is_person_voice:
            if data.get("subject_type") != "person" or str(data.get("subject_id") or "") != str(person_id):
                raise HTTPException(status_code=422, detail="Person's Voice entries must belong to the current person's own record")
            if str(data.get("field") or "") != f"persons_voice.{person_voice_context.get('category')}":
                raise HTTPException(status_code=422, detail="Person's Voice field and category must match")
            allowed_categories = {
                "identity_individuality", "personal_preferences", "expressed_wishes",
                "communication", "decision_participation", "comfort_distress",
                "daily_routines", "personal_priorities",
            }
            allowed_sources = {
                "direct_expression", "historical_person_statement",
                "caregiver_observation", "caregiver_interpretation",
                "third_party_report", "professional_documented_assessment",
            }
            allowed_communication_methods = {
                "spoken", "written", "gesture_or_sign", "communication_aid",
                "supported_communication", "familiar_person_assistance",
                "observable_expression", "other", "not_recorded",
            }
            category = person_voice_context.get("category")
            source_kind = person_voice_context.get("source_kind")
            if category == "decision_participation":
                raise HTTPException(
                    status_code=422,
                    detail="Decision participation must use the structured Person's Voice decision workflow.",
                )
            communication_method = person_voice_context.get("communication_method")
            communication_certainty = person_voice_context.get("communication_certainty")
            support_used = person_voice_context.get("support_used")
            if (
                not isinstance(category, str) or category not in allowed_categories
                or not isinstance(source_kind, str) or source_kind not in allowed_sources
            ):
                raise HTTPException(status_code=422, detail="Person’s Voice category or source type is not supported")
            if person_voice_context.get("supersedes_assertion_id"):
                raise HTTPException(
                    status_code=422,
                    detail="Person’s Voice corrections must use the atomic correction workflow.",
                )
            if communication_method is not None and (
                not isinstance(communication_method, str)
                or communication_method not in allowed_communication_methods
            ):
                raise HTTPException(status_code=422, detail="Person’s Voice communication method is not supported")
            if communication_certainty is not None and (
                not isinstance(communication_certainty, str)
                or communication_certainty not in {"clear", "uncertain", "not_assessed"}
            ):
                raise HTTPException(status_code=422, detail="Person’s Voice communication certainty is not supported")
            contributor_label = person_voice_context.get("contributor_label")
            if contributor_label is not None and (
                not isinstance(contributor_label, str) or len(contributor_label) > 160
            ):
                raise HTTPException(status_code=422, detail="Person’s Voice source label must be 160 characters or fewer")
            if source_kind not in {"direct_expression", "historical_person_statement"} and (
                communication_method or communication_certainty is not None or support_used
            ):
                raise HTTPException(status_code=422, detail="Communication method, certainty and support details require a direct or historically documented person expression")
            if communication_method in {"gesture_or_sign", "observable_expression"} and communication_certainty is None:
                raise HTTPException(status_code=422, detail="Record whether the meaning of a gesture or observable expression is clear, uncertain or not assessed")
            if communication_method == "familiar_person_assistance" and not str(support_used or "").strip():
                raise HTTPException(status_code=422, detail="Describe how the familiar person supported communication")
            if source_kind == "historical_person_statement" and not (event_text := data.get("event_time_text")):
                raise HTTPException(status_code=422, detail="Historical person statements require their original time context")
            if support_used is not None and (not isinstance(support_used, str) or len(support_used) > 500):
                raise HTTPException(status_code=422, detail="Person’s Voice support details must be 500 characters or fewer")
            event_text = data.get("event_time_text")
            if event_text is not None and (
                not isinstance(event_text, str) or len(event_text) > 80 or not event_text.strip()
            ):
                raise HTTPException(status_code=422, detail="Person’s Voice event date must be a non-empty short date description")
            if source_kind in {"historical_person_statement", "professional_documented_assessment", "third_party_report"} and not (
                str(data.get("source_text") or "").strip() or data.get("evidence_ids")
            ):
                raise HTTPException(status_code=422, detail="This Person’s Voice source requires its original source text or linked evidence")
            if source_kind == "caregiver_interpretation" and epistemic_state != "uncertain":
                raise HTTPException(status_code=422, detail="A caregiver interpretation must remain uncertain")
            if source_kind == "direct_expression" and epistemic_state != "reported":
                raise HTTPException(status_code=422, detail="A direct expression is recorded as reported, not independently verified")
            if review_days is None:
                raise HTTPException(
                    status_code=422,
                    detail="Choose when this preference, wish or care detail should be checked again. It will not expire automatically.",
                )
            data["assertion_kind"] = "current_state"
            data["review_after_days"] = review_days
            data["event_time_text"] = event_text
            data["observed_at"] = None
        elif assertion_kind == "current_state" and review_days is None:
            raise HTTPException(status_code=422, detail="Current-state assertions require a caregiver-selected review window")
        if assertion_kind == "time_bound_observation" and not data.get("observed_at"):
            raise HTTPException(status_code=422, detail="Time-bound observations require the actual event time")
        source_event_id = data.get("source_event_id")
        if source_event_id:
            event_table = _table(db, "care_events")
            if not db.execute(select(event_table.c.id).where(
                event_table.c.id == source_event_id,
                event_table.c.person_id == person_id,
            )).first():
                raise HTTPException(status_code=404, detail="Source event was not found in this care record")

        evidence_ids = data.get("evidence_ids") or []
        if not isinstance(evidence_ids, list) or any(not isinstance(item, str) or not item.strip() for item in evidence_ids):
            raise HTTPException(status_code=422, detail="evidence_ids must be a list of non-empty evidence IDs")
        if len(evidence_ids) != len(set(evidence_ids)):
            raise HTTPException(status_code=422, detail="evidence_ids cannot contain duplicates")
        if evidence_ids:
            owned_evidence_ids = {
                str(value) for (value,) in _active_evidence_query(db, person_id).with_entities(Evidence.id).filter(
                    Evidence.id.in_(evidence_ids),
                ).all()
            }
            if owned_evidence_ids != set(evidence_ids):
                # Do not disclose whether a missing ID belongs to another care record.
                raise HTTPException(status_code=404, detail="One or more linked evidence records were not found in this care record")
        if not (
            source_event_id
            or evidence_ids
            or (isinstance(data.get("source_text"), str) and data["source_text"].strip())
        ):
            raise HTTPException(
                status_code=422,
                detail="Every care statement must retain a source event, linked evidence record, or source text",
            )

    if resource == "relationships" and data.get("source_type") == "situation" and data.get("target_type") == "situation":
        if data.get("relationship_type") not in {"related_to", "unrelated_to"}:
            raise HTTPException(status_code=422, detail="Situation relationships must be related_to or an explicit unrelated_to correction")
        rationale = data.get("provenance")
        if not isinstance(rationale, str) or len(rationale.strip()) < 12:
            raise HTTPException(status_code=422, detail="Situation links require explicit caregiver relationship provenance of at least 12 characters")
        if data["source_id"] == data["target_id"]:
            raise HTTPException(status_code=422, detail="A situation cannot be related to itself")
        for selected_id in (data["source_id"], data["target_id"]):
            selected = db.query(SituationModel.id).filter(
                SituationModel.id == selected_id,
                SituationModel.person_id == person_id,
            ).first()
            if selected is None:
                raise HTTPException(status_code=404, detail="Both linked situations must exist in this care record")
        relationship_table = _table(db, "care_record_relationships")
        # Serialize the symmetric pair before checking for an existing link.
        # This prevents two simultaneous caregivers from creating reverse-order
        # duplicates on PostgreSQL.
        pair = sorted((data["source_id"], data["target_id"]))
        if db.get_bind().dialect.name == "postgresql":
            lock_key = int.from_bytes(
                hashlib.sha256(
                    f"{person_id}:situation-related:{pair[0]}:{pair[1]}".encode("utf-8")
                ).digest()[:8],
                byteorder="big",
                signed=True,
            )
            db.execute(text("SELECT pg_advisory_xact_lock(:lock_key)"), {"lock_key": lock_key})
        data["source_id"], data["target_id"] = pair
        # Relationship history is append-only. A database timestamp is not a
        # reliable version clock (SQLite CURRENT_TIMESTAMP has second precision),
        # so assign a monotonic per-pair version while holding the pair lock.
        latest_version = db.execute(
            select(func.max(relationship_table.c.relationship_version)).where(
                relationship_table.c.person_id == person_id,
                relationship_table.c.source_type == "situation",
                relationship_table.c.source_id == pair[0],
                relationship_table.c.target_type == "situation",
                or_(
                    and_(
                        relationship_table.c.source_id == pair[0],
                        relationship_table.c.target_id == pair[1],
                    ),
                    and_(
                        relationship_table.c.source_id == pair[1],
                        relationship_table.c.target_id == pair[0],
                    ),
                ),
            )
        ).scalar_one_or_none()
        data["relationship_version"] = int(latest_version or 0) + 1
        latest_pair_link = db.execute(
            select(
                relationship_table.c.id,
                relationship_table.c.relationship_type,
            ).where(
                relationship_table.c.person_id == person_id,
                relationship_table.c.source_type == "situation",
                relationship_table.c.target_type == "situation",
                or_(
                    and_(
                        relationship_table.c.source_id == data["source_id"],
                        relationship_table.c.target_id == data["target_id"],
                    ),
                    and_(
                        relationship_table.c.source_id == data["target_id"],
                        relationship_table.c.target_id == data["source_id"],
                    ),
                ),
            ).order_by(
                relationship_table.c.relationship_version.desc(),
                relationship_table.c.created_at.desc(),
                relationship_table.c.id.desc(),
            ).limit(1)
        ).first()
        if data["relationship_type"] == "related_to":
            if latest_pair_link and latest_pair_link.relationship_type == "related_to":
                raise HTTPException(status_code=409, detail="These two care situations are already linked")
        elif not latest_pair_link or latest_pair_link.relationship_type != "related_to":
            raise HTTPException(status_code=409, detail="There is no active related-situation link to retract")

    if resource == "fact-evidence":
        fact_evidence = _table(db, "care_fact_evidence")
        duplicate = db.execute(
            select(fact_evidence.c.fact_id).where(
                fact_evidence.c.fact_id == data["fact_id"],
                fact_evidence.c.evidence_id == data["evidence_id"],
                fact_evidence.c.evidence_role == data.get("evidence_role", "supports"),
                fact_evidence.c.person_id == person_id,
            ).limit(1)
        ).first()
        if duplicate:
            raise HTTPException(
                status_code=409,
                detail="This evidence is already linked to the claim; duplicate links cannot count as corroboration.",
            )
    if resource == "follow-up-links" and data.get("owner_caregiver_id"):
        caregivers = _table(db, "caregivers")
        owner = db.execute(select(caregivers.c.id).where(
            caregivers.c.id == data["owner_caregiver_id"],
            caregivers.c.person_id == person_id,
        )).first()
        if owner is None:
            raise HTTPException(status_code=404, detail="Follow-up owner was not found in this care record")
    _validate_links(db, person_id, resource, data)
    table = _table(db, RESOURCES[resource])
    data["person_id"] = person_id
    # Migration-created continuity tables use UUID-shaped string primary keys
    # without database-side generators; issue IDs server-side for every insert.
    if "id" in table.c and "id" not in data:
        data["id"] = str(uuid.uuid4())
    if "created_by_caregiver_id" in table.c:
        data["created_by_caregiver_id"] = caregiver_id
    # Corrections use a domain-specific attribution column. Bind it from the
    # authenticated session; never accept a caller-supplied caregiver identity.
    if resource == "corrections" and "requested_by_caregiver_id" in table.c:
        data["requested_by_caregiver_id"] = caregiver_id
    # The legacy caregiver_id points to caregiver_profiles, not session caregivers.
    # New session attribution uses a separate server-bound column.
    if "caregiver_id" in table.c and resource not in ("assertions", "caregiver-contexts", "caregiver-perspectives", "caregiver-observations"):
        data["caregiver_id"] = caregiver_id
    if resource in ("caregiver-contexts", "caregiver-perspectives", "caregiver-observations") and "reported_by_caregiver_id" in table.c:
        data["reported_by_caregiver_id"] = caregiver_id
    if resource == "assertions" and replace_baseline:
        # This server-owned marker lets the separate caregiver review transition
        # atomically replace an older baseline only after the new report is accepted.
        source_context = dict(data.get("source_context") or {})
        source_context["baseline_update"] = True
        data["source_context"] = source_context
    if resource == "caregiver-contexts" and "effective_start" in table.c and not data.get("effective_start"):
        data["effective_start"] = data.get("effective_from") or datetime.now(timezone.utc)
    if resource == "caregiver-perspectives":
        if "claim_type" in table.c:
            data["claim_type"] = ClaimType.INTERPRETATION.name
        if "claim_content" in table.c:
            data["claim_content"] = data.get("perspective_text")
        if "information_visibility" in table.c:
            data["information_visibility"] = InformationVisibility.PRIVATE.name
        if "is_promoted_to_shared" in table.c:
            data["is_promoted_to_shared"] = False
    if resource == "caregiver-observations":
        if "observation_content" in table.c:
            data["observation_content"] = data.get("description")
        if "observation_type" in table.c:
            # Missing observation basis is reported/second-hand, not silently
            # upgraded to direct observation. Explicit bases are preserved.
            raw_observation_type = str(data.get("observation_type") or "second_hand").strip().casefold()
            allowed_observation_types = {item.value.casefold(): item.name for item in ObservationType}
            allowed_observation_types.update({item.name.casefold(): item.name for item in ObservationType})
            normalized_observation_type = allowed_observation_types.get(raw_observation_type)
            if normalized_observation_type is None:
                raise HTTPException(status_code=422, detail="Unsupported observation type; choose direct, indirect, second_hand, or document_review")
            data["observation_type"] = normalized_observation_type
        if "information_visibility" in table.c:
            data["information_visibility"] = InformationVisibility.PRIVATE.name
        if "is_promoted_to_shared" in table.c:
            data["is_promoted_to_shared"] = False
        if data.get("observed_at"):
            try:
                observed_at = data["observed_at"]
                if isinstance(observed_at, str):
                    observed_at = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
                if not isinstance(observed_at, datetime):
                    raise ValueError("observed_at must be an ISO-8601 datetime")
                data["observed_at"] = observed_at
                if "event_time" in table.c:
                    data["event_time"] = observed_at
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=422, detail="observed_at must be a valid ISO-8601 datetime") from exc
    if resource == "record-provenance" and "author_caregiver_id" in table.c:
        data["author_caregiver_id"] = caregiver_id
    if resource == "record-provenance" and "method" in table.c and not data.get("method"):
        data["method"] = "manual"
    if resource == "record-change-sets" and "author_caregiver_id" in table.c:
        data["author_caregiver_id"] = caregiver_id
    if resource == "corrections" and "requested_by_caregiver_id" in table.c:
        data["requested_by_caregiver_id"] = caregiver_id
    if resource == "amendments" and "author_caregiver_id" in table.c:
        data["author_caregiver_id"] = caregiver_id
    if resource == "record-audit":
        data["actor_type"] = "caregiver"
        data["actor_id"] = caregiver_id
        if "occurred_at" in table.c:
            data["occurred_at"] = datetime.now(timezone.utc)
    # recorded_at is server receipt time, never a client-controlled timestamp.
    if resource in ("caregiver-contexts", "caregiver-perspectives", "caregiver-observations", "record-provenance") and "recorded_at" in table.c:
        data["recorded_at"] = datetime.now(timezone.utc)
    if resource == "record-change-sets" and not data.get("status"):
        data["status"] = "committed"
    if resource == "record-identifiers":
        fingerprint = str(data.get("identifier_fingerprint") or "")
        if not re.fullmatch(r"(?:[0-9a-fA-F]{64}|[0-9a-fA-F]{128})", fingerprint):
            raise HTTPException(status_code=422, detail="identifier_fingerprint must be a SHA-256 or SHA-512 hex digest")
        if not data.get("status"):
            data["status"] = "active"
    if resource == "record-links" and data.get("source_record_id") == data.get("target_record_id"):
        raise HTTPException(status_code=422, detail="A Living Care Record cannot link to itself")
    if resource == "record-sections":
        try:
            existing = db.execute(
                select(table).where(
                    table.c.person_id == person_id,
                    table.c.care_record_id == data["care_record_id"],
                    table.c.section_key == data["section_key"],
                )
            ).mappings().first()
            now = datetime.now(timezone.utc)
            if existing:
                db.execute(update(table).where(
                    table.c.id == existing["id"], table.c.person_id == person_id
                ).values(
                    section_payload=data["section_payload"],
                    version_number=int(existing.get("version_number") or 1) + 1,
                    updated_at=now,
                    updated_by_caregiver_id=caregiver_id,
                ))
                updated = db.execute(select(table).where(table.c.id == existing["id"], table.c.person_id == person_id)).mappings().one()
                db.commit()
                return _jsonable(dict(updated))
            data["version_number"] = 1
            data["updated_at"] = now
            data["updated_by_caregiver_id"] = caregiver_id
        except HTTPException:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            raise HTTPException(status_code=409, detail="Care record section could not be saved; refresh and retry") from exc
    if resource == "record-retractions":
        data["status"] = "retracted"
        data["retracted_by_caregiver_id"] = caregiver_id
        data["retracted_at"] = datetime.now(timezone.utc)
    if resource == "record-restorations":
        retractions = _table(db, "care_record_retractions")
        prior = db.execute(
            select(retractions.c.status).where(
                retractions.c.id == data["retraction_id"], retractions.c.person_id == person_id
            )
        ).scalar_one_or_none()
        if prior != "retracted":
            raise HTTPException(status_code=409, detail="Only an active retraction can be restored")
        data["restored_by_caregiver_id"] = caregiver_id
        data["restored_at"] = datetime.now(timezone.utc)
    if "recorded_by_caregiver_id" in table.c:
        data["recorded_by_caregiver_id"] = caregiver_id
    if "reviewed_by_caregiver_id" in table.c and resource == "review-decisions":
        data["reviewed_by_caregiver_id"] = caregiver_id
    if "assessed_by_caregiver_id" in table.c and resource == "change-assessments":
        data["assessed_by_caregiver_id"] = caregiver_id
    if "reviewed_by_caregiver_id" in table.c and resource == "delta-items" and data.get("reconciliation_status") != "pending_review":
        data["reviewed_by_caregiver_id"] = caregiver_id
        data["reviewed_at"] = datetime.now().astimezone()
    if "resolved_by_caregiver_id" in table.c and resource == "integrity-resolutions":
        data["resolved_by_caregiver_id"] = caregiver_id
    if "reviewed_by_caregiver_id" in table.c and resource == "reconciliations":
        data["reviewed_by_caregiver_id"] = caregiver_id
        data["reviewed_at"] = datetime.now().astimezone()
    if "evidence_ids" in data:
        if not isinstance(data["evidence_ids"], list):
            raise HTTPException(status_code=422, detail="evidence_ids must be a JSON array")
        if len(data["evidence_ids"]) != len(set(data["evidence_ids"])):
            raise HTTPException(status_code=422, detail="Duplicate evidence IDs are not allowed")
        if any(not isinstance(item, str) or not item.strip() for item in data["evidence_ids"]):
            raise HTTPException(status_code=422, detail="Every evidence ID must be a non-empty string")
        if data["evidence_ids"]:
            linked_ids = {
                str(value) for (value,) in _active_evidence_query(db, person_id).with_entities(Evidence.id).filter(
                    Evidence.id.in_(data["evidence_ids"]),
                ).all()
            }
            if linked_ids != set(data["evidence_ids"]):
                # Do not disclose whether a foreign evidence ID exists.
                raise HTTPException(
                    status_code=422,
                    detail="All evidence IDs must belong to this authenticated care record",
                )

    # Reflected legacy tables store JSONList fields as TEXT. Normalize structured
    # payloads and ISO-8601 timestamps to their actual database column types
    # before INSERT; never depend on a driver silently coercing browser strings.
    for key, value in list(data.items()):
        column = table.c.get(key)
        if column is None or value is None:
            continue
        if isinstance(column.type, SQLDateTime) and isinstance(value, str):
            try:
                data[key] = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=f"{key} must be a valid ISO-8601 datetime") from exc
        elif isinstance(value, (list, dict)) and not isinstance(column.type, SQLJSON):
            if not isinstance(column.type, SQLText):
                raise HTTPException(status_code=422, detail=f"{key} must match the persisted column type")
            data[key] = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    try:
        revision_payload = data
        if resource == "record-change-items":
            # A change item is not merely an audit annotation: its after-value
            # must become the canonical care-fact value in the same transaction.
            # Otherwise the revision timeline can claim a change that the
            # authoritative care_facts row never received.
            target_type = str(data.get("target_type") or "").strip().casefold()
            operation = str(data.get("operation") or "").strip().casefold()
            before_value = data.get("before_value")
            after_value = data.get("after_value")
            if target_type not in {"care_fact", "fact"} or operation != "update":
                raise HTTPException(
                    status_code=422,
                    detail="Change items currently support versioned care-fact updates only; use the record's dedicated workflow for other changes.",
                )
            if (
                not isinstance(before_value, dict)
                or not isinstance(after_value, dict)
                or set(before_value) != {"fact_value"}
                or set(after_value) != {"fact_value"}
                or not isinstance(before_value.get("fact_value"), str)
                or not isinstance(after_value.get("fact_value"), str)
                or not before_value["fact_value"].strip()
                or not after_value["fact_value"].strip()
            ):
                raise HTTPException(
                    status_code=422,
                    detail="Care-fact corrections require the exact previous and replacement fact_value.",
                )
            facts_table = _table(db, "care_facts")
            if db.get_bind().dialect.name == "postgresql":
                lock_key = f"care-state-revision:care_facts:{person_id}:{data['target_id']}"
                db.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                    {"lock_key": lock_key},
                )
            current_fact = db.execute(
                select(facts_table).where(
                    facts_table.c.id == data["target_id"],
                    facts_table.c.person_id == person_id,
                ).with_for_update()
            ).mappings().first()
            if current_fact is None:
                raise HTTPException(status_code=404, detail="Care fact was not found in this care record")
            if str(current_fact.get("fact_value") or "") != before_value["fact_value"]:
                raise HTTPException(
                    status_code=409,
                    detail="This care fact changed after it was displayed. Review the latest saved wording before correcting it.",
                )
            if before_value["fact_value"] == after_value["fact_value"]:
                raise HTTPException(status_code=422, detail="The replacement must change the saved care-fact wording")
            before_snapshot = _jsonable(dict(current_fact))
            fact_changes = {"fact_value": after_value["fact_value"]}
            if "updated_at" in facts_table.c:
                fact_changes["updated_at"] = datetime.now(timezone.utc)
            db.execute(update(facts_table).where(
                facts_table.c.id == data["target_id"],
                facts_table.c.person_id == person_id,
            ).values(**fact_changes))
            after_snapshot = db.execute(
                select(facts_table).where(
                    facts_table.c.id == data["target_id"],
                    facts_table.c.person_id == person_id,
                )
            ).mappings().one()
            # Dedicated revision rows and the unified as-of ledger store full
            # persisted snapshots; the change-item row itself retains the
            # narrower before/after field values supplied by the caregiver.
            revision_payload = {
                **data,
                "before_value": before_snapshot,
                "after_value": _jsonable(dict(after_snapshot)),
            }

        result = db.execute(insert(table).values(**data).returning(table))
        row = result.mappings().one()
        # Preserve typed decision lineage in the same transaction as the
        # decision/outcome write. These edges record explicit references only;
        # they do not infer that the evidence proves the decision.
        normalized_row = _jsonable(dict(row))
        decision_dependency_edges = []
        if resource == "decisions":
            decision_dependency_edges.extend(
                ("care_decision", str(row["id"]), "uses_as_evidence", "evidence", str(evidence_id))
                for evidence_id in (normalized_row.get("evidence_ids") or [])
                if evidence_id
            )
        elif resource == "decision-outcomes":
            decision_dependency_edges.append((
                "decision_outcome", str(row["id"]), "depends_on",
                "care_decision", str(normalized_row.get("decision_id") or ""),
            ))
            decision_dependency_edges.extend(
                ("decision_outcome", str(row["id"]), "uses_as_evidence", "evidence", str(evidence_id))
                for evidence_id in (normalized_row.get("evidence_ids") or [])
                if evidence_id
            )
        for source_type, source_id, relationship_type, target_type, target_id in decision_dependency_edges:
            if not target_id:
                raise HTTPException(status_code=422, detail="Decision dependency reference is required")
            db.add(CareRecordRelationship(
                person_id=person_id,
                source_type=source_type,
                source_id=source_id,
                relationship_type=relationship_type,
                target_type=target_type,
                target_id=target_id,
                provenance=(
                    "Persisted from the decision/outcome's explicit same-person evidence or decision reference. "
                    "Lineage only; no clinical truth or decision correctness is inferred."
                ),
                created_by_caregiver_id=caregiver_id,
            ))
        if resource == "record-change-items":
            _append_revision_for_change_item(db, person_id, caregiver_id, revision_payload)
        # These source records are inserted with SQLAlchemy Core, so the ORM
        # revision listener cannot see them. Append their first revision in the
        # same transaction as the source row.
        initial_revision_targets = {
            "facts": "care_fact",
            "assertions": "care_assertion",
            "decisions": "care_decision",
            "caregiver-observations": "caregiver_observation",
        }
        if resource in initial_revision_targets:
            _append_revision_for_change_item(
                db,
                person_id,
                caregiver_id,
                {
                    "target_type": initial_revision_targets[resource],
                    "target_id": str(row["id"]),
                    "operation": "created",
                    "before_value": None,
                    "after_value": _jsonable(dict(row)),
                    "evidence_ids": row.get("evidence_ids") or [],
                },
            )
        # These additional LCR sources are also written through SQLAlchemy
        # Core. They have no dedicated legacy revision table, so write their
        # first version directly to the shared CareStateRevision ledger.
        unified_core_revision_targets = {
            "decision-outcomes": "decision_outcomes",
            "action-outcomes": "care_action_outcomes",
            "outcomes": "care_action_outcomes",
            "caregiver-contexts": "caregiver_contexts",
            "caregiver-perspectives": "caregiver_perspectives",
            "follow-up-links": "care_follow_up_links",
        }
        if resource in unified_core_revision_targets:
            _append_unified_core_source_revision(
                db, person_id, caregiver_id,
                unified_core_revision_targets[resource], dict(row),
            )
        if resource == "assertions" and not db.info.get("defer_document_review_commit"):
            # Medication capture, review and change workflows own a multi-assertion
            # transaction and invoke care-continuity reconciliation once after the
            # full batch. Reconcile once at that boundary, not once per field:
            # per-assertion reconciliation was observed to discard earlier
            # uncommitted source rows in the SQLite integration harness.
            reconcile_person_change_intelligence(
                db,
                person_id,
                protected_assertion_ids=[str(row["id"])],
            )
        if resource == "living-records" and inspect(db.connection()).has_table("care_record_status_history"):
            status_history = _table(db, "care_record_status_history")
            db.execute(insert(status_history).values(
                id=str(uuid.uuid4()), person_id=person_id, care_record_id=row["id"],
                previous_status=None, new_status=row.get("record_status") or "active",
                reason="Living Care Record created", changed_by_caregiver_id=caregiver_id,
                changed_at=datetime.now(timezone.utc),
            ))
        if resource == "record-restorations":
            retractions = _table(db, "care_record_retractions")
            db.execute(update(retractions).where(
                retractions.c.id == data["retraction_id"], retractions.c.person_id == person_id
            ).values(status="restored"))
        if not db.info.get("defer_document_review_commit"):
            db.commit()
        return _jsonable(dict(row))
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        # A concurrent retry can win the person-scoped unique idempotency key
        # between the pre-insert lookup and INSERT. Resolve that race to the
        # already committed canonical row instead of returning a false failure.
        if resource == "decisions" and data.get("client_reference_id"):
            try:
                existing = db.execute(select(table).where(
                    table.c.person_id == person_id,
                    table.c.client_reference_id == data["client_reference_id"],
                )).mappings().first()
                if existing is not None:
                    if existing.get("title") != data.get("title") or existing.get("decision_text") != data.get("decision_text"):
                        raise HTTPException(status_code=409, detail="This decision capture reference was already used for different content")
                    return _jsonable(dict(existing))
            except HTTPException:
                raise
            except Exception:
                db.rollback()
        raise HTTPException(status_code=422, detail=f"Care-continuity record could not be saved ({type(exc).__name__}); check linked IDs and field types") from exc


SOURCE_RELATIONSHIP_TYPES = {
    "same_origin", "copied_from", "forwarded_from", "derived_from",
    "corroborates", "corroboration_attempt_failed", "contradicts", "duplicates", "related_to",
}
SOURCE_INDEPENDENCE_STATUSES = {"independent", "shared_origin", "unknown", "not_assessed"}
LINEAGE_RELATIONSHIP_TYPES = {"copied_from", "forwarded_from", "derived_from"}
DEPENDENT_RELATIONSHIP_TYPES = LINEAGE_RELATIONSHIP_TYPES | {"same_origin"}


@router.post("/evidence/{evidence_id}/relationships", status_code=201)
def create_evidence_source_relationship(
    evidence_id: str, payload: dict[str, Any], request: Request, db: Session = Depends(get_db)
):
    """Append source-lineage/corroboration metadata; never infer independence from wording."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
    source = _active_evidence_query(db, person_id).filter(Evidence.id == evidence_id).first()
    related_id = payload.get("related_evidence_id")
    related = _active_evidence_query(db, person_id).filter(Evidence.id == related_id).first() if isinstance(related_id, str) else None
    if source is None or related is None:
        raise HTTPException(status_code=404, detail="Evidence item not found in this care record")
    if source.id == related.id:
        raise HTTPException(status_code=422, detail="Evidence cannot be related to itself")
    relationship_type = payload.get("relationship_type")
    independence = payload.get("source_independence_status")
    rationale = payload.get("rationale")
    origin_group_key = payload.get("origin_group_key")
    scope_type = payload.get("scope_type", "evidence_pair")
    raw_scope_id = payload.get("scope_id")
    allowed_scope_types = {"evidence_pair", "claim", "observation", "event"}
    if not isinstance(scope_type, str) or scope_type not in allowed_scope_types:
        raise HTTPException(status_code=422, detail="scope_type must be evidence_pair, claim, observation, or event")
    if scope_type == "evidence_pair":
        if raw_scope_id not in (None, ""):
            raise HTTPException(status_code=422, detail="scope_id must be empty for evidence_pair relationships")
        scope_id = ""
    else:
        if not isinstance(raw_scope_id, str) or not raw_scope_id.strip():
            raise HTTPException(status_code=422, detail="scope_id is required for claim, observation, and event relationships")
        scope_id = raw_scope_id.strip()
        scope_models = {
            "claim": CareAssertion,
            "observation": EvidenceObservation,
            "event": CareEvent,
        }
        scope_model = scope_models[scope_type]
        scope_record = db.query(scope_model.id).filter(
            scope_model.id == scope_id,
            scope_model.person_id == person_id,
        ).first()
        if scope_record is None:
            raise HTTPException(status_code=404, detail="Scope record not found in this care record")
    if not isinstance(relationship_type, str) or relationship_type not in SOURCE_RELATIONSHIP_TYPES:
        raise HTTPException(status_code=422, detail="Unsupported source relationship type")
    if not isinstance(independence, str) or independence not in SOURCE_INDEPENDENCE_STATUSES:
        raise HTTPException(status_code=422, detail="An explicit source-independence state is required")
    if not isinstance(rationale, str) or len(rationale.strip()) < 3:
        raise HTTPException(status_code=422, detail="A rationale of at least 3 characters is required")
    if origin_group_key is not None and (
        not isinstance(origin_group_key, str) or not origin_group_key.strip() or len(origin_group_key) > 128
    ):
        raise HTTPException(status_code=422, detail="origin_group_key must be a non-empty string up to 128 characters")
    if relationship_type in DEPENDENT_RELATIONSHIP_TYPES:
        if independence not in {"shared_origin", "unknown", "not_assessed"}:
            raise HTTPException(
                status_code=422,
                detail="Copied, forwarded, derived, and same-origin relationships cannot be labelled independent",
            )
        # Edges are dependent evidence -> origin evidence. Refuse a cycle in this lineage graph.
        from app.models.care_continuity import EvidenceSourceRelationship
        pending = [related.id]
        visited = set()
        while pending:
            current = pending.pop()
            if current == source.id:
                raise HTTPException(status_code=409, detail="This relationship would create a source-lineage cycle")
            if current in visited:
                continue
            visited.add(current)
            origins = db.query(EvidenceSourceRelationship.related_evidence_id).filter(
                EvidenceSourceRelationship.person_id == person_id,
                EvidenceSourceRelationship.source_evidence_id == current,
                EvidenceSourceRelationship.relationship_type.in_(LINEAGE_RELATIONSHIP_TYPES),
            ).all()
            pending.extend(row[0] for row in origins if row[0] not in visited)
    from app.models.care_continuity import EvidenceSourceRelationship
    row = EvidenceSourceRelationship(
        person_id=person_id,
        source_evidence_id=source.id,
        related_evidence_id=related.id,
        relationship_type=relationship_type,
        scope_type=scope_type,
        scope_id=scope_id,
        source_independence_status=independence,
        origin_group_key=origin_group_key.strip() if isinstance(origin_group_key, str) else None,
        rationale=rationale.strip(),
        reviewed_by_caregiver_id=caregiver_id,
    )
    try:
        db.add(row)
        db.commit()
        db.refresh(row)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="This source relationship already exists") from exc
    except Exception as exc:
        db.rollback()
        logger.exception("Evidence source relationship could not be persisted")
        raise HTTPException(status_code=503, detail="Evidence source relationship could not be persisted") from exc
    return {
        "id": row.id, "person_id": row.person_id,
        "source_evidence_id": row.source_evidence_id, "related_evidence_id": row.related_evidence_id,
        "relationship_type": row.relationship_type,
        "scope_type": row.scope_type,
        "scope_id": row.scope_id,
        "source_independence_status": row.source_independence_status,
        "origin_group_key": row.origin_group_key, "rationale": row.rationale,
        "reviewed_by_caregiver_id": row.reviewed_by_caregiver_id, "created_at": row.created_at,
    }


@router.get("/evidence/{evidence_id}/relationships")
def list_evidence_source_relationships(evidence_id: str, request: Request, db: Session = Depends(get_db)):
    """Return only relationships for evidence visible within the authorized care record."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    evidence = _active_evidence_query(db, person_id).with_entities(Evidence.id).filter(Evidence.id == evidence_id).first()
    if evidence is None:
        raise HTTPException(status_code=404, detail="Evidence item not found")
    from app.models.care_continuity import EvidenceSourceRelationship
    rows = db.query(EvidenceSourceRelationship).filter(
        EvidenceSourceRelationship.person_id == person_id,
        (EvidenceSourceRelationship.source_evidence_id == evidence_id)
        | (EvidenceSourceRelationship.related_evidence_id == evidence_id),
    ).order_by(EvidenceSourceRelationship.created_at.asc(), EvidenceSourceRelationship.id.asc()).all()
    independent_statuses = {"independent", "independent_source", "independently_observed"}
    shared_statuses = {"shared_origin", "copied_or_same_origin", "dependent", "not_independent"}
    shared_types = {"same_origin", "copied_from", "forwarded_from", "derived_from"}
    pair_reviews: dict[tuple[str, str], dict[str, bool]] = {}
    for row in rows:
        pair = tuple(sorted((str(row.source_evidence_id), str(row.related_evidence_id))))
        state = pair_reviews.setdefault(pair, {"independent": False, "shared": False})
        status = str(row.source_independence_status or "").strip().casefold()
        relationship_type = str(row.relationship_type or "").strip().casefold().replace("-", "_").replace(" ", "_")
        state["independent"] = state["independent"] or status in independent_statuses
        state["shared"] = state["shared"] or (
            status in shared_statuses or relationship_type in shared_types or row.origin_group_key is not None
        )
    response = []
    for row in rows:
        pair = tuple(sorted((str(row.source_evidence_id), str(row.related_evidence_id))))
        review_state = pair_reviews[pair]
        effective_status = (
            "independence_conflict"
            if review_state["independent"] and review_state["shared"]
            else row.source_independence_status
        )
        response.append({
            "id": row.id, "person_id": row.person_id,
            "source_evidence_id": row.source_evidence_id, "related_evidence_id": row.related_evidence_id,
            "relationship_type": row.relationship_type,
            "scope_type": row.scope_type,
            "scope_id": row.scope_id,
            "source_independence_status": effective_status,
            "independence_conflict": bool(review_state["independent"] and review_state["shared"]),
            "origin_group_key": row.origin_group_key, "rationale": row.rationale,
            "reviewed_by_caregiver_id": row.reviewed_by_caregiver_id, "created_at": row.created_at,
        })
    return response


OBSERVATION_KINDS = {
    "direct_observation", "caregiver_report", "professional_observation",
    "persons_own_report", "documented_record", "instrument_measurement",
    "photo_video", "audio_transcript", "imported_information",
    "historical_recollection", "derived_observation", "inference", "hypothesis",
}
OBSERVATION_EPISTEMIC_STATUSES = {
    "reported", "observed", "inferred", "hypothesis", "unknown",
    "missing", "disputed", "unverified", "superseded",
}
DIRECT_OBSERVATION_KINDS = {"direct_observation", "professional_observation", "instrument_measurement"}


def _observation_datetime(value: Any, field_name: str):
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(status_code=422, detail=f"{field_name} must be an ISO-8601 timestamp string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"{field_name} must be a valid ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise HTTPException(status_code=422, detail=f"{field_name} must include a timezone offset")
    return parsed


def _claims_affected_by_source_evidence(db: Session, person_id: str, evidence_id: str) -> dict[str, list[str]]:
    """Find direct claims and every downstream claim that depends on them."""
    claims = db.query(CareAssertion).filter(CareAssertion.person_id == person_id).all()
    assessments = (
        db.query(EvidenceClaimAssessment)
        .filter(EvidenceClaimAssessment.person_id == person_id)
        .order_by(EvidenceClaimAssessment.claim_version.desc())
        .all()
    )
    latest_by_claim = {}
    for assessment in assessments:
        latest_by_claim.setdefault(str(assessment.claim_id), assessment)
    direct = set()
    for claim in claims:
        linked_ids = {str(value) for value in (claim.evidence_ids or [])}
        assessment = latest_by_claim.get(str(claim.id))
        links = assessment.evidence_links if assessment and isinstance(assessment.evidence_links, list) else []
        linked_ids.update(
            str(item.get("evidence_id"))
            for item in links
            if isinstance(item, dict) and item.get("evidence_id")
        )
        if str(evidence_id) in linked_ids:
            direct.add(str(claim.id))
    edges = db.query(EvidenceClaimDependency).filter(
        EvidenceClaimDependency.person_id == person_id,
        EvidenceClaimDependency.dependency_type.in_({"derived_from", "requires"}),
    ).all()
    affected = set(direct)
    changed = True
    while changed:
        changed = False
        for edge in edges:
            prerequisite_id = str(edge.depends_on_claim_id)
            dependent_id = str(edge.claim_id)
            if prerequisite_id in affected and dependent_id not in affected:
                affected.add(dependent_id)
                changed = True
    return {
        "directly_affected_claim_ids": sorted(direct),
        "dependent_claim_ids": sorted(affected - direct),
        "affected_claim_ids": sorted(affected),
    }


@router.post("/evidence/{evidence_id}/observations", status_code=201)
def create_evidence_observation(
    evidence_id: str, payload: dict[str, Any], request: Request, db: Session = Depends(get_db)
):
    """Persist a typed observation only when its quoted span exists in scoped original evidence."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "add_evidence")
    supersedes_id = payload.get("supersedes_observation_id")
    if supersedes_id is not None:
        require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
    evidence = _active_evidence_query(db, person_id).filter(Evidence.id == evidence_id).first()
    if evidence is None:
        raise HTTPException(status_code=404, detail="Evidence not found")
    kind = payload.get("observation_kind")
    status = payload.get("epistemic_status")
    if not isinstance(kind, str) or kind not in OBSERVATION_KINDS:
        raise HTTPException(status_code=422, detail="Unsupported observation kind")
    if not isinstance(status, str) or status not in OBSERVATION_EPISTEMIC_STATUSES:
        raise HTTPException(status_code=422, detail="Unsupported epistemic status")
    subject = payload.get("subject_label")
    attribute = payload.get("attribute")
    passage = payload.get("source_passage")
    extraction_method = payload.get("extraction_method")
    extraction_version = payload.get("extraction_version")
    if not isinstance(subject, str) or not subject.strip() or len(subject) > 160:
        raise HTTPException(status_code=422, detail="subject_label is required and limited to 160 characters")
    if not isinstance(attribute, str) or not attribute.strip() or len(attribute) > 160:
        raise HTTPException(status_code=422, detail="attribute is required and limited to 160 characters")
    if not isinstance(passage, str) or not passage:
        raise HTTPException(status_code=422, detail="An exact non-empty source_passage is required")
    if not isinstance(evidence.source_text, str) or passage not in evidence.source_text:
        raise HTTPException(status_code=422, detail="source_passage must be an exact substring of the original evidence text")
    start, end = payload.get("source_span_start"), payload.get("source_span_end")
    occurrences = []
    cursor = 0
    while True:
        found = evidence.source_text.find(passage, cursor)
        if found < 0:
            break
        occurrences.append(found)
        cursor = found + 1
    if start is None and end is None:
        if len(occurrences) != 1:
            raise HTTPException(status_code=422, detail="Provide exact source offsets when the passage occurs more than once")
        start, end = occurrences[0], occurrences[0] + len(passage)
    if isinstance(start, bool) or isinstance(end, bool) or not isinstance(start, int) or not isinstance(end, int):
        raise HTTPException(status_code=422, detail="source span offsets must be integers")
    if start < 0 or end <= start or end > len(evidence.source_text) or evidence.source_text[start:end] != passage:
        raise HTTPException(status_code=422, detail="source span offsets must select the exact quoted passage")
    for field_name, maximum in (
        ("normalized_value", 8000), ("units", 80), ("context", 8000),
        ("observer_label", 2000), ("observation_method", 120),
        ("hedge_marker", 120), ("ambiguity_note", 4000),
        ("extraction_method", 80), ("extraction_version", 80), ("extraction_run_id", 128),
    ):
        field_value = payload.get(field_name)
        if field_value is not None and (not isinstance(field_value, str) or len(field_value) > maximum):
            raise HTTPException(status_code=422, detail=f"{field_name} must be a string up to {maximum} characters")
    if "negated" in payload and payload["negated"] is not None and not isinstance(payload["negated"], bool):
        raise HTTPException(status_code=422, detail="negated must be a boolean or null")
    value = payload.get("value_text")
    if value is not None and (not isinstance(value, str) or len(value) > 8000):
        raise HTTPException(status_code=422, detail="value_text must be a string up to 8000 characters")
    if status in {"unknown", "missing"}:
        if value not in (None, ""):
            raise HTTPException(status_code=422, detail="Unknown or missing observations cannot assert a value")
        value = None
    elif not isinstance(value, str):
        raise HTTPException(status_code=422, detail="A value is required unless the observation is explicitly unknown or missing")
    observer_label = payload.get("observer_label")
    observer_id = payload.get("observer_caregiver_id")
    method = payload.get("observation_method")
    if status == "observed":
        if kind not in DIRECT_OBSERVATION_KINDS or not isinstance(observer_label, str) or not observer_label.strip() or not isinstance(method, str) or not method.strip():
            raise HTTPException(status_code=422, detail="Observed status requires a direct-observation kind, named observer, and method")
    if observer_id is not None:
        observer = db.query(Caregiver.id).filter(Caregiver.id == observer_id, Caregiver.person_id == person_id).first()
        if observer is None:
            raise HTTPException(status_code=422, detail="Observer caregiver must belong to the authorized care record")
    # Prevent accidental duplicate extraction while preserving distinct source spans and epistemic states.
    from app.models.care_continuity import EvidenceObservation
    supersedes_id = payload.get("supersedes_observation_id")
    superseded_observation = None
    if supersedes_id is not None:
        if not isinstance(supersedes_id, str) or not supersedes_id.strip():
            raise HTTPException(status_code=422, detail="supersedes_observation_id must be a valid observation ID")
        superseded_observation = (
            db.query(EvidenceObservation)
            .join(Evidence, Evidence.id == EvidenceObservation.evidence_id)
            .filter(
                EvidenceObservation.id == supersedes_id,
                EvidenceObservation.person_id == person_id,
                Evidence.person_id == person_id,
            )
            .first()
        )
        if superseded_observation is None:
            raise HTTPException(status_code=422, detail="The superseded observation must belong to this authenticated care record")
        if superseded_observation.attribute != attribute.strip():
            raise HTTPException(status_code=422, detail="A correction must retain the same observation attribute")
        if " ".join((superseded_observation.subject_label or "").split()).casefold() != " ".join(subject.strip().split()).casefold():
            raise HTTPException(status_code=422, detail="A correction must retain the same subject as the observation it supersedes")
        existing_correction = db.query(EvidenceObservation.id).filter(
            EvidenceObservation.person_id == person_id,
            EvidenceObservation.supersedes_observation_id == supersedes_id,
        ).first()
        if existing_correction is not None:
            raise HTTPException(status_code=409, detail="This observation already has a correction; correct the latest version instead")
    correction_rationale = payload.get("correction_rationale")
    if superseded_observation is not None and (not isinstance(correction_rationale, str) or len(correction_rationale.strip()) < 3):
        raise HTTPException(status_code=422, detail="A correction rationale of at least 3 characters is required when superseding an observation")
    if correction_rationale is not None and (not isinstance(correction_rationale, str) or len(correction_rationale) > 4000):
        raise HTTPException(status_code=422, detail="correction_rationale must be a string up to 4000 characters")
    duplicate = db.query(EvidenceObservation.id).filter(
        EvidenceObservation.person_id == person_id,
        EvidenceObservation.evidence_id == evidence_id,
        EvidenceObservation.source_span_start == start,
        EvidenceObservation.source_span_end == end,
        EvidenceObservation.attribute == attribute.strip(),
        EvidenceObservation.observation_kind == kind,
        EvidenceObservation.epistemic_status == status,
        EvidenceObservation.value_text == value,
    ).first()
    if duplicate and superseded_observation is None:
        raise HTTPException(status_code=409, detail="An identical observation already exists; use supersedes_observation_id for a correction")
    occurrence_value = payload.get("occurred_at")
    occurrence_precision = payload.get("occurred_at_precision") or ("exact" if occurrence_value not in (None, "") else "unknown")
    if occurrence_precision not in OCCURRED_AT_PRECISIONS - {"legacy_unverified"}:
        raise HTTPException(status_code=422, detail="occurred_at_precision must be exact, approximate, date, or unknown")
    caregiver_timezone = db.query(Caregiver.timezone).filter(Caregiver.id == caregiver_id, Caregiver.person_id == person_id).scalar() or "UTC"
    try:
        parsed_occurrence = parse_occurred_at(occurrence_value, occurrence_precision, evidence.occurred_at_timezone or caregiver_timezone)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    row = EvidenceObservation(
        person_id=person_id, evidence_id=evidence_id, supersedes_observation_id=superseded_observation.id if superseded_observation else None,
        correction_rationale=correction_rationale.strip() if isinstance(correction_rationale, str) else None,
        observation_kind=kind, epistemic_status=status,
        subject_label=subject.strip(), attribute=attribute.strip(), value_text=value,
        normalized_value=payload.get("normalized_value"), units=payload.get("units"), context=payload.get("context"),
        occurred_at=parsed_occurrence,
        occurred_at_precision=occurrence_precision,
        observed_at=_observation_datetime(payload.get("observed_at"), "observed_at"),
        reported_at=_observation_datetime(payload.get("reported_at"), "reported_at"),
        observer_label=observer_label.strip() if isinstance(observer_label, str) else None,
        observer_caregiver_id=observer_id, observation_method=method.strip() if isinstance(method, str) else None,
        source_passage=passage, source_span_start=start, source_span_end=end,
        negated=payload.get("negated") if isinstance(payload.get("negated"), bool) else None,
        hedge_marker=payload.get("hedge_marker") if isinstance(payload.get("hedge_marker"), str) else None,
        ambiguity_note=payload.get("ambiguity_note") if isinstance(payload.get("ambiguity_note"), str) else None,
        extraction_method=extraction_method.strip() if isinstance(extraction_method, str) and extraction_method.strip() else "human_entered",
        extraction_version=extraction_version.strip() if isinstance(extraction_version, str) and extraction_version.strip() else "manual-v1",
        extraction_run_id=payload.get("extraction_run_id") if isinstance(payload.get("extraction_run_id"), str) else None,
        created_by_caregiver_id=caregiver_id,
    )
    try:
        db.add(row)
        db.flush()
        execution = execute_care_continuity_reconciliation(
            db,
            person_id,
            workflow="evidence_observation_corrected" if superseded_observation is not None else "evidence_observation_added",
            source_evidence_id=evidence.id,
        )
        affected_claims = _claims_affected_by_source_evidence(db, person_id, str(evidence.id))
        db.add(AuditLogEvent(
            id=str(uuid.uuid4()),
            actor_id=caregiver_id,
            subject_id=person_id,
            person_id=person_id,
            caregiver_id=caregiver_id,
            action="evidence_observation.correct" if superseded_observation is not None else "evidence_observation.create",
            target_type="evidence_observation",
            target_id=str(row.id),
            occurred_at=datetime.now(timezone.utc),
            outcome="success",
            request_id=request.headers.get("x-request-id") or str(uuid.uuid4()),
            policy_version="evidence-provenance-v1",
            record_metadata={
                "source_evidence_id": str(evidence.id),
                "supersedes_observation_id": str(row.supersedes_observation_id) if row.supersedes_observation_id else None,
                "directly_affected_claim_ids": affected_claims["directly_affected_claim_ids"],
                "dependent_claim_ids": affected_claims["dependent_claim_ids"],
                "affected_record_views": [
                    "living_care_record", "change_and_pattern_summaries",
                    "open_questions", "claim_assessments",
                ],
                "reconciliation_workflow": execution.get("workflow"),
            },
        ))
        db.commit()
        execution["stages"]["transaction"] = "committed"
        if execution.get("lifecycle_status") == "completed_in_caller_transaction":
            execution["stages"]["reconciliation"] = "committed"
        db.refresh(row)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="This source-span observation already exists") from exc
    except Exception as exc:
        db.rollback()
        logger.exception("Evidence observation and affected care projections could not be reassessed")
        raise HTTPException(status_code=503, detail="The detail could not be saved with its care-record reassessment") from exc
    response = _evidence_observation_response(row)
    response["care_continuity_execution"] = execution
    response["reassessment_receipt"] = {
        "source_evidence_id": str(evidence.id),
        "source_observation_id": str(row.id),
        "supersedes_observation_id": str(row.supersedes_observation_id) if row.supersedes_observation_id else None,
        **affected_claims,
        "affected_record_views": [
            "living_care_record",
            "change_and_pattern_summaries",
            "open_questions",
            "claim_assessments",
        ],
    }
    affected_count = len(affected_claims["affected_claim_ids"])
    response["reassessment_notice"] = (
        f"Earlier information was kept. Related care summaries were refreshed. {affected_count} related care statement(s) need another review."
        if superseded_observation is not None else
        f"The original source was kept. Related care summaries were refreshed. {affected_count} related care statement(s) may need review."
    )
    return response


def _evidence_observation_response(row):
    return {
        "id": row.id, "person_id": row.person_id, "evidence_id": row.evidence_id,
        "supersedes_observation_id": row.supersedes_observation_id,
        "correction_rationale": row.correction_rationale,
        "observation_kind": row.observation_kind, "epistemic_status": row.epistemic_status,
        "subject_label": row.subject_label, "attribute": row.attribute, "value_text": row.value_text,
        "normalized_value": row.normalized_value, "units": row.units, "context": row.context,
        "occurred_at": row.occurred_at, "occurred_at_precision": row.occurred_at_precision, "observed_at": row.observed_at, "reported_at": row.reported_at,
        "observer_label": row.observer_label, "observer_caregiver_id": row.observer_caregiver_id,
        "observation_method": row.observation_method, "source_passage": row.source_passage,
        "source_span_start": row.source_span_start, "source_span_end": row.source_span_end,
        "negated": row.negated, "hedge_marker": row.hedge_marker, "ambiguity_note": row.ambiguity_note,
        "extraction_method": row.extraction_method, "extraction_version": row.extraction_version,
        "extraction_run_id": row.extraction_run_id, "created_by_caregiver_id": row.created_by_caregiver_id,
        "recorded_at": row.recorded_at,
    }


@router.get("/evidence/{evidence_id}/observations")
def list_evidence_observations(evidence_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    evidence = _active_evidence_query(db, person_id).with_entities(Evidence.id).filter(Evidence.id == evidence_id).first()
    if evidence is None:
        raise HTTPException(status_code=404, detail="Evidence not found")
    from app.models.care_continuity import EvidenceObservation
    rows = db.query(EvidenceObservation).filter(
        EvidenceObservation.person_id == person_id,
        EvidenceObservation.evidence_id == evidence_id,
    ).order_by(EvidenceObservation.source_span_start.asc(), EvidenceObservation.recorded_at.asc()).all()
    return [_evidence_observation_response(row) for row in rows]


FRESHNESS_DOMAIN_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,79}$")


def _freshness_policy_response(row: EvidenceFreshnessPolicy) -> dict[str, Any]:
    return {
        "id": row.id,
        "person_id": row.person_id,
        "domain_key": row.domain_key,
        "policy_version": row.policy_version,
        "max_age_days": row.max_age_days,
        "historical_after_days": row.historical_after_days,
        "rationale": row.rationale,
        "created_by_caregiver_id": row.created_by_caregiver_id,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "immutable": True,
    }


@router.post("/evidence-freshness/policies", status_code=201)
def create_evidence_freshness_policy(payload: dict[str, Any], request: Request, db: Session = Depends(get_db)):
    """Create an immutable, explicit freshness policy; no domain thresholds are guessed."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
    if not caregiver_id:
        raise HTTPException(status_code=403, detail="A caregiver identity is required to define a freshness policy")
    domain_key = str(payload.get("domain_key") or "").strip().lower()
    policy_version = str(payload.get("policy_version") or "").strip()
    rationale = str(payload.get("rationale") or "").strip()
    max_age_days = payload.get("max_age_days")
    historical_after_days = payload.get("historical_after_days")
    if not FRESHNESS_DOMAIN_PATTERN.fullmatch(domain_key):
        raise HTTPException(status_code=422, detail="domain_key must be a lowercase domain identifier (for example medication_history)")
    if not policy_version or len(policy_version) > 64:
        raise HTTPException(status_code=422, detail="An explicit policy_version of at most 64 characters is required")
    if not rationale:
        raise HTTPException(status_code=422, detail="A rationale for this domain-specific policy is required")
    for name, value in (("max_age_days", max_age_days), ("historical_after_days", historical_after_days)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            raise HTTPException(status_code=422, detail=f"{name} must be a non-negative integer or null")
    if max_age_days is None and historical_after_days is None:
        raise HTTPException(status_code=422, detail="At least one explicit freshness boundary is required; no universal default is applied")
    existing = db.query(EvidenceFreshnessPolicy.id).filter(
        EvidenceFreshnessPolicy.person_id == person_id,
        EvidenceFreshnessPolicy.domain_key == domain_key,
        EvidenceFreshnessPolicy.policy_version == policy_version,
    ).first()
    if existing:
        raise HTTPException(status_code=409, detail="That domain policy version already exists; create a new version instead of overwriting history")
    row = EvidenceFreshnessPolicy(
        person_id=person_id,
        domain_key=domain_key,
        policy_version=policy_version,
        max_age_days=max_age_days,
        historical_after_days=historical_after_days,
        rationale=rationale,
        created_by_caregiver_id=caregiver_id,
    )
    try:
        db.add(row)
        db.commit()
        db.refresh(row)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="The domain policy version already exists; no policy was overwritten") from exc
    except Exception as exc:
        db.rollback()
        logger.exception("Evidence freshness policy could not be persisted")
        raise HTTPException(status_code=503, detail="Freshness policy could not be persisted") from exc
    return _freshness_policy_response(row)


@router.get("/evidence-freshness/policies")
def list_evidence_freshness_policies(request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    rows = db.query(EvidenceFreshnessPolicy).filter(
        EvidenceFreshnessPolicy.person_id == person_id,
    ).order_by(EvidenceFreshnessPolicy.domain_key.asc(), EvidenceFreshnessPolicy.created_at.asc()).limit(500).all()
    return {"items": [_freshness_policy_response(row) for row in rows], "bounded": True, "limit": 500}


@router.post("/evidence-freshness/assessments", status_code=201)
def assess_evidence_freshness(payload: dict[str, Any], request: Request, db: Session = Depends(get_db)):
    """Persist a freshness assessment against an explicit same-person domain policy."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "add_evidence")
    if not caregiver_id:
        raise HTTPException(status_code=403, detail="A caregiver identity is required to assess evidence freshness")
    evidence_id = str(payload.get("evidence_id") or "").strip()
    policy_id = str(payload.get("policy_id") or "").strip()
    if not evidence_id or not policy_id:
        raise HTTPException(status_code=422, detail="evidence_id and policy_id are required")
    evidence = _active_evidence_query(db, person_id).filter(Evidence.id == evidence_id).first()
    if evidence is None:
        raise HTTPException(status_code=404, detail="Evidence not found")
    policy = db.query(EvidenceFreshnessPolicy).filter(
        EvidenceFreshnessPolicy.id == policy_id,
        EvidenceFreshnessPolicy.person_id == person_id,
    ).first()
    if policy is None:
        raise HTTPException(status_code=404, detail="Freshness policy not found")
    now = datetime.now(timezone.utc)
    # Upload/ingestion time is not evidence of when the underlying care event occurred.
    source_time_kind = "event_occurrence" if evidence.occurred_at else ("collection" if evidence.collected_at else None)
    source_time = evidence.occurred_at or evidence.collected_at
    age_days = None
    if source_time is None:
        status = "unknown_source_time"
        rationale = "No event-occurrence or collection timestamp is available. Upload/ingestion time is not treated as event time, so freshness cannot be inferred."
    else:
        if source_time.tzinfo is None:
            source_time = source_time.replace(tzinfo=timezone.utc)
        age_seconds = (now - source_time.astimezone(timezone.utc)).total_seconds()
        age_days = int(age_seconds // 86400)
        if age_seconds < -300:
            status = "future_timestamp_conflict"
            rationale = "The source timestamp is materially in the future relative to assessment time; review the timestamp before relying on freshness."
        elif policy.historical_after_days is not None and age_days >= policy.historical_after_days:
            status = "historical"
            rationale = "The explicit policy classifies evidence at or beyond its historical boundary as historical. This does not mean the evidence is false."
        elif policy.max_age_days is not None and age_days > policy.max_age_days:
            status = "needs_review"
            rationale = "The explicit domain policy review boundary has elapsed; re-confirm before relying on this evidence as current."
        elif policy.max_age_days is not None:
            status = "within_policy_window"
            rationale = "The evidence falls within the explicit domain policy window; this is not independent verification of its truth."
        else:
            status = "not_historical_by_policy"
            rationale = "The evidence has not reached the configured historical boundary. No maximum-age/currentness rule exists in this policy, so currentness is not established."
    row = EvidenceFreshnessAssessment(
        person_id=person_id,
        evidence_id=evidence.id,
        policy_id=policy.id,
        policy_version=policy.policy_version,
        freshness_status=status,
        source_time=source_time,
        source_time_kind=source_time_kind,
        assessed_at=now,
        age_days=age_days,
        rationale=rationale,
        assessed_by_caregiver_id=caregiver_id,
    )
    try:
        db.add(row)
        db.commit()
        db.refresh(row)
    except Exception as exc:
        db.rollback()
        logger.exception("Evidence freshness assessment could not be persisted")
        raise HTTPException(status_code=503, detail="Freshness assessment could not be persisted") from exc
    return {
        "id": row.id,
        "person_id": row.person_id,
        "evidence_id": row.evidence_id,
        "policy_id": row.policy_id,
        "policy_version": row.policy_version,
        "domain_key": policy.domain_key,
        "freshness_status": row.freshness_status,
        "source_time": row.source_time.isoformat() if row.source_time else None,
        "source_time_kind": row.source_time_kind,
        "assessed_at": row.assessed_at.isoformat(),
        "age_days": row.age_days,
        "rationale": row.rationale,
        "assessed_by_caregiver_id": row.assessed_by_caregiver_id,
        "historical_record": True,
    }


@router.get("/evidence-freshness/assessments/{evidence_id}")
def list_evidence_freshness_assessments(evidence_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    evidence = _active_evidence_query(db, person_id).with_entities(Evidence.id).filter(Evidence.id == evidence_id).first()
    if evidence is None:
        raise HTTPException(status_code=404, detail="Evidence not found")
    rows = db.query(EvidenceFreshnessAssessment).filter(
        EvidenceFreshnessAssessment.person_id == person_id,
        EvidenceFreshnessAssessment.evidence_id == evidence_id,
    ).order_by(EvidenceFreshnessAssessment.assessed_at.asc(), EvidenceFreshnessAssessment.id.asc()).limit(500).all()
    return {
        "items": [{
            "id": row.id,
            "evidence_id": row.evidence_id,
            "policy_id": row.policy_id,
            "policy_version": row.policy_version,
            "freshness_status": row.freshness_status,
            "source_time": row.source_time.isoformat() if row.source_time else None,
            "source_time_kind": row.source_time_kind,
            "assessed_at": row.assessed_at.isoformat(),
            "age_days": row.age_days,
            "rationale": row.rationale,
            "assessed_by_caregiver_id": row.assessed_by_caregiver_id,
        } for row in rows],
        "bounded": True,
        "limit": 500,
        "interpretation_limit": "This is an append-only history of policy applications, not a truth judgment. Different domains may apply different explicit policies to the same evidence.",
    }


COMPLETENESS_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,79}$")


def _completeness_policy_response(row: EvidenceCompletenessPolicy) -> dict[str, Any]:
    return {
        "id": row.id,
        "person_id": row.person_id,
        "domain_key": row.domain_key,
        "purpose_key": row.purpose_key,
        "policy_version": row.policy_version,
        "required_fields": list(row.required_fields or []),
        "rationale": row.rationale,
        "created_by_caregiver_id": row.created_by_caregiver_id,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "immutable": True,
        "interpretation_limit": "This is a purpose-specific checklist policy, not a universal completeness score.",
    }


@router.post("/evidence-completeness/policies", status_code=201)
def create_evidence_completeness_policy(payload: dict[str, Any], request: Request, db: Session = Depends(get_db)):
    """Create a versioned checklist for a specific care domain and purpose."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
    if not caregiver_id:
        raise HTTPException(status_code=403, detail="A caregiver identity is required to define a completeness policy")
    domain_key = str(payload.get("domain_key") or "").strip().lower()
    purpose_key = str(payload.get("purpose_key") or "").strip().lower()
    policy_version = str(payload.get("policy_version") or "").strip()
    rationale = str(payload.get("rationale") or "").strip()
    required_fields = payload.get("required_fields")
    if not COMPLETENESS_KEY_PATTERN.fullmatch(domain_key):
        raise HTTPException(status_code=422, detail="domain_key must be a lowercase domain identifier")
    if not COMPLETENESS_KEY_PATTERN.fullmatch(purpose_key):
        raise HTTPException(status_code=422, detail="purpose_key must be a lowercase purpose identifier")
    if not policy_version or len(policy_version) > 64:
        raise HTTPException(status_code=422, detail="An explicit policy_version of at most 64 characters is required")
    if not rationale:
        raise HTTPException(status_code=422, detail="A rationale for this purpose-specific policy is required")
    if not isinstance(required_fields, list) or not required_fields or len(required_fields) > 100:
        raise HTTPException(status_code=422, detail="required_fields must be a non-empty list of at most 100 field identifiers")
    if any(not isinstance(value, str) for value in required_fields):
        raise HTTPException(status_code=422, detail="required_fields must contain strings only")
    fields = [value.strip().lower() for value in required_fields]
    if any(not COMPLETENESS_KEY_PATTERN.fullmatch(value) for value in fields) or len(fields) != len(set(fields)):
        raise HTTPException(status_code=422, detail="required_fields must contain unique lowercase field identifiers")
    existing = db.query(EvidenceCompletenessPolicy.id).filter(
        EvidenceCompletenessPolicy.person_id == person_id,
        EvidenceCompletenessPolicy.domain_key == domain_key,
        EvidenceCompletenessPolicy.purpose_key == purpose_key,
        EvidenceCompletenessPolicy.policy_version == policy_version,
    ).first()
    if existing:
        raise HTTPException(status_code=409, detail="That completeness policy version already exists; create a new version instead of overwriting history")
    row = EvidenceCompletenessPolicy(
        person_id=person_id, domain_key=domain_key, purpose_key=purpose_key,
        policy_version=policy_version, required_fields=fields, rationale=rationale,
        created_by_caregiver_id=caregiver_id,
    )
    try:
        db.add(row)
        db.commit()
        db.refresh(row)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="The completeness policy version already exists; no policy was overwritten") from exc
    except Exception as exc:
        db.rollback()
        logger.exception("Evidence completeness policy could not be persisted")
        raise HTTPException(status_code=503, detail="Completeness policy could not be persisted") from exc
    return _completeness_policy_response(row)


@router.get("/evidence-completeness/policies")
def list_evidence_completeness_policies(request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    rows = db.query(EvidenceCompletenessPolicy).filter(
        EvidenceCompletenessPolicy.person_id == person_id,
    ).order_by(
        EvidenceCompletenessPolicy.domain_key.asc(),
        EvidenceCompletenessPolicy.purpose_key.asc(),
        EvidenceCompletenessPolicy.created_at.asc(),
    ).limit(500).all()
    return {"items": [_completeness_policy_response(row) for row in rows], "bounded": True, "limit": 500}


def _completeness_assessment_response(row: EvidenceCompletenessAssessment) -> dict[str, Any]:
    try:
        field_evidence = json.loads(row.field_evidence_json)
    except (TypeError, ValueError):
        field_evidence = {}
    return {
        "id": row.id,
        "person_id": row.person_id,
        "policy_id": row.policy_id,
        "policy_version": row.policy_version,
        "subject_type": row.subject_type,
        "subject_id": row.subject_id,
        "status": row.assessment_status,
        "required_fields": list(row.required_fields or []),
        "satisfied_fields": list(row.satisfied_fields or []),
        "missing_fields": list(row.missing_fields or []),
        "field_evidence": field_evidence,
        "evidence_ids": list(row.evidence_ids or []),
        "rationale": row.rationale,
        "assessment_basis": row.assessment_basis,
        "semantic_sufficiency": row.semantic_sufficiency,
        "assessed_by_caregiver_id": row.assessed_by_caregiver_id,
        "assessed_at": row.assessed_at.isoformat() if row.assessed_at else None,
        "immutable": True,
        "interpretation_limit": "Completeness status measures explicit source-link coverage against this policy. It does not prove the linked evidence semantically satisfies a field or is true.",
    }


@router.post("/evidence-completeness/assessments", status_code=201)
def assess_evidence_completeness(payload: dict[str, Any], request: Request, db: Session = Depends(get_db)):
    """Persist explicit source-link coverage against a same-person, versioned checklist."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "add_evidence")
    if not caregiver_id:
        raise HTTPException(status_code=403, detail="A caregiver identity is required to assess completeness")
    policy_id = str(payload.get("policy_id") or "").strip()
    subject_type = str(payload.get("subject_type") or "").strip().lower()
    subject_id = str(payload.get("subject_id") or "").strip()
    rationale = str(payload.get("rationale") or "").strip()
    assessment_mode = payload.get("assessment_mode", "assessed")
    field_evidence = payload.get("field_evidence", {})
    if not policy_id or not subject_type or not subject_id or not rationale:
        raise HTTPException(status_code=422, detail="policy_id, subject_type, subject_id, and rationale are required")
    if not COMPLETENESS_KEY_PATTERN.fullmatch(subject_type) or len(subject_id) > 160:
        raise HTTPException(status_code=422, detail="subject_type or subject_id is invalid")
    if assessment_mode not in {"assessed", "not_assessed"}:
        raise HTTPException(status_code=422, detail="assessment_mode must be assessed or not_assessed")
    if not isinstance(field_evidence, dict):
        raise HTTPException(status_code=422, detail="field_evidence must map required fields to evidence ID lists")
    policy = db.query(EvidenceCompletenessPolicy).filter(
        EvidenceCompletenessPolicy.id == policy_id,
        EvidenceCompletenessPolicy.person_id == person_id,
    ).first()
    if policy is None:
        raise HTTPException(status_code=404, detail="Completeness policy not found")
    required = list(policy.required_fields or [])
    if set(field_evidence) - set(required):
        raise HTTPException(status_code=422, detail="field_evidence contains fields not declared by the selected policy")
    if assessment_mode == "not_assessed" and field_evidence:
        raise HTTPException(status_code=422, detail="A not_assessed result cannot claim source links")
    normalized: dict[str, list[str]] = {}
    for field_name, values in field_evidence.items():
        if not isinstance(field_name, str) or field_name not in required:
            raise HTTPException(status_code=422, detail="field_evidence contains an invalid field identifier")
        if not isinstance(values, list) or any(not isinstance(value, str) or not value.strip() for value in values):
            raise HTTPException(status_code=422, detail="Each field must map to a list of non-empty evidence IDs")
        if len(values) != len(set(values)):
            raise HTTPException(status_code=422, detail="Duplicate evidence IDs are not allowed within a field")
        normalized[field_name] = [value.strip() for value in values]
    evidence_ids = list(dict.fromkeys(value for values in normalized.values() for value in values))
    if len(evidence_ids) > 100:
        raise HTTPException(status_code=422, detail="A completeness assessment may link at most 100 evidence items")
    if evidence_ids:
        rows = _active_evidence_query(db, person_id).with_entities(Evidence.id).filter(
            Evidence.id.in_(evidence_ids),
        ).all()
        if len(rows) != len(evidence_ids):
            raise HTTPException(status_code=422, detail="Every linked evidence ID must belong to the authenticated care record")
    satisfied = [field for field in required if normalized.get(field)]
    missing = [field for field in required if not normalized.get(field)]
    if assessment_mode == "not_assessed":
        status = "undetermined"
        satisfied = []
        missing = []
    elif not satisfied:
        status = "missing"
    elif missing:
        status = "partial"
    else:
        status = "complete"
    row = EvidenceCompletenessAssessment(
        person_id=person_id,
        policy_id=policy.id,
        policy_version=policy.policy_version,
        subject_type=subject_type,
        subject_id=subject_id,
        assessment_status=status,
        required_fields=required,
        satisfied_fields=satisfied,
        missing_fields=missing,
        field_evidence_json=json.dumps(normalized, ensure_ascii=False, sort_keys=True),
        evidence_ids=evidence_ids,
        rationale=rationale,
        assessment_basis="linked_source_coverage_only",
        semantic_sufficiency="not_automatically_verified",
        assessed_by_caregiver_id=caregiver_id,
    )
    try:
        db.add(row)
        db.commit()
        db.refresh(row)
    except Exception as exc:
        db.rollback()
        logger.exception("Evidence completeness assessment could not be persisted")
        raise HTTPException(status_code=503, detail="Completeness assessment could not be persisted") from exc
    return _completeness_assessment_response(row)


@router.get("/evidence-completeness/assessments/{subject_type}/{subject_id}")
def list_evidence_completeness_assessments(subject_type: str, subject_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    rows = db.query(EvidenceCompletenessAssessment).filter(
        EvidenceCompletenessAssessment.person_id == person_id,
        EvidenceCompletenessAssessment.subject_type == subject_type,
        EvidenceCompletenessAssessment.subject_id == subject_id,
    ).order_by(
        EvidenceCompletenessAssessment.assessed_at.asc(),
        EvidenceCompletenessAssessment.id.asc(),
    ).limit(500).all()
    return {
        "items": [_completeness_assessment_response(row) for row in rows],
        "bounded": True,
        "limit": 500,
        "interpretation_limit": "Assessment history is append-only and purpose-specific; linked source presence does not prove semantic sufficiency.",
    }


@router.get("/information-integrity/overview")
def get_information_integrity_overview(
    request: Request,
    limit: int = Query(default=1000, ge=1, le=5000),
    db: Session = Depends(get_db),
):
    """Return a read-only integrity overview for the authenticated care record.

    This endpoint never accepts a person selector from the caller. It does not
    resolve conflicts, promote assertions, or claim complete historical coverage.
    """
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    from app.services.information_integrity import build_information_integrity_overview

    try:
        return build_information_integrity_overview(db, person_id, limit=limit)
    except Exception:
        logger.exception(
            "Information integrity overview failed for authenticated care record"
        )
        raise HTTPException(
            status_code=503,
            detail="The care-record integrity assessment is temporarily unavailable. No complete or healthy status can be inferred.",
        )


@router.get("/information-integrity/history")
def get_information_integrity_history_as_of(
    request: Request,
    as_of: datetime = Query(..., description="Timezone-aware ISO timestamp for the historical view"),
    limit: int = Query(default=1000, ge=1, le=5000),
    db: Session = Depends(get_db),
):
    """Return partial, revision-backed historical states for the authenticated LCR."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise HTTPException(
            status_code=422,
            detail="as_of must include a timezone offset; no local timezone is inferred.",
        )
    from app.services.information_integrity import reconstruct_revision_backed_history_as_of

    try:
        return reconstruct_revision_backed_history_as_of(
            db, person_id, as_of, limit=limit
        )
    except Exception:
        logger.exception(
            "Revision-backed information history failed for authenticated care record"
        )
        raise HTTPException(
            status_code=503,
            detail="Revision-backed history is temporarily unavailable. No complete historical snapshot can be inferred.",
        )
