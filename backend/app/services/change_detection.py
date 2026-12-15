from datetime import datetime, timezone
import hashlib
import json
from decimal import Decimal, InvalidOperation
from math import isfinite
from typing import List, Optional, Dict, Any
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session, aliased
from app.models.care import CareEvent, Evidence, Correction
from app.models.change import Baseline, Change
from app.models.significance import SignificanceAssessment
from app.models.care_continuity import CareAssertion, EvidenceObservation, EvidenceReviewRecord
from app.services.assertion_currentness import load_current_assertion_ids, load_unresolved_dependent_ids
from app.models.collaboration import ConversationMessage, ConversationSession
from app.models.ai_output_governance import AIOutputLCRProposal
from app.models.capture_analysis import DocumentReviewEvent
from app.models.uncertainty import Contradiction, ContradictionResolutionEvent
from app.services.observation_coverage import assess_observation_coverage
from app.services.baseline import (
    build_baseline,
    compare_to_baseline,
    get_longitudinal_event_counts,
    _ensure_utc,
)
from app.core.change_enums import ChangeType, ChangeDirection, BaselineConfidence, SignificanceVerdict
from app.core.care_taxonomy import FUNCTIONAL_DOMAIN_REGISTRY_VERSION

from app.core.evidence_status import RETIRED_EVIDENCE_STATUSES, latest_unique_rows_by_scope


def _canonical_digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()


def _change_source_snapshot_fingerprint(
    db: Session,
    person_id: str,
    events: List[CareEvent],
    subject_type: str,
    subject_id: Optional[str],
) -> str:
    """Fingerprint every person-scoped source family that can change assessment meaning.

    The digest is used for idempotency/reassessment. It stores no source text and
    changes when an event, evidence record, structured observation, assertion,
    review decision, correction, or relevant conflict lineage changes.
    """
    event_ids = sorted({str(row.id) for row in events if row and row.id})
    evidence_ids = sorted({
        str(value)
        for row in events for value in (row.evidence_ids or [])
        if value
    })
    payload: Dict[str, Any] = {
        "algorithm_version": "care-change-source-snapshot-v3",
        "functional_domain_registry_version": FUNCTIONAL_DOMAIN_REGISTRY_VERSION,
        "person_id": str(person_id),
        "subject_type": str(subject_type),
        "subject_id": str(subject_id or ""),
        "events": [],
        "evidence": [],
        "evidence_observations": [],
        "care_assertions": [],
        "evidence_reviews": [],
        "document_reviews": [],
        "corrections": [],
        "contradictions": [],
        "contradiction_resolution_events": [],
    }

    for row in sorted(events, key=lambda item: str(item.id)):
        payload["events"].append({
            "id": str(row.id), "status": row.status, "event_type": row.event_type,
            "title_sha256": _canonical_digest(row.title or ""),
            "description_sha256": _canonical_digest(row.description or ""),
            "occurred_at": _ensure_utc(row.occurred_at).isoformat() if row.occurred_at else None,
            "occurred_at_precision": getattr(row, "occurred_at_precision", None),
            "occurred_at_timezone": getattr(row, "occurred_at_timezone", None),
            "recorded_at": _ensure_utc(row.recorded_at).isoformat() if row.recorded_at else None,
            "evidence_ids": sorted(str(value) for value in (row.evidence_ids or []) if value),
            "created_by_caregiver_id": row.created_by_caregiver_id,
        })

    if evidence_ids:
        for row in db.query(Evidence).filter(
            Evidence.person_id == person_id,
            Evidence.id.in_(evidence_ids),
        ).order_by(Evidence.id.asc()).all():
            payload["evidence"].append({
                "id": str(row.id), "status": row.evidence_status,
                "epistemic_status": row.epistemic_status,
                "source_text_sha256": _canonical_digest(row.source_text or ""),
                "occurred_at": _ensure_utc(row.occurred_at).isoformat() if row.occurred_at else None,
                "occurred_at_precision": row.occurred_at_precision,
                "ingested_at": _ensure_utc(row.ingested_at).isoformat() if row.ingested_at else None,
                "reported_by_caregiver_id": row.reported_by_caregiver_id,
                "uploaded_by_caregiver_id": row.uploaded_by_caregiver_id,
                "source_type": getattr(row, "source_type", None),
                "source_reference_sha256": _canonical_digest(getattr(row, "original_source_reference", None) or ""),
                "source_kind": getattr(row, "evidence_kind", None),
                "type": row.type,
                "reported_at": _ensure_utc(getattr(row, "reported_at", None)).isoformat() if getattr(row, "reported_at", None) else None,
                "collected_at": _ensure_utc(getattr(row, "collected_at", None)).isoformat() if getattr(row, "collected_at", None) else None,
                "time_provenance_sha256": _canonical_digest(getattr(row, "time_provenance", None) or ""),
            })
        for row in db.query(EvidenceObservation).filter(
            EvidenceObservation.person_id == person_id,
            EvidenceObservation.evidence_id.in_(evidence_ids),
        ).order_by(EvidenceObservation.id.asc()).all():
            payload["evidence_observations"].append({
                "id": str(row.id), "evidence_id": str(row.evidence_id),
                "supersedes_observation_id": row.supersedes_observation_id,
                "correction_rationale_sha256": _canonical_digest(row.correction_rationale or ""),
                "observation_kind": row.observation_kind,
                "epistemic_status": row.epistemic_status,
                "subject_label": row.subject_label, "attribute": row.attribute,
                "value_sha256": _canonical_digest(row.value_text or ""),
                "normalized_value_sha256": _canonical_digest(row.normalized_value or ""),
                "units": row.units, "context_sha256": _canonical_digest(row.context or ""),
                "source_passage_sha256": _canonical_digest(row.source_passage or ""),
                "source_span_start": row.source_span_start, "source_span_end": row.source_span_end,
                "occurred_at": _ensure_utc(row.occurred_at).isoformat() if row.occurred_at else None,
                "occurred_at_precision": row.occurred_at_precision,
                "occurred_at_timezone": row.occurred_at_timezone,
                "observed_at": _ensure_utc(row.observed_at).isoformat() if row.observed_at else None,
                "reported_at": _ensure_utc(row.reported_at).isoformat() if row.reported_at else None,
                "observer_label_sha256": _canonical_digest(row.observer_label or ""),
                "observer_caregiver_id": row.observer_caregiver_id,
                "observation_method": row.observation_method,
                "negated": row.negated, "hedge_marker": row.hedge_marker,
                "ambiguity_note_sha256": _canonical_digest(row.ambiguity_note or ""),
                "extraction_method": row.extraction_method,
                "extraction_version": row.extraction_version,
                "extraction_run_id": row.extraction_run_id,
                "created_by_caregiver_id": row.created_by_caregiver_id,
                "recorded_at": _ensure_utc(row.recorded_at).isoformat() if row.recorded_at else None,
            })
        assertion_source_predicates = []
        if event_ids:
            assertion_source_predicates.append(CareAssertion.source_event_id.in_(event_ids))
        assertion_source_predicates.extend(
            CareAssertion.evidence_ids.like(f'%"{evidence_id}"%')
            for evidence_id in evidence_ids
        )
        for row in db.query(CareAssertion).filter(
            CareAssertion.person_id == person_id,
            or_(*assertion_source_predicates),
        ).order_by(CareAssertion.id.asc()).all() if assertion_source_predicates else []:
            payload["care_assertions"].append({
                "id": str(row.id), "source_event_id": row.source_event_id,
                "subject_type": row.subject_type, "subject_id": row.subject_id,
                "field": row.field, "assertion_kind": row.assertion_kind,
                "asserted_value_sha256": _canonical_digest(row.asserted_value or ""),
                "source_label_sha256": _canonical_digest(row.source_label or ""),
                "source_text_sha256": _canonical_digest(row.source_text or ""),
                "source_context_sha256": _canonical_digest(row.source_context or {}),
                "source_conversation_id": row.source_conversation_id,
                "source_message_id": row.source_message_id,
                "source_proposal_id": row.source_proposal_id,
                "assertion_status": row.assertion_status, "epistemic_state": row.epistemic_state,
                "observed_at": _ensure_utc(row.observed_at).isoformat() if row.observed_at else None,
                "recorded_at": _ensure_utc(row.recorded_at).isoformat() if row.recorded_at else None,
                "created_by_caregiver_id": row.created_by_caregiver_id,
                "updated_by_caregiver_id": row.updated_by_caregiver_id,
                "evidence_ids": sorted(str(value) for value in (row.evidence_ids or [])),
            })
        for row in db.query(EvidenceReviewRecord).filter(
            EvidenceReviewRecord.person_id == person_id,
            EvidenceReviewRecord.evidence_id.in_(evidence_ids),
        ).order_by(EvidenceReviewRecord.id.asc()).all():
            payload["evidence_reviews"].append({
                "id": str(row.id), "evidence_id": str(row.evidence_id),
                "review_type": row.review_type, "outcome": row.outcome,
                "rationale_sha256": _canonical_digest(row.rationale or ""),
                "policy_version": row.policy_version,
                "criteria_sha256": _canonical_digest(row.criteria),
                "source_attribution_snapshot_sha256": _canonical_digest(row.source_attribution_snapshot or ""),
                "reviewed_by_caregiver_id": row.reviewed_by_caregiver_id,
                "request_fingerprint": row.request_fingerprint,
                "created_at": _ensure_utc(row.created_at).isoformat() if row.created_at else None,
            })
        for row in db.query(DocumentReviewEvent).filter(
            DocumentReviewEvent.person_id == person_id,
            DocumentReviewEvent.source_evidence_id.in_(evidence_ids),
        ).order_by(DocumentReviewEvent.id.asc()).all():
            payload["document_reviews"].append({
                "id": str(row.id), "analysis_id": str(row.analysis_id),
                "source_evidence_id": str(row.source_evidence_id),
                "candidate_index": row.candidate_index, "decision_version": row.decision_version,
                "decision": row.decision,
                "rationale_sha256": _canonical_digest(row.rationale or ""),
                "before_state_sha256": _canonical_digest(row.before_state),
                "after_state_sha256": _canonical_digest(row.after_state),
                "resulting_assertion_id": row.resulting_assertion_id,
                "caregiver_id": row.caregiver_id,
                "created_at": _ensure_utc(row.created_at).isoformat() if row.created_at else None,
            })
    assertion_ids = sorted({
        str(item["id"]) for item in payload["care_assertions"] if item.get("id")
    })
    correction_predicates = []
    if event_ids:
        correction_predicates.append(and_(
            Correction.target_type == "care_event",
            Correction.target_id.in_(event_ids),
        ))
    if evidence_ids:
        correction_predicates.append(and_(
            Correction.target_type == "evidence",
            Correction.target_id.in_(evidence_ids),
        ))
    if assertion_ids:
        correction_predicates.append(and_(
            Correction.target_type == "care_assertion",
            Correction.target_id.in_(assertion_ids),
        ))
    if correction_predicates:
        for row in db.query(Correction).filter(
            Correction.person_id == person_id,
            or_(*correction_predicates),
        ).order_by(Correction.created_at.asc(), Correction.id.asc()).all():
            payload["corrections"].append({
                "id": str(row.id), "target_type": row.target_type, "target_id": row.target_id,
                "processing_status": row.processing_status,
                "original_text_sha256": _canonical_digest(row.original_text or ""),
                "corrected_text_sha256": _canonical_digest(row.corrected_text or ""),
                "reason_sha256": _canonical_digest(row.reason or ""),
                "caregiver_id": str(row.caregiver_id),
                "created_at": _ensure_utc(row.created_at).isoformat() if row.created_at else None,
                "processed_at": _ensure_utc(row.processed_at).isoformat() if row.processed_at else None,
            })
    contradiction_rows = db.query(Contradiction).filter(
        Contradiction.person_id == person_id,
        Contradiction.subject_type == subject_type,
        Contradiction.subject_id == (subject_id or ""),
    ).order_by(Contradiction.id.asc()).all()
    contradiction_ids = []
    for row in contradiction_rows:
        contradiction_ids.append(str(row.id))
        payload["contradictions"].append({
            "id": str(row.id), "resolution_status": row.resolution_status,
            "description_sha256": _canonical_digest(row.description or ""),
            "resolution_notes_sha256": _canonical_digest(row.resolution_notes or ""),
            "resolution_scope_sha256": _canonical_digest(row.resolution_scope or ""),
            "unresolved_remainder_sha256": _canonical_digest(row.unresolved_remainder or ""),
            "evidence_ids": sorted(str(value) for value in (row.evidence_ids or [])),
            "source_assertion_ids": sorted(str(value) for value in (row.source_assertion_ids or [])),
            "updated_at": _ensure_utc(row.updated_at).isoformat() if row.updated_at else None,
        })
    if contradiction_ids:
        for row in db.query(ContradictionResolutionEvent).filter(
            ContradictionResolutionEvent.person_id == person_id,
            ContradictionResolutionEvent.contradiction_id.in_(contradiction_ids),
        ).order_by(ContradictionResolutionEvent.id.asc()).all():
            payload["contradiction_resolution_events"].append({
                "id": str(row.id), "contradiction_id": str(row.contradiction_id),
                "previous_status": row.previous_status, "new_status": row.new_status,
                "rationale_sha256": _canonical_digest(row.rationale or ""),
                "resolution_scope_sha256": _canonical_digest(row.resolution_scope or ""),
                "unresolved_remainder_sha256": _canonical_digest(row.unresolved_remainder or ""),
                "evidence_ids": sorted(str(value) for value in (row.evidence_ids or [])),
                "created_at": _ensure_utc(row.created_at).isoformat() if row.created_at else None,
            })
    return _canonical_digest(payload)


def _assess_change_coverage(
    db: Session,
    person_id: str,
    subject_type: str,
    subject_id: Optional[str],
    window_start: datetime,
    window_end: datetime,
) -> dict:
    """Assess coverage at the exact care-subject scope being compared.

    Domain-wide rows (subject_id NULL) and subject-specific rows are distinct
    ledgers. Never borrow a domain denominator for a narrower subject.
    """
    return assess_observation_coverage(
        db, person_id, subject_type, window_start, window_end, subject_id or None
    )

def detect_event_changes(
    db: Session,
    person_id: str,
    event_type: str,
    subject_id: Optional[str],
    reference_time: Optional[datetime] = None,
    min_persistence_days: int = 14,
) -> List[Change]:
    now = _ensure_utc(reference_time) or datetime.now(timezone.utc)
    pending_event_ids, event_ledger_established = load_unresolved_dependent_ids(
        db, person_id, "care_event"
    )
    pending_change_ids, change_ledger_established = load_unresolved_dependent_ids(
        db, person_id, "change"
    )
    if not event_ledger_established or not change_ledger_established or pending_event_ids:
        return []
    baseline = build_baseline(db, person_id, event_type, subject_id, now)
    if not baseline:
        # If all eligible source events were corrected or invalidated, there is
        # no baseline to rebuild. Retire prior machine-derived event assessments
        # rather than leaving claims active solely because the source disappeared.
        stale = (
            db.query(Change)
            .filter(
                Change.person_id == person_id,
                Change.id.notin_(sorted(pending_change_ids)),
                Change.subject_type == event_type,
                Change.subject_id == (subject_id or ""),
                Change.is_active.is_(True),
                Change.change_type.in_((
                    ChangeType.INCREASE, ChangeType.DECREASE,
                    ChangeType.EMERGENCE, ChangeType.RECURRENCE, ChangeType.PERSISTENCE,
                    ChangeType.CESSATION,
                )),
                Change.confirmation_status.in_(("detected", "awaiting_confirmation")),
            )
            .order_by(Change.created_at.asc(), Change.id.asc())
            .all()
        )
        for item in stale:
            item.is_active = False
            retirement_note = (
                " This assessment is no longer active because no eligible source events remain for reassessment. "
                "The historical assessment is retained; this does not establish what happened in the real world."
            )
            item.explanation = (item.explanation or "Longitudinal change assessment.") + retirement_note
            if item.significance_assessment_id:
                assessment = db.query(SignificanceAssessment).filter(
                    SignificanceAssessment.id == item.significance_assessment_id,
                    SignificanceAssessment.person_id == person_id,
                ).one_or_none()
                if assessment and assessment.is_active:
                    # Assessment payloads are immutable history. Only lifecycle
                    # state changes; the source retirement reason is recorded on
                    # the superseded Change and in the care-state revision log.
                    assessment.is_active = False
                    assessment.reassessment_reason = "source_evidence_no_longer_eligible"
        if stale:
            db.flush()
        return []
    counts = get_longitudinal_event_counts(db, person_id, event_type, subject_id, now)
    current_count = counts["current_window_count"]
    comparison = compare_to_baseline(baseline, current_count, 42)
    comparison["baseline_history_truncated"] = bool(counts.get("history_truncated"))
    comparison["minimum_persistence_days"] = max(1, int(min_persistence_days))
    current_window_start = counts["current_window_start"]
    baseline_coverage = _assess_change_coverage(
        db, person_id, event_type, subject_id, baseline.window_start, baseline.window_end
    )
    current_coverage = _assess_change_coverage(
        db, person_id, event_type, subject_id, current_window_start, now
    )
    comparison["baseline_coverage_status"] = baseline_coverage["coverage_status"]
    comparison["current_coverage_status"] = current_coverage["coverage_status"]
    comparison["baseline_coverage_fraction"] = baseline_coverage["coverage_fraction"]
    comparison["current_coverage_fraction"] = current_coverage["coverage_fraction"]
    comparison["baseline_coverage_has_records"] = bool(baseline_coverage["records"])
    comparison["current_coverage_has_records"] = bool(current_coverage["records"])
    comparison["baseline_coverage_limitations"] = list(baseline_coverage.get("limitations") or [])
    comparison["current_coverage_limitations"] = list(current_coverage.get("limitations") or [])
    # A rate comparison is defensible only when both windows are explicitly
    # covered. Missing coverage is unknown, not a measured zero and not proof
    # that reporting opportunities were equivalent.
    explicit_incomplete_coverage = any(
        has_records and status != "covered"
        for has_records, status in (
            (comparison["baseline_coverage_has_records"], comparison["baseline_coverage_status"]),
            (comparison["current_coverage_has_records"], comparison["current_coverage_status"]),
        )
    )
    changes = []
    # An event can be newly observed in the records without being a new
    # occurrence in real life. Call it an emergence only if the full baseline
    # interval was explicitly observed and no matching event was recorded there.
    if (
        baseline.event_count == 0
        and current_count > 0
        and not comparison.get("baseline_history_truncated", False)
    ):
        # Preserve the newly recorded event as a reviewable candidate even when
        # historical coverage is unknown. The candidate must describe the first
        # appearance in available records, not assert that the event began now.
        baseline_state = (
            "No comparable prior events were recorded in the explicitly covered baseline window"
            if comparison.get("baseline_coverage_status") == "covered"
            else (
                "No comparable prior events were returned; baseline observation coverage is "
                f"{comparison.get('baseline_coverage_status', 'unknown')}, so absence cannot be inferred"
            )
        )
        change = _create_change(
            db=db,
            person_id=person_id,
            subject_type=event_type,
            subject_id=subject_id or "",
            change_type=ChangeType.EMERGENCE,
            change_direction=ChangeDirection.INCREASING,
            previous_state=baseline_state,
            current_state=f"{current_count} event(s) recorded in the current observation window",
            # A zero prior count is defensible only when the baseline was
            # explicitly covered. Otherwise the prior count is unknown, not zero.
            previous_count=(
                0 if comparison.get("baseline_coverage_status") == "covered" else None
            ),
            current_count=current_count,
            baseline_id=baseline.id,
            baseline=baseline,
            comparison=comparison,
            events=counts["recent_events"],
            now=now,
        )
        changes.append(change)
    elif (
        comparison.get("baseline_coverage_status") == "covered"
        and comparison.get("current_coverage_status") == "covered"
        and baseline.event_count > 0
        and comparison.get("frequency_delta") is not None
        and comparison["frequency_delta"] > 0
    ):
        # A higher normalized rate is a change claim only when both windows have
        # explicit complete observation coverage. Otherwise fewer/more records
        # may reflect reporting opportunity rather than an occurrence-rate change.
        # Significance assessment has no universal percentage threshold.
        change = _create_change(
            db=db,
            person_id=person_id,
            subject_type=event_type,
            subject_id=subject_id or "",
            change_type=ChangeType.INCREASE,
            change_direction=ChangeDirection.INCREASING,
            previous_state=(
                f"{comparison['baseline_frequency_per_period']:.3f} events per 30 days "
                f"over {comparison['baseline_window_days']} calendar days"
            ),
            current_state=(
                f"{current_count} events over {comparison['current_window_days']} calendar days "
                f"({(current_count / (comparison['current_window_days'] / 30.0)):.3f} per 30 days)"
            ),
            previous_count=baseline.event_count,
            current_count=current_count,
            baseline_id=baseline.id,
            baseline=baseline,
            comparison=comparison,
            events=counts["recent_events"],
            now=now,
        )
        changes.append(change)
    elif (
        current_count == 0
        and baseline.event_count >= 2
        and baseline.is_stable is True
        and baseline.history_completeness == "complete"
        and not comparison.get("baseline_history_truncated", False)
        and comparison.get("baseline_coverage_status") == "covered"
        and comparison.get("current_coverage_status") == "covered"
        and len(baseline.evidence_ids or []) == baseline.event_count
    ):
        # A previously recurring pattern with no events in a fully covered
        # current window can support a cessation candidate. It is not a
        # caregiver-confirmed resolution and must remain reviewable.
        baseline_events = (
            db.query(CareEvent)
            .filter(
                CareEvent.person_id == person_id,
                CareEvent.id.in_(baseline.evidence_ids),
            )
            .order_by(CareEvent.occurred_at.asc(), CareEvent.id.asc())
            .all()
        )
        if len(baseline_events) == baseline.event_count:
            change = _create_change(
                db=db,
                person_id=person_id,
                subject_type=event_type,
                subject_id=subject_id or "",
                change_type=ChangeType.CESSATION,
                change_direction=ChangeDirection.DECREASING,
                previous_state=(
                    f"{baseline.event_count} events recorded across "
                    f"{comparison['baseline_window_days']} calendar days"
                ),
                current_state=(
                    "No matching events recorded during the fully covered current observation window"
                ),
                previous_count=baseline.event_count,
                current_count=0,
                baseline_id=baseline.id,
                baseline=baseline,
                comparison=comparison,
                events=baseline_events,
                now=now,
            )
            changes.append(change)
    elif (
        current_count > 0
        and baseline.event_count > 0
        and comparison.get("frequency_delta") is not None
        and comparison["frequency_delta"] < 0
        and comparison.get("baseline_coverage_status") == "covered"
        and comparison.get("current_coverage_status") == "covered"
    ):
        # A lower recorded rate is a decrease candidate only when both windows
        # have explicit complete observation coverage. Without this proof, fewer
        # records may reflect less observation rather than an actual decrease.
        current_frequency = current_count / (comparison["current_window_days"] / 30.0)
        change = _create_change(
            db=db,
            person_id=person_id,
            subject_type=event_type,
            subject_id=subject_id or "",
            change_type=ChangeType.DECREASE,
            change_direction=ChangeDirection.DECREASING,
            previous_state=(
                f"{comparison['baseline_frequency_per_period']:.3f} events per 30 days "
                f"over {comparison['baseline_window_days']} calendar days"
            ),
            current_state=(
                f"{current_count} events over {comparison['current_window_days']} calendar days "
                f"({current_frequency:.3f} per 30 days)"
            ),
            previous_count=baseline.event_count,
            current_count=current_count,
            baseline_id=baseline.id,
            baseline=baseline,
            comparison=comparison,
            events=counts["recent_events"],
            now=now,
        )
        changes.append(change)
    # An empty current window is not evidence that a previously observed event
    # stopped. Without explicit observation-coverage data, do not infer cessation.
    if not changes and current_count >= 2:
        recent_events = counts["recent_events"]
        if len(recent_events) >= 2:
            first_event = min(
                recent_events,
                key=lambda event: _ensure_utc(event.occurred_at) or datetime.max.replace(tzinfo=timezone.utc),
            )
            last_event = max(
                recent_events,
                key=lambda event: _ensure_utc(event.occurred_at) or datetime.min.replace(tzinfo=timezone.utc),
            )
            first_at = _ensure_utc(first_event.occurred_at)
            last_at = _ensure_utc(last_event.occurred_at)
            span_days = (last_at - first_at).days if first_at and last_at else 10**9
            if span_days <= 42:
                persistence_threshold_days = max(1, int(min_persistence_days))
                persistence_established = span_days >= persistence_threshold_days
                detected_type = (
                    ChangeType.PERSISTENCE if persistence_established
                    else ChangeType.RECURRENCE
                )
                change = _create_change(
                    db=db,
                    person_id=person_id,
                    subject_type=event_type,
                    subject_id=subject_id or "",
                    change_type=detected_type,
                    change_direction=(
                        ChangeDirection.UNKNOWN if persistence_established
                        else ChangeDirection.INCREASING
                    ),
                    previous_state=(
                        f"{baseline.event_count} events in baseline window"
                        if not comparison.get("baseline_history_truncated", False)
                        else "Baseline event count unavailable because eligible source history was truncated"
                    ),
                    current_state=(
                        f"{current_count} separate reports across {span_days:.1f} days; "
                        f"minimum persistence threshold {persistence_threshold_days} days"
                        if persistence_established
                        else f"{current_count} events clustered within {span_days:.1f} days; "
                        f"below the {persistence_threshold_days}-day persistence threshold"
                    ),
                    previous_count=(
                        baseline.event_count
                        if not comparison.get("baseline_history_truncated", False)
                        else None
                    ),
                    current_count=current_count,
                    baseline_id=baseline.id,
                    baseline=baseline,
                    comparison=comparison,
                    events=recent_events,
                    now=now,
                )
                changes.append(change)

    # Source evidence and coverage are append-only, but derived assessments can
    # become stale when an event is corrected/invalidated or coverage conflicts
    # arrive. Retain the historical row, but do not keep unsupported machine
    # findings active. Caregiver decisions are never silently rewritten.
    current_change_types = {change.change_type for change in changes}
    stale_candidates = (
        db.query(Change)
        .filter(
            Change.person_id == person_id,
            Change.subject_type == event_type,
            Change.subject_id == (subject_id or ""),
            Change.is_active.is_(True),
            Change.change_type.in_((
                ChangeType.INCREASE, ChangeType.DECREASE,
                ChangeType.EMERGENCE, ChangeType.RECURRENCE, ChangeType.PERSISTENCE,
                ChangeType.CESSATION,
            )),
            Change.confirmation_status.in_(("detected", "awaiting_confirmation")),
        )
        .order_by(Change.created_at.asc(), Change.id.asc())
        .all()
    )
    current_event_ids = {event.id for event in counts["recent_events"]}
    current_event_times = {
        _ensure_utc(event.occurred_at)
        for event in counts["recent_events"]
        if _ensure_utc(event.occurred_at) is not None
    }
    recurrence_span_days = (
        (max(current_event_times) - min(current_event_times)).total_seconds() / 86400.0
        if len(current_event_times) >= 2 else None
    )
    for stale in stale_candidates:
        if stale.change_type in current_change_types:
            continue
        still_supported = False
        if stale.change_type in (ChangeType.INCREASE, ChangeType.DECREASE):
            coverage_is_complete = (
                comparison.get("baseline_coverage_status") == "covered"
                and comparison.get("current_coverage_status") == "covered"
                and not comparison.get("baseline_history_truncated", False)
                and baseline.event_count > 0
            )
            rate_delta = comparison.get("frequency_delta")
            still_supported = bool(
                coverage_is_complete
                and rate_delta is not None
                and (
                    (stale.change_type == ChangeType.INCREASE and rate_delta > 0)
                    or (stale.change_type == ChangeType.DECREASE and rate_delta < 0)
                )
            )
        elif stale.change_type == ChangeType.EMERGENCE:
            still_supported = bool(
                stale.evidence_ids
                and set(stale.evidence_ids).issubset(current_event_ids)
                and current_count > 0
                and baseline.event_count == 0
                and not comparison.get("baseline_history_truncated", False)
            )
        elif stale.change_type == ChangeType.CESSATION:
            still_supported = bool(
                current_count == 0
                and baseline.event_count >= 2
                and baseline.is_stable is True
                and baseline.history_completeness == "complete"
                and not comparison.get("baseline_history_truncated", False)
                and comparison.get("baseline_coverage_status") == "covered"
                and comparison.get("current_coverage_status") == "covered"
                and set(stale.evidence_ids or []) == set(baseline.evidence_ids or [])
            )
        elif stale.change_type in (ChangeType.RECURRENCE, ChangeType.PERSISTENCE):
            span_is_supported = (
                recurrence_span_days is not None
                and recurrence_span_days <= 42
                and (
                    recurrence_span_days >= max(1, int(min_persistence_days))
                    if stale.change_type == ChangeType.PERSISTENCE
                    else recurrence_span_days < max(1, int(min_persistence_days))
                )
            )
            still_supported = bool(
                stale.evidence_ids
                and set(stale.evidence_ids).issubset(current_event_ids)
                and current_count >= 2
                and span_is_supported
            )
        if still_supported:
            continue
        stale.is_active = False
        stale.explanation = (
            (stale.explanation or "Longitudinal change assessment.")
            + " This assessment is no longer active: reassessment could not reproduce its claim from the currently eligible source events and observation coverage. The historical assessment is retained; retirement does not prove that the real-world event stopped."
        )
    if stale_candidates:
        db.flush()
    return changes


def _create_change(
    db: Session,
    person_id: str,
    subject_type: str,
    subject_id: str,
    change_type: ChangeType,
                 change_direction: ChangeDirection,
                 previous_state: str,
                 current_state: str,
                 previous_count: Optional[int],
                 current_count: int,
                 baseline_id: Optional[str],
                 baseline: Optional[Baseline],
                 comparison: Dict[str, Any],
                 events: List[CareEvent],
                 now: datetime,
) -> Change:
    if change_type == ChangeType.PERSISTENCE:
        explanation = (
            f"Reports of {subject_type} were recorded across at least "
            f"{max(1, int(comparison.get('minimum_persistence_days', 14)))} days. "
            f"{current_state}. This establishes persistence in the available records only; "
            "it does not prove the issue was continuously present between reports, its cause, "
            "or its current clinical state. Caregiver review is required."
        )
    elif change_type == ChangeType.CESSATION:
        explanation = (
            f"No matching {subject_type} events were recorded during a fully covered current observation window. "
            f"Previously recorded: {previous_state}. Current observation: {current_state}. "
            "This is a cessation candidate for caregiver review, not proof that the underlying issue has resolved. "
            "The linked source events establish the earlier recorded pattern; the coverage record supports the observation interval."
        )
    elif change_type == ChangeType.EMERGENCE:
        explanation = (
            f"{subject_type} was first observed in the available records; this is not a claim about onset. "
            f"{current_state}. {previous_state}. "
            f"Baseline observation coverage: {comparison.get('baseline_coverage_status', 'unknown')}; "
            "a missing prior record does not establish that the event was absent before the current window. "
            "Interpretation of event significance remains separate from the evidence for a longitudinal rate change."
        )
    else:
        explanation = (
            f"{subject_type} was assessed against its recorded baseline. "
            f"Previous state: {previous_state}. Current state: {current_state}. "
            f"Current count: {current_count}. "
            f"Baseline count: {comparison.get('baseline_event_count', 'unknown')}. "
            "Rates describe recorded events only and do not establish causation. "
            f"Baseline observation coverage: {comparison.get('baseline_coverage_status', 'unknown')}; "
            f"current observation coverage: {comparison.get('current_coverage_status', 'unknown')}. "
            "Unknown or incomplete coverage limits interpretation of the true occurrence rate."
        )
    for limitation_key in (
        "baseline_coverage_limitations",
        "current_coverage_limitations",
        "coverage_limitations",
    ):
        limitations = comparison.get(limitation_key)
        if not isinstance(limitations, list):
            continue
        for limitation in limitations:
            text = str(limitation or "").strip()
            if text and text not in explanation:
                explanation += " " + text
    relative_change = comparison.get("relative_change_percent")
    if isinstance(relative_change, (int, float)) and isfinite(relative_change):
        explanation += f" Relative change: {relative_change:.1f}%."
    elif relative_change is not None:
        explanation += (
            " Relative change is undefined because the baseline rate was zero; "
            "absolute recorded event counts are shown instead."
        )
    # Source observations and the baseline are separate provenance objects.
    # Keep only actual care-event IDs in evidence_ids; baseline_id already has its
    # own foreign-key field. This also makes repeated assessments idempotent.
    evidence_ids = sorted({e.id for e in events if e.id})
    dated_event_times = [
        _ensure_utc(event.occurred_at)
        for event in events
        if event.occurred_at is not None
        and (getattr(event, "occurred_at_precision", None) or "unknown") in ("exact", "date")
    ]
    distinct_event_dates = sorted({value.date() for value in dated_event_times if value is not None})
    persistence_days = (
        (distinct_event_dates[-1] - distinct_event_dates[0]).days
        if len(distinct_event_dates) >= 2 else None
    )
    persistence_threshold_days = max(1, int(comparison.get("minimum_persistence_days", 14)))
    is_persistent = (
        persistence_days >= persistence_threshold_days
        if persistence_days is not None else None
    )
    # Persist only temporal facts directly supported by eligible, dated source
    # events. The span is not an onset date and does not imply continuous presence.
    first_observed_at = min(dated_event_times) if dated_event_times else None
    last_observed_at = max(dated_event_times) if dated_event_times else None
    related_observation_count = len(evidence_ids)
    allowed_reported_timings = {
        "sudden", "gradual", "intermittent", "recurring", "persistent", "unknown",
    }
    reported_timing = comparison.get("reported_timing")
    if reported_timing not in allowed_reported_timings:
        reported_timing = None
    normalized_subject_id = subject_id or ""
    existing = (
        db.query(Change)
        .filter(
            Change.person_id == person_id,
            Change.subject_type == subject_type,
            Change.subject_id == normalized_subject_id,
            Change.change_type == change_type,
            Change.is_active.is_(True),
        )
        .order_by(Change.created_at.desc())
        .all()
    )
    evidence_signature = set(evidence_ids)
    source_snapshot_fingerprint = _change_source_snapshot_fingerprint(
        db, person_id, events, subject_type, subject_id
    )

    def same_assessment_provenance(candidate: Change) -> bool:
        # An unchanged source snapshot must still be reassessed when the scoring
        # algorithm changes. Otherwise the idempotency fast path would preserve
        # an old assessment version indefinitely after a code upgrade.
        from app.services.significance import SIGNIFICANCE_ALGORITHM_VERSION
        if not candidate.significance_assessment_id:
            return False
        prior_assessment = db.query(SignificanceAssessment).filter(
            SignificanceAssessment.id == candidate.significance_assessment_id,
            SignificanceAssessment.person_id == person_id,
        ).one_or_none()
        if (
            prior_assessment is None
            or prior_assessment.algorithm_version != SIGNIFICANCE_ALGORITHM_VERSION
        ):
            return False

        # Coverage is part of the assessment, not merely explanatory metadata.
        # A later coverage record can change whether the same event counts support
        # a comparable rate. Do not return a stale assessment just because its
        # event IDs and raw count have not changed.
        comparisons = (
            ("baseline_coverage_status", comparison.get("baseline_coverage_status")),
            ("current_coverage_status", comparison.get("current_coverage_status")),
            ("baseline_coverage_fraction", comparison.get("baseline_coverage_fraction")),
            ("current_coverage_fraction", comparison.get("current_coverage_fraction")),
            ("persistence_days", persistence_days),
            ("is_persistent", is_persistent),
            ("related_observation_count", related_observation_count),
            ("first_observed_at", first_observed_at),
            ("last_observed_at", last_observed_at),
            ("reported_timing", reported_timing),
        )
        for field, expected in comparisons:
            actual = getattr(candidate, field, None)
            if field in {"first_observed_at", "last_observed_at"}:
                if (_ensure_utc(actual) if actual is not None else None) != (
                    _ensure_utc(expected) if expected is not None else None
                ):
                    return False
            elif isinstance(actual, (float, int)) and isinstance(expected, (float, int)):
                # Window endpoints move with reference_time. Ignore tiny fraction
                # drift caused only by request-time movement; a status transition
                # (unknown -> covered) or meaningful coverage change still rebuilds.
                if abs(float(actual) - float(expected)) > 1e-6:
                    return False
            elif actual != expected:
                return False
        # A newly derived baseline ID alone is not a semantic change. Compare the
        # rendered baseline/current states instead, which include the actual
        # measurements and denominators that explain the assessment.
        return (
            candidate.previous_state == previous_state
            and candidate.current_state == current_state
            and candidate.source_snapshot_fingerprint == source_snapshot_fingerprint
        )

    for candidate in existing:
        if (
            candidate.current_count == current_count
            and set(candidate.evidence_ids or []) == evidence_signature
            and same_assessment_provenance(candidate)
        ):
            # Identical evidence, measurements, and assessment provenance remain idempotent.
            return candidate
        if (
            not evidence_signature
            and candidate.created_at is not None
            and same_assessment_provenance(candidate)
        ):
            created_at = _ensure_utc(candidate.created_at)
            if created_at is not None and (now - created_at).days < 1:
                return candidate

    magnitude = comparison.get("relative_change_percent")
    if magnitude is not None and magnitude == float("inf"):
        # An unbounded relative change is not a measured finite magnitude.
        magnitude = None
    change = Change(
        person_id=person_id,
        subject_type=subject_type,
        subject_id=subject_id,
        change_type=change_type,
        change_direction=change_direction,
        previous_state=previous_state,
        current_state=current_state,
        magnitude=magnitude,
        previous_count=previous_count,
        current_count=current_count,
        baseline_id=baseline_id,
        comparison_window_start=comparison.get("current_window_start"),
        comparison_window_end=comparison.get("current_window_end"),
        persistence_days=persistence_days,
        is_persistent=is_persistent,
        related_observation_count=related_observation_count,
        first_observed_at=first_observed_at,
        last_observed_at=last_observed_at,
        reported_timing=reported_timing,
        confidence=None,
        baseline_coverage_status=comparison.get("baseline_coverage_status"),
        current_coverage_status=comparison.get("current_coverage_status"),
        baseline_coverage_fraction=comparison.get("baseline_coverage_fraction"),
        current_coverage_fraction=comparison.get("current_coverage_fraction"),
        evidence_ids=evidence_ids,
        source_snapshot_fingerprint=source_snapshot_fingerprint,
        explanation=explanation,
        time_provenance=f"detected_at:{now.isoformat()}",
    )
    db.add(change)
    db.flush()

    # When new evidence changes an active assessment, retain the previous record
    # as history and explicitly link it to the replacement. Never leave two active
    # assessments for the same person/domain/subject/change type.
    for candidate in existing:
        candidate.is_active = False
        candidate.superseded_by_change_id = change.id
    if existing:
        db.flush()

    from app.services.significance import assess_change
    replacement_assessment = assess_change(db, change, baseline, comparison, events, now)
    replacement_assessment.reassessment_reason = (
        "source_evidence_changed" if existing else "initial_assessment"
    )
    for candidate in existing:
        if not candidate.significance_assessment_id:
            continue
        prior_assessment = db.query(SignificanceAssessment).filter(
            SignificanceAssessment.id == candidate.significance_assessment_id,
            SignificanceAssessment.person_id == person_id,
        ).with_for_update().one_or_none()
        if prior_assessment and prior_assessment.id != replacement_assessment.id:
            prior_assessment.is_active = False
            prior_assessment.superseded_by_assessment_id = replacement_assessment.id
            prior_assessment.reassessment_reason = "superseded_by_source_evidence_change"
    db.flush()
    return change


def _calculate_change_confidence(comparison: Dict[str, Any], event_count: int) -> Optional[float]:
    # Heuristic weights are not a calibrated probability; keep confidence unknown.
    return None

def _assertion_dependency_snapshots(
    db: Session,
    person_id: str,
    assertions: List[CareAssertion],
) -> tuple[Dict[str, Dict[str, Any]], set[str]]:
    """Resolve the full persisted source chain for time-bound assertions.

    Returns one digest-ready snapshot per assertion and the IDs whose source
    lineage is still eligible. A missing/withdrawn evidence or missing source
    event cannot continue supporting an active transition.
    """
    proposal_ids = sorted({
        str(row.source_proposal_id)
        for row in assertions if row.source_proposal_id
    })
    proposals = {
        str(row.id): row
        for row in db.query(AIOutputLCRProposal).filter(
            AIOutputLCRProposal.person_id == person_id,
            AIOutputLCRProposal.id.in_(proposal_ids),
        ).all()
    } if proposal_ids else {}

    event_ids = {
        str(row.source_event_id)
        for row in assertions if row.source_event_id
    }
    evidence_ids = {
        str(value)
        for row in assertions
        for value in (row.evidence_ids or [])
        if value
    }
    message_ids = {
        str(row.source_message_id)
        for row in assertions if row.source_message_id
    }
    for proposal in proposals.values():
        proposal_events = proposal.source_event_ids_json or []
        proposal_evidence = proposal.source_evidence_ids_json or []
        if isinstance(proposal_events, str):
            try:
                proposal_events = json.loads(proposal_events)
            except (TypeError, ValueError):
                proposal_events = []
        if isinstance(proposal_evidence, str):
            try:
                proposal_evidence = json.loads(proposal_evidence)
            except (TypeError, ValueError):
                proposal_evidence = []
        if isinstance(proposal_events, (list, tuple, set)):
            event_ids.update(str(value) for value in proposal_events if value)
        if isinstance(proposal_evidence, (list, tuple, set)):
            evidence_ids.update(str(value) for value in proposal_evidence if value)
        if proposal.source_message_id:
            message_ids.add(str(proposal.source_message_id))

    event_ids = sorted(event_ids)
    events = {
        str(row.id): row
        for row in db.query(CareEvent).filter(
            CareEvent.person_id == person_id,
            CareEvent.id.in_(event_ids),
        ).all()
    } if event_ids else {}

    evidence_ids = {str(value) for value in evidence_ids if value}
    evidence = {
        str(row.id): row
        for row in db.query(Evidence).filter(
            Evidence.person_id == person_id,
            Evidence.id.in_(sorted(evidence_ids)),
        ).all()
    } if evidence_ids else {}

    message_rows = db.query(ConversationMessage, ConversationSession).join(
        ConversationSession,
        ConversationSession.id == ConversationMessage.session_id,
    ).filter(
        ConversationSession.person_id == person_id,
        ConversationMessage.id.in_(sorted(message_ids or {"__none__"})),
    ).all() if message_ids else []
    messages = {
        str(message.id): (message, conversation)
        for message, conversation in message_rows
    }
    evidence = {
        str(row.id): row
        for row in db.query(Evidence).filter(
            Evidence.person_id == person_id,
            Evidence.id.in_(sorted(evidence_ids)),
        ).all()
    } if evidence_ids else {}

    observations = db.query(EvidenceObservation).filter(
        EvidenceObservation.person_id == person_id,
        EvidenceObservation.evidence_id.in_(sorted(evidence_ids)),
    ).order_by(EvidenceObservation.id.asc()).all() if evidence_ids else []
    reviews = db.query(EvidenceReviewRecord).filter(
        EvidenceReviewRecord.person_id == person_id,
        EvidenceReviewRecord.evidence_id.in_(sorted(evidence_ids)),
    ).order_by(EvidenceReviewRecord.id.asc()).all() if evidence_ids else []
    document_reviews = db.query(DocumentReviewEvent).filter(
        DocumentReviewEvent.person_id == person_id,
        DocumentReviewEvent.source_evidence_id.in_(sorted(evidence_ids)),
    ).order_by(
        DocumentReviewEvent.analysis_id.asc(),
        DocumentReviewEvent.candidate_index.asc(),
        DocumentReviewEvent.decision_version.asc(),
        DocumentReviewEvent.id.asc(),
    ).all() if evidence_ids else []
    assertion_ids = sorted(str(row.id) for row in assertions if row.id)
    assertion_corrections = db.query(Correction).filter(
        Correction.person_id == person_id,
        Correction.target_type == "care_assertion",
        Correction.target_id.in_(assertion_ids),
    ).order_by(Correction.created_at.asc(), Correction.id.asc()).all() if assertion_ids else []
    corrections_by_assertion: Dict[str, list[dict[str, Any]]] = {}
    for row in assertion_corrections:
        corrections_by_assertion.setdefault(str(row.target_id), []).append({
            "id": str(row.id),
            "processing_status": row.processing_status,
            "original_text_sha256": _canonical_digest(row.original_text or ""),
            "corrected_text_sha256": _canonical_digest(row.corrected_text or ""),
            "reason_sha256": _canonical_digest(row.reason or ""),
            "caregiver_id": str(row.caregiver_id),
            "created_at": _ensure_utc(row.created_at).isoformat() if row.created_at else None,
            "processed_at": _ensure_utc(row.processed_at).isoformat() if row.processed_at else None,
        })

    assertion_scopes = sorted({
        (str(row.subject_type), str(row.subject_id), str(row.field))
        for row in assertions
    })
    contradiction_predicates = [
        and_(
            Contradiction.subject_type == subject_type,
            Contradiction.subject_id == subject_id,
            Contradiction.field == field,
        )
        for subject_type, subject_id, field in assertion_scopes
    ]
    contradictions = db.query(Contradiction).filter(
        Contradiction.person_id == person_id,
        or_(*contradiction_predicates),
    ).order_by(Contradiction.id.asc()).all() if contradiction_predicates else []
    contradiction_ids = [str(row.id) for row in contradictions]
    resolution_events = db.query(ContradictionResolutionEvent).filter(
        ContradictionResolutionEvent.person_id == person_id,
        ContradictionResolutionEvent.contradiction_id.in_(contradiction_ids),
    ).order_by(
        ContradictionResolutionEvent.contradiction_id.asc(),
        ContradictionResolutionEvent.created_at.asc(),
        ContradictionResolutionEvent.id.asc(),
    ).all() if contradiction_ids else []
    resolutions_by_contradiction: Dict[str, list[dict[str, Any]]] = {}
    for row in resolution_events:
        resolutions_by_contradiction.setdefault(str(row.contradiction_id), []).append({
            "id": str(row.id),
            "previous_status": row.previous_status,
            "new_status": row.new_status,
            "rationale_sha256": _canonical_digest(row.rationale or ""),
            "resolution_scope_sha256": _canonical_digest(row.resolution_scope or ""),
            "unresolved_remainder_sha256": _canonical_digest(row.unresolved_remainder or ""),
            "evidence_ids": sorted(str(value) for value in (row.evidence_ids or [])),
            "created_at": _ensure_utc(row.created_at).isoformat() if row.created_at else None,
        })

    observations_by_evidence: Dict[str, list[dict[str, Any]]] = {}
    for row in observations:
        observations_by_evidence.setdefault(str(row.evidence_id), []).append({
            "id": str(row.id),
            "supersedes_observation_id": row.supersedes_observation_id,
            "correction_rationale_sha256": _canonical_digest(row.correction_rationale or ""),
            "kind": row.observation_kind,
            "epistemic_status": row.epistemic_status,
            "subject": row.subject_label,
            "attribute": row.attribute,
            "normalized_value_sha256": _canonical_digest(row.normalized_value or ""),
            "value_sha256": _canonical_digest(row.value_text or ""),
            "units": row.units,
            "occurred_at": _ensure_utc(row.occurred_at).isoformat() if row.occurred_at else None,
            "occurred_at_precision": row.occurred_at_precision,
            "observed_at": _ensure_utc(row.observed_at).isoformat() if row.observed_at else None,
            "reported_at": _ensure_utc(row.reported_at).isoformat() if row.reported_at else None,
            "source_passage_sha256": _canonical_digest(row.source_passage or ""),
            "source_span": [row.source_span_start, row.source_span_end],
            "negated": row.negated,
            "hedge_marker": row.hedge_marker,
            "ambiguity_note_sha256": _canonical_digest(row.ambiguity_note or ""),
            "extraction_method": row.extraction_method,
            "extraction_version": row.extraction_version,
            "extraction_run_id": row.extraction_run_id,
            "recorded_at": _ensure_utc(row.recorded_at).isoformat() if row.recorded_at else None,
        })

    reviews_by_evidence: Dict[str, list[dict[str, Any]]] = {}
    for row in reviews:
        reviews_by_evidence.setdefault(str(row.evidence_id), []).append({
            "id": str(row.id),
            "review_type": row.review_type,
            "outcome": row.outcome,
            "rationale_sha256": _canonical_digest(row.rationale or ""),
            "criteria_sha256": _canonical_digest(row.criteria or []),
            "policy_version": row.policy_version,
            "source_attribution_sha256": _canonical_digest(row.source_attribution_snapshot or ""),
            "reviewed_by": row.reviewed_by_caregiver_id,
            "request_fingerprint": row.request_fingerprint,
            "created_at": _ensure_utc(row.created_at).isoformat() if row.created_at else None,
        })
    latest_evidence_reviews, ambiguous_evidence_review_scopes = latest_unique_rows_by_scope(
        reviews, ("evidence_id", "review_type"), "created_at"
    )

    document_reviews_by_evidence: Dict[str, list[dict[str, Any]]] = {}
    document_decision_history: Dict[tuple[str, int], list[DocumentReviewEvent]] = {}
    for row in document_reviews:
        evidence_key = str(row.source_evidence_id)
        document_reviews_by_evidence.setdefault(evidence_key, []).append({
            "id": str(row.id),
            "analysis_id": str(row.analysis_id),
            "candidate_index": row.candidate_index,
            "decision_version": row.decision_version,
            "decision": row.decision,
            "before_state_sha256": _canonical_digest(row.before_state),
            "after_state_sha256": _canonical_digest(row.after_state),
            "rationale_sha256": _canonical_digest(row.rationale or ""),
            "resulting_assertion_id": row.resulting_assertion_id,
            "created_at": _ensure_utc(row.created_at).isoformat() if row.created_at else None,
        })
        document_decision_history.setdefault(
            (str(row.analysis_id), int(row.candidate_index)), []
        ).append(row)

    # A later correction/rejection can have no resulting_assertion_id of its
    # own. Associate the latest decision with every assertion previously
    # produced by that same candidate, otherwise an earlier accepted claim
    # could remain eligible after its candidate was subsequently rejected.
    latest_document_decisions: Dict[str, tuple[datetime, str]] = {}
    ambiguous_document_assertion_ids: set[str] = set()
    latest_document_rows, ambiguous_document_scopes = latest_unique_rows_by_scope(
        document_reviews, ("analysis_id", "candidate_index"), "decision_version"
    )
    for candidate_key, candidate_events in document_decision_history.items():
        latest = latest_document_rows.get(candidate_key)
        for historical in candidate_events:
            if not historical.resulting_assertion_id:
                continue
            assertion_key = str(historical.resulting_assertion_id)
            if candidate_key in ambiguous_document_scopes or latest is None:
                ambiguous_document_assertion_ids.add(assertion_key)
                continue
            decision_time = _ensure_utc(latest.created_at)
            if decision_time is None:
                ambiguous_document_assertion_ids.add(assertion_key)
                continue
            latest_document_decisions[assertion_key] = (
                decision_time, str(latest.decision)
            )

    def conflict_matches_assertion(
        conflict: Contradiction,
        assertion: CareAssertion,
        source_event: Optional[CareEvent],
    ) -> bool:
        explicit_links = {str(value) for value in (conflict.source_assertion_ids or [])}
        if str(assertion.id) in explicit_links:
            return True
        if (
            str(conflict.subject_type) != str(assertion.subject_type)
            or str(conflict.subject_id) != str(assertion.subject_id)
            or str(conflict.field) != str(assertion.field)
        ):
            return False
        if conflict.event_id:
            return bool(source_event and str(source_event.id) == str(conflict.event_id))
        conflict_context = str(conflict.context_key or "").strip().casefold()
        assertion_context = assertion.source_context if isinstance(assertion.source_context, dict) else {}
        assertion_context_key = str(assertion_context.get("context_key") or "").strip().casefold()
        if conflict_context and assertion_context_key and conflict_context != assertion_context_key:
            return False
        assertion_time = _ensure_utc(assertion.observed_at) or _ensure_utc(
            source_event.occurred_at if source_event is not None else None
        )
        conflict_start = _ensure_utc(conflict.effective_from)
        conflict_end = _ensure_utc(conflict.effective_to)
        if assertion_time is not None:
            if conflict_start is not None and assertion_time < conflict_start:
                return False
            if conflict_end is not None and assertion_time > conflict_end:
                return False
        # Missing/ambiguous time or context cannot prove the records are
        # disjoint, so retain the conservative same-field conflict gate.
        return True

    snapshots: Dict[str, Dict[str, Any]] = {}
    eligible: set[str] = set()
    for assertion in assertions:
        assertion_id = str(assertion.id)
        linked_ids = {
            str(value) for value in (assertion.evidence_ids or []) if value
        }
        source_event = events.get(str(assertion.source_event_id)) if assertion.source_event_id else None
        if assertion.source_event_id and source_event is not None:
            linked_ids.update(str(value) for value in (source_event.evidence_ids or []) if value)

        source_event_status = str(getattr(source_event, "status", "") or "").lower()
        eligible_linked_ids = {
            evidence_id for evidence_id in linked_ids
            if evidence_id in evidence
            and str(getattr(evidence[evidence_id], "evidence_status", "") or "").lower()
                not in RETIRED_EVIDENCE_STATUSES
        }
        proposal = proposals.get(str(assertion.source_proposal_id)) if assertion.source_proposal_id else None
        proposal_event_ids = []
        proposal_evidence_ids = []
        proposal_message_id = None
        proposal_conversation_id = None
        proposal_source_valid = True
        if assertion.source_proposal_id:
            if proposal is None or str(proposal.status or "").casefold() != "accepted":
                proposal_source_valid = False
            else:
                raw_proposal_event_ids = proposal.source_event_ids_json or []
                raw_proposal_evidence_ids = proposal.source_evidence_ids_json or []
                if isinstance(raw_proposal_event_ids, str):
                    try:
                        raw_proposal_event_ids = json.loads(raw_proposal_event_ids)
                    except (TypeError, ValueError):
                        raw_proposal_event_ids = []
                if isinstance(raw_proposal_evidence_ids, str):
                    try:
                        raw_proposal_evidence_ids = json.loads(raw_proposal_evidence_ids)
                    except (TypeError, ValueError):
                        raw_proposal_evidence_ids = []
                proposal_event_ids = [
                    str(value) for value in raw_proposal_event_ids if value
                ] if isinstance(raw_proposal_event_ids, (list, tuple, set)) else []
                proposal_evidence_ids = [
                    str(value) for value in raw_proposal_evidence_ids if value
                ] if isinstance(raw_proposal_evidence_ids, (list, tuple, set)) else []
                proposal_message_id = str(proposal.source_message_id or "")
                proposal_conversation_id = str(proposal.source_conversation_id or "")
                if proposal_message_id and (
                    (
                        assertion.source_message_id
                        and str(assertion.source_message_id) != proposal_message_id
                    )
                    or (
                        assertion.source_conversation_id
                        and str(assertion.source_conversation_id) != proposal_conversation_id
                    )
                ):
                    proposal_source_valid = False
                if any(
                    event_id not in events
                    or str(getattr(events[event_id], "status", "") or "").casefold() in {
                        "invalidated", "superseded", "unparsed_raw", "rejected",
                        "withdrawn", "deleted_by_caregiver",
                    }
                    for event_id in proposal_event_ids
                ):
                    proposal_source_valid = False
                if any(
                    evidence_id not in evidence
                    or str(getattr(evidence.get(evidence_id), "evidence_status", "") or "").casefold()
                        in RETIRED_EVIDENCE_STATUSES
                    for evidence_id in proposal_evidence_ids
                ):
                    proposal_source_valid = False

        source_message = None
        if assertion.source_message_id:
            source_message = messages.get(str(assertion.source_message_id))
        elif proposal_message_id:
            source_message = messages.get(proposal_message_id)
        message_source_valid = True
        if assertion.source_message_id or proposal_message_id:
            if source_message is None:
                message_source_valid = False
            else:
                message, conversation = source_message
                expected_source_caregiver_id = (
                    str(proposal.caregiver_id)
                    if proposal is not None
                    else str(assertion.created_by_caregiver_id or "")
                )
                message_source_valid = bool(
                    message.role == "user"
                    and str(message.session_id) == str(assertion.source_conversation_id or proposal_conversation_id or "")
                    and str(conversation.person_id) == str(person_id)
                    and str(conversation.caregiver_id) == expected_source_caregiver_id
                )

        lineage_valid = (
            (not assertion.source_event_id or (
                source_event is not None
                and source_event_status not in {
                    "invalidated", "superseded", "unparsed_raw", "rejected",
                    "withdrawn", "deleted_by_caregiver",
                }
            ))
            and (not linked_ids or bool(eligible_linked_ids))
            and proposal_source_valid
            and message_source_valid
        )
        latest_reliability_reviews = [
            latest_evidence_reviews[(evidence_id, "reliability")]
            for evidence_id in sorted(eligible_linked_ids)
            if (evidence_id, "reliability") in latest_evidence_reviews
        ]
        if any(
            (evidence_id, review_type) in ambiguous_evidence_review_scopes
            for evidence_id in eligible_linked_ids
            for review_type in ("reliability", "quality")
        ):
            # A timestamp tie has no defensible "latest" caregiver decision.
            lineage_valid = False
        if any(
            str(review.outcome or "").strip().casefold() == "contested"
            for review in latest_reliability_reviews
        ):
            lineage_valid = False
        latest_quality_reviews = {
            evidence_id: latest_evidence_reviews[(evidence_id, "quality")]
            for evidence_id in eligible_linked_ids
            if (evidence_id, "quality") in latest_evidence_reviews
        }
        if eligible_linked_ids and set(latest_quality_reviews) == eligible_linked_ids and all(
            str(review.outcome or "").strip().casefold() == "insufficient"
            for review in latest_quality_reviews.values()
        ):
            lineage_valid = False
        latest_review = latest_document_decisions.get(assertion_id)
        if assertion_id in ambiguous_document_assertion_ids:
            lineage_valid = False
        if latest_review and latest_review[1].strip().lower() not in {"accept", "accepted"}:
            # Only an explicit accept leaves a document-derived assertion
            # eligible. "Correct" means the candidate has changed but remains
            # pending caregiver approval; it must not keep an older acceptance
            # alive merely because it is not literally named "reject".
            lineage_valid = False
        linked_conflicts = [
            row for row in contradictions
            if conflict_matches_assertion(row, assertion, source_event)
        ]
        if any(
            str(row.resolution_status or "").lower()
            in {
                "unresolved", "open", "reopened",
                "partially_resolved", "contested", "pending", "in_review",
            }
            or bool(str(row.unresolved_remainder or "").strip())
            for row in linked_conflicts
        ):
            # Match the significance evidence-status policy: a nominally
            # resolved conflict with an explicitly recorded unresolved remainder
            # is still contradictory for the linked assertion transition.
            lineage_valid = False
        if lineage_valid:
            eligible.add(assertion_id)

        snapshots[assertion_id] = {
            "corrections": corrections_by_assertion.get(assertion_id, []),
            "conflicts": [
                {
                    "id": str(row.id),
                    "field": row.field,
                    "resolution_status": row.resolution_status,
                    "description_sha256": _canonical_digest(row.description or ""),
                    "resolution_notes_sha256": _canonical_digest(row.resolution_notes or ""),
                    "resolution_scope_sha256": _canonical_digest(row.resolution_scope or ""),
                    "unresolved_remainder_sha256": _canonical_digest(row.unresolved_remainder or ""),
                    "evidence_ids": sorted(str(value) for value in (row.evidence_ids or [])),
                    "source_assertion_ids": sorted(str(value) for value in (row.source_assertion_ids or [])),
                    "resolution_events": resolutions_by_contradiction.get(str(row.id), []),
                }
                for row in linked_conflicts
            ],
            "source_event": ({
                "id": str(source_event.id),
                "event_type": source_event.event_type,
                "status": source_event.status,
                "occurred_at": _ensure_utc(source_event.occurred_at).isoformat() if source_event.occurred_at else None,
                "recorded_at": _ensure_utc(source_event.recorded_at).isoformat() if source_event.recorded_at else None,
                "evidence_ids": sorted(str(value) for value in (source_event.evidence_ids or [])),
            } if source_event is not None else None),
            "evidence": [
                {
                    "id": evidence_id,
                    "status": evidence[evidence_id].evidence_status,
                    "epistemic_status": evidence[evidence_id].epistemic_status,
                    "source_text_sha256": _canonical_digest(evidence[evidence_id].source_text or ""),
                    "occurred_at": _ensure_utc(evidence[evidence_id].occurred_at).isoformat()
                        if evidence[evidence_id].occurred_at else None,
                    "reported_at": _ensure_utc(getattr(evidence[evidence_id], "reported_at", None)).isoformat()
                        if getattr(evidence[evidence_id], "reported_at", None) else None,
                    "uploaded_by": evidence[evidence_id].uploaded_by_caregiver_id,
                    "reported_by": evidence[evidence_id].reported_by_caregiver_id,
                    "observations": observations_by_evidence.get(evidence_id, []),
                    "evidence_reviews": reviews_by_evidence.get(evidence_id, []),
                    "document_reviews": document_reviews_by_evidence.get(evidence_id, []),
                }
                for evidence_id in sorted(linked_ids) if evidence_id in evidence
            ],
            "source_message": ({
                "id": str(source_message[0].id),
                "role": source_message[0].role,
                "session_id": str(source_message[0].session_id),
                "conversation_id": str(source_message[1].id),
                "person_id": str(source_message[1].person_id),
                "caregiver_id": str(source_message[1].caregiver_id),
                "content_sha256": _canonical_digest(source_message[0].content or ""),
            } if source_message is not None else None),
            "source_proposal": ({
                "id": str(proposal.id),
                "proposal_type": proposal.proposal_type,
                "status": proposal.status,
                "proposal_version": proposal.proposal_version,
                "source_event_ids": sorted(proposal_event_ids),
                "source_evidence_ids": sorted(proposal_evidence_ids),
                "source_message_id": proposal_message_id,
                "source_conversation_id": proposal_conversation_id,
                "caregiver_id": str(proposal.caregiver_id),
            } if proposal is not None else None),
            "lineage_valid": lineage_valid,
        }
    return snapshots, eligible


def detect_assertion_changes(
    db: Session,
    person_id: str,
    reference_time: Optional[datetime] = None,
) -> List[Change]:
    """Detect transitions between source-attributed, time-bound structured assertions.

    This deliberately compares persisted assertion values, not free-text keywords.
    It does not infer direction, severity, cause, or clinical significance from
    arbitrary categorical strings.
    """
    now = _ensure_utc(reference_time) or datetime.now(timezone.utc)
    current_assertion_ids, currentness_established = load_current_assertion_ids(db, person_id)
    pending_change_ids, change_ledger_established = load_unresolved_dependent_ids(
        db, person_id, "change"
    )
    pending_event_ids, event_ledger_established = load_unresolved_dependent_ids(
        db, person_id, "care_event"
    )
    if not currentness_established or not change_ledger_established or not event_ledger_established or pending_event_ids:
        return []
    assertions = (
        db.query(CareAssertion)
        .filter(
            CareAssertion.person_id == person_id,
            CareAssertion.id.in_(sorted(current_assertion_ids)),
            or_(CareAssertion.source_event_id.is_(None), CareAssertion.source_event_id.notin_(sorted(pending_event_ids))),
            CareAssertion.assertion_kind == "time_bound_observation",
            CareAssertion.observed_at.is_not(None),
            CareAssertion.assertion_status.in_((
                "reported", "review_required", "accepted", "caregiver_reviewed",
            )),
            CareAssertion.epistemic_state.in_(("reported", "observed", "verified")),
        )
        .order_by(CareAssertion.observed_at.asc(), CareAssertion.recorded_at.asc(), CareAssertion.id.asc())
        .all()
    )

    dependency_snapshots, eligible_assertion_ids = _assertion_dependency_snapshots(
        db, person_id, assertions
    )
    grouped: Dict[tuple[str, str, str], List[CareAssertion]] = {}
    source_event_versions: Dict[tuple[str, str, str, str], set[tuple[datetime, str]]] = {}
    eligible_assertions: List[CareAssertion] = []
    for assertion in assertions:
        if str(assertion.id) not in eligible_assertion_ids:
            continue
        observed_at = _ensure_utc(assertion.observed_at)
        if observed_at is None or observed_at > now:
            continue
        eligible_assertions.append(assertion)
        if assertion.source_event_id:
            source_event_key = (
                str(assertion.source_event_id),
                str(assertion.subject_type),
                str(assertion.subject_id),
                str(assertion.field),
            )
            source_event_versions.setdefault(source_event_key, set()).add(
                (observed_at, assertion.asserted_value.strip())
            )

    # One persisted source event cannot support two different observation
    # times or values for the same subject field. Treat that source lineage as
    # ambiguous until corrected; do not let query ordering choose a winner.
    ambiguous_source_event_keys = {
        key for key, versions in source_event_versions.items() if len(versions) > 1
    }
    for assertion in eligible_assertions:
        if assertion.source_event_id:
            source_event_key = (
                str(assertion.source_event_id),
                str(assertion.subject_type),
                str(assertion.subject_id),
                str(assertion.field),
            )
            if source_event_key in ambiguous_source_event_keys:
                continue
        key = (assertion.subject_type, assertion.subject_id, assertion.field)
        grouped.setdefault(key, []).append(assertion)

    results: List[Change] = []
    retained_change_ids: set[str] = set()
    for (subject_type, subject_id, field), items in grouped.items():
        # Multiple incompatible values at the same observed instant are not ordered
        # evidence of change. Leave that case to the contradiction workflow.
        by_time: Dict[datetime, List[CareAssertion]] = {}
        for item in items:
            observed_at = _ensure_utc(item.observed_at)
            if observed_at is not None:
                by_time.setdefault(observed_at, []).append(item)
        ordered: List[tuple[datetime, str, List[CareAssertion]]] = []
        for observed_at in sorted(by_time):
            at_time = by_time[observed_at]
            distinct_values = {item.asserted_value.strip() for item in at_time}
            if len(distinct_values) == 1:
                # Same-time reports with the same value are one temporal
                # observation group, but every caregiver/source assertion is
                # retained as provenance rather than selecting an arbitrary row.
                ordered.append((observed_at, next(iter(distinct_values)), at_time))
        if len(ordered) < 2:
            continue

        latest_value = ordered[-1][1]
        run_start = len(ordered) - 1
        while run_start > 0 and ordered[run_start - 1][1] == latest_value:
            run_start -= 1
        if run_start == 0:
            continue
        prior_group = ordered[run_start - 1][2]
        prior = prior_group[-1]
        current_run_groups = ordered[run_start:]
        current_run = [
            assertion for _, _, group in current_run_groups for assertion in group
        ]
        if ordered[run_start - 1][1] == latest_value:
            continue

        # Keep every source assertion at the prior and current observation
        # times. Same-time corroborating reports remain distinct provenance,
        # while recurrence/persistence counts distinct observed times only.
        source_assertions = [*prior_group, *current_run]
        evidence_ids = list(dict.fromkeys(str(item.id) for item in source_assertions))
        source_subject_type = f"assertion:{subject_type}.{field}"
        existing = (
            db.query(Change)
            .filter(
                Change.person_id == person_id,
                Change.id.notin_(sorted(pending_change_ids)),
                Change.subject_type == source_subject_type,
                Change.subject_id == subject_id,
                Change.change_type == ChangeType.TRANSITION,
                Change.is_active.is_(True),
            )
            .with_for_update()
            .order_by(Change.created_at.desc())
            .all()
        )
        source_snapshot_fingerprint = _canonical_digest([
            {
                "id": str(item.id),
                "subject_type": item.subject_type,
                "subject_id": item.subject_id,
                "field": item.field,
                "assertion_kind": item.assertion_kind,
                "asserted_value": item.asserted_value,
                "assertion_status": item.assertion_status,
                "epistemic_state": item.epistemic_state,
                "source_event_id": item.source_event_id,
                "evidence_ids": sorted(str(value) for value in (item.evidence_ids or [])),
                "source_label": item.source_label,
                "source_text_sha256": _canonical_digest(item.source_text or ""),
                "source_context_sha256": _canonical_digest(item.source_context or {}),
                "observed_at": _ensure_utc(item.observed_at).isoformat() if item.observed_at else None,
                "recorded_at": _ensure_utc(item.recorded_at).isoformat() if item.recorded_at else None,
                "created_by_caregiver_id": item.created_by_caregiver_id,
                "updated_by_caregiver_id": item.updated_by_caregiver_id,
                # Include the complete dependency chain, not merely the
                # assertion's stored evidence ID list. A review, source
                # withdrawal, observation correction, or document decision
                # must invalidate the dependent transition fingerprint.
                "dependency_snapshot": dependency_snapshots.get(str(item.id), {}),
            }
            for item in source_assertions
        ])
        matching = next(
            (
                candidate for candidate in existing
                if set(candidate.evidence_ids or []) == set(evidence_ids)
                and candidate.source_snapshot_fingerprint == source_snapshot_fingerprint
                and candidate.related_observation_count == len(evidence_ids)
                and (_ensure_utc(candidate.first_observed_at) if candidate.first_observed_at else None)
                    == _ensure_utc(ordered[run_start - 1][0])
                and (_ensure_utc(candidate.last_observed_at) if candidate.last_observed_at else None)
                    == _ensure_utc(current_run_groups[-1][0])
            ),
            None,
        )
        if matching is not None:
            retained_change_ids.add(str(matching.id))
            for candidate in existing:
                if candidate.id != matching.id:
                    candidate.is_active = False
                    candidate.superseded_by_change_id = matching.id
            results.append(matching)
            continue

        prior_at = ordered[run_start - 1][0]
        current_at = current_run_groups[0][0]
        current_last_at = current_run_groups[-1][0]
        if prior_at is None or current_at is None or current_last_at is None:
            continue
        # Repeated reports bound the observation span; they do not prove continuous persistence between reports.
        change = Change(
            person_id=person_id,
            subject_type=source_subject_type,
            subject_id=subject_id,
            change_type=ChangeType.TRANSITION,
            change_direction=ChangeDirection.UNKNOWN,
            previous_state=prior.asserted_value,
            current_state=latest_value,
            magnitude=None,
            previous_count=None,
            current_count=None,
            baseline_id=None,
            comparison_window_start=prior_at,
            comparison_window_end=current_last_at,
            persistence_days=None,
            is_persistent=None,
            related_observation_count=len(evidence_ids),
            first_observed_at=prior_at,
            last_observed_at=current_last_at,
            reported_timing=None,
            confidence=None,
            evidence_ids=evidence_ids,
            source_snapshot_fingerprint=source_snapshot_fingerprint,
            explanation=(
                f"Structured field '{field}' for {subject_type} was reported as "
                f"'{prior.asserted_value}' at {prior_at.isoformat()} and later as "
                f"'{latest_value}' at {current_at.isoformat()}. The latest value appears at "
                f"{len(current_run_groups)} distinct observation time(s), supported by "
                f"{len(current_run)} source assertion(s), through {current_last_at.isoformat()}; "
                "the interval between observations is not treated as continuous persistence. "
                "This records a "
                "difference between source-attributed observations; it does not "
                "establish cause, direction of clinical change, or severity."
            ),
            time_provenance="observed_at_from_source_assertions",
            significance_verdict=SignificanceVerdict.INSUFFICIENT_EVIDENCE,
            attention_candidate=False,
            follow_up_candidate=False,
            confirmation_status="detected",
            is_active=True,
        )
        db.add(change)
        db.flush()
        retained_change_ids.add(str(change.id))
        for candidate in existing:
            candidate.is_active = False
            candidate.superseded_by_change_id = change.id
        if existing:
            db.flush()
        results.append(change)

    # A prior transition is not current merely because its assertion rows still
    # exist. If a source was withdrawn, superseded, corrected, or became
    # contradictory, the current eligible assertion sequence may no longer
    # reproduce that transition. Retain the history but retire unsupported rows.
    stale_transitions = (
        db.query(Change)
        .filter(
            Change.person_id == person_id,
            Change.id.notin_(sorted(pending_change_ids)),
            Change.subject_type.like("assertion:%"),
            Change.change_type == ChangeType.TRANSITION,
            Change.is_active.is_(True),
        )
        .with_for_update()
        .all()
    )
    for stale in stale_transitions:
        if str(stale.id) in retained_change_ids:
            continue
        stale.is_active = False
        stale.superseded_by_change_id = None
        stale.explanation = (
            (stale.explanation or "Structured assertion transition.")
            + " This transition is no longer active because the current eligible, time-bound assertion sequence does not reproduce it. The original reports remain historical; retirement does not establish that the real-world state reversed."
        )
    if stale_transitions:
        db.flush()
    return results



def detect_numeric_observation_changes(
    db: Session,
    person_id: str,
    reference_time: Optional[datetime] = None,
    max_observations: int = 2000,
) -> List[Change]:
    """Compare adjacent, explicitly numeric, same-unit source observations.

    Only observed/reported instrument or direct/professional measurements with a
    finite normalized numeric value, known units, and no negation/hedge/ambiguity
    are compared. The result records a numeric difference, not clinical direction,
    significance, cause, or diagnosis.
    """
    now = _ensure_utc(reference_time) or datetime.now(timezone.utc)
    superseding_observation = aliased(EvidenceObservation)
    has_current_version = ~db.query(superseding_observation.id).filter(
        superseding_observation.person_id == person_id,
        superseding_observation.supersedes_observation_id == EvidenceObservation.id,
    ).exists()
    queried = (
        db.query(EvidenceObservation)
        # EvidenceObservation.person_id and evidence_id are separate foreign
        # keys. Enforce tenant ownership at the source boundary as well as on
        # the derived observation row; otherwise a malformed cross-person link
        # could pull another person's document into this person's assessment.
        .join(Evidence, Evidence.id == EvidenceObservation.evidence_id)
        .filter(
            EvidenceObservation.person_id == person_id,
            Evidence.person_id == person_id,
            or_(
                Evidence.evidence_status.is_(None),
                func.lower(Evidence.evidence_status).notin_(
                    RETIRED_EVIDENCE_STATUSES
                ),
            ),
            has_current_version,
            EvidenceObservation.observed_at.is_not(None),
            EvidenceObservation.occurred_at_precision.in_(("exact", "date")),
            EvidenceObservation.normalized_value.is_not(None),
            EvidenceObservation.units.is_not(None),
            EvidenceObservation.units != "",
            EvidenceObservation.observation_kind.in_(
                ("instrument_measurement", "direct_observation", "professional_observation")
            ),
            EvidenceObservation.epistemic_status.in_(("observed", "reported")),
            EvidenceObservation.negated.is_not(True),
            EvidenceObservation.hedge_marker.is_(None),
            EvidenceObservation.ambiguity_note.is_(None),
            EvidenceObservation.observed_at <= now,
        )
        .order_by(EvidenceObservation.observed_at.desc(), EvidenceObservation.id.asc())
        .limit(max_observations + 1)
        .all()
    )
    truncated = len(queried) > max_observations
    observations = queried[:max_observations]

    # Prefetch every dependency family once for the bounded observation set.
    # A review or source mutation must change the assessment fingerprint even
    # when the two numeric values and their observation IDs remain unchanged.
    numeric_evidence_ids = sorted({
        str(row.evidence_id) for row in observations if row.evidence_id
    })
    numeric_evidence = {
        str(row.id): row
        for row in db.query(Evidence).filter(
            Evidence.person_id == person_id,
            Evidence.id.in_(numeric_evidence_ids),
        ).all()
    } if numeric_evidence_ids else {}
    numeric_reviews = db.query(EvidenceReviewRecord).filter(
        EvidenceReviewRecord.person_id == person_id,
        EvidenceReviewRecord.evidence_id.in_(numeric_evidence_ids),
    ).order_by(EvidenceReviewRecord.id.asc()).all() if numeric_evidence_ids else []
    numeric_document_reviews = db.query(DocumentReviewEvent).filter(
        DocumentReviewEvent.person_id == person_id,
        DocumentReviewEvent.source_evidence_id.in_(numeric_evidence_ids),
    ).order_by(
        DocumentReviewEvent.analysis_id.asc(),
        DocumentReviewEvent.candidate_index.asc(),
        DocumentReviewEvent.decision_version.asc(),
        DocumentReviewEvent.id.asc(),
    ).all() if numeric_evidence_ids else []
    numeric_reviews_by_evidence: Dict[str, list[dict[str, Any]]] = {}
    for review in numeric_reviews:
        numeric_reviews_by_evidence.setdefault(str(review.evidence_id), []).append({
            "id": str(review.id),
            "review_type": review.review_type,
            "outcome": review.outcome,
            "rationale_sha256": _canonical_digest(review.rationale or ""),
            "criteria_sha256": _canonical_digest(review.criteria or []),
            "policy_version": review.policy_version,
            "source_attribution_sha256": _canonical_digest(review.source_attribution_snapshot or ""),
            "reviewed_by": review.reviewed_by_caregiver_id,
            "request_fingerprint": review.request_fingerprint,
            "created_at": _ensure_utc(review.created_at).isoformat() if review.created_at else None,
        })
    numeric_document_reviews_by_evidence: Dict[str, list[dict[str, Any]]] = {}
    for review in numeric_document_reviews:
        numeric_document_reviews_by_evidence.setdefault(str(review.source_evidence_id), []).append({
            "id": str(review.id),
            "analysis_id": str(review.analysis_id),
            "candidate_index": review.candidate_index,
            "decision_version": review.decision_version,
            "decision": review.decision,
            "before_state_sha256": _canonical_digest(review.before_state),
            "after_state_sha256": _canonical_digest(review.after_state),
            "resulting_assertion_id": review.resulting_assertion_id,
            "created_at": _ensure_utc(review.created_at).isoformat() if review.created_at else None,
        })

    # A review is a current eligibility decision, not just fingerprint
    # decoration. Mirror the shared evidence policy: a latest contested
    # reliability review blocks its source; an explicitly insufficient
    # quality review blocks that measurement. "Limited" remains eligible but
    # is retained in the source fingerprint and does not imply verification.
    latest_numeric_reviews, ambiguous_numeric_review_scopes = latest_unique_rows_by_scope(
        numeric_reviews, ("evidence_id", "review_type"), "created_at"
    )
    blocked_numeric_evidence_ids = {
        evidence_id
        for evidence_id in numeric_evidence_ids
        if (
            (evidence_id, "reliability") in ambiguous_numeric_review_scopes
            or (evidence_id, "quality") in ambiguous_numeric_review_scopes
        ) or (
            (review := latest_numeric_reviews.get((evidence_id, "reliability"))) is not None
            and str(review.outcome or "").strip().casefold() == "contested"
        ) or (
            (review := latest_numeric_reviews.get((evidence_id, "quality"))) is not None
            and str(review.outcome or "").strip().casefold() == "insufficient"
        )
    }
    observations = [
        row for row in observations
        if str(row.evidence_id) not in blocked_numeric_evidence_ids
    ]

    # Corrections supersede prior observation versions. Filter those versions
    # in SQL before applying the history bound; filtering after LIMIT can let
    # obsolete rows crowd out valid current observations and distort adjacency.
    grouped: Dict[tuple[str, str, str, str, str], list[tuple[EvidenceObservation, Decimal]]] = {}
    for observation in observations:
        try:
            value = Decimal(str(observation.normalized_value).strip())
        except (InvalidOperation, ValueError, TypeError):
            continue
        if not value.is_finite():
            continue
        observed_at = _ensure_utc(observation.observed_at)
        if observed_at is None:
            continue
        key = (
            observation.subject_label.strip(),
            observation.attribute.strip(),
            observation.units.strip(),
            observation.observation_kind,
            observation.epistemic_status,
        )
        grouped.setdefault(key, []).append((observation, value))

    results: List[Change] = []
    evaluated_subject_keys: set[str] = set()
    for key, entries in grouped.items():
        subject_label, attribute, units, _kind, _status = key
        subject_key = hashlib.sha256(
            "\\x1f".join((subject_label, attribute, units, _kind, _status)).encode("utf-8")
        ).hexdigest()
        evaluated_subject_keys.add(subject_key)
        entries.sort(key=lambda pair: (_ensure_utc(pair[0].observed_at), pair[0].id))
        if len(entries) < 2:
            # A bounded scan may have excluded older observations. One visible
            # measurement is not proof that the comparison history disappeared.
            if truncated:
                continue
            old_rows = (
                db.query(Change)
                .filter(
                    Change.person_id == person_id,
                    Change.subject_type == "numeric_measurement",
                    Change.subject_id == subject_key,
                    Change.change_type == ChangeType.TRANSITION,
                    Change.is_active.is_(True),
                ).all()
            )
            for old in old_rows:
                old.is_active = False
                old.superseded_by_change_id = None
                old.explanation = (old.explanation or "") + " This assessment is no longer active because fewer than two eligible, comparable current observations remain. The historical measurement difference is retained; the source gap does not prove a real-world change."
            if old_rows:
                db.flush()
            continue
        previous, current = entries[-2], entries[-1]
        prior_row, prior_value = previous
        current_row, current_value = current
        if _ensure_utc(prior_row.observed_at) == _ensure_utc(current_row.observed_at):
            # Simultaneous values are not ordered measurements. A prior
            # transition based on an older pair is no longer the latest
            # defensible comparison: retain it as history, but retire its
            # active claim until the conflicting measurements are reviewed.
            simultaneous_active = (
                db.query(Change)
                .filter(
                    Change.person_id == person_id,
                    Change.subject_type == "numeric_measurement",
                    Change.subject_id == subject_key,
                    Change.change_type == ChangeType.TRANSITION,
                    Change.is_active.is_(True),
                )
                .order_by(Change.created_at.asc(), Change.id.asc())
                .all()
            )
            for old in simultaneous_active:
                old.is_active = False
                old.superseded_by_change_id = None
                old.explanation = (
                    (old.explanation or "")
                    + " This assessment is no longer active because the latest comparable measurements share the same observation time and cannot be ordered. The prior difference is retained as history; no current transition is asserted until the simultaneous measurements are reviewed."
                )
            if simultaneous_active:
                db.flush()
            continue

        subject_type = "numeric_measurement"
        existing = (
            db.query(Change)
            .filter(
                Change.person_id == person_id,
                Change.subject_type == subject_type,
                Change.subject_id == subject_key,
                Change.change_type == ChangeType.TRANSITION,
                Change.is_active.is_(True),
            )
            .order_by(Change.created_at.desc(), Change.id.asc())
            .all()
        )
        evidence_ids = [prior_row.id, current_row.id]
        source_snapshot_fingerprint = _canonical_digest({
            "algorithm_version": "numeric-observation-assessment-v3",
            "person_id": str(person_id),
            "subject_key": subject_key,
            "observations": [
                {
                    "id": str(row.id),
                    "evidence_id": str(row.evidence_id),
                    "supersedes_observation_id": row.supersedes_observation_id,
                    "correction_rationale_sha256": _canonical_digest(row.correction_rationale or ""),
                    "observation_kind": row.observation_kind,
                    "epistemic_status": row.epistemic_status,
                    "subject_label": row.subject_label,
                    "attribute": row.attribute,
                    "normalized_value": str(value),
                    "units": row.units,
                    "occurred_at": _ensure_utc(row.occurred_at).isoformat() if row.occurred_at else None,
                    "occurred_at_precision": row.occurred_at_precision,
                    "observed_at": _ensure_utc(row.observed_at).isoformat() if row.observed_at else None,
                    "reported_at": _ensure_utc(row.reported_at).isoformat() if row.reported_at else None,
                    "source_passage_sha256": _canonical_digest(row.source_passage or ""),
                    "source_span": [row.source_span_start, row.source_span_end],
                    "negated": row.negated,
                    "hedge_marker": row.hedge_marker,
                    "ambiguity_note_sha256": _canonical_digest(row.ambiguity_note or ""),
                    "extraction_method": row.extraction_method,
                    "extraction_version": row.extraction_version,
                    "extraction_run_id": row.extraction_run_id,
                    "recorded_at": _ensure_utc(row.recorded_at).isoformat() if row.recorded_at else None,
                }
                for row, value in ((prior_row, prior_value), (current_row, current_value))
            ],
            "sources": [
                {
                    "evidence_id": evidence_id,
                    "status": numeric_evidence[evidence_id].evidence_status,
                    "epistemic_status": numeric_evidence[evidence_id].epistemic_status,
                    "source_text_sha256": _canonical_digest(numeric_evidence[evidence_id].source_text or ""),
                    "uploaded_by": numeric_evidence[evidence_id].uploaded_by_caregiver_id,
                    "reported_by": numeric_evidence[evidence_id].reported_by_caregiver_id,
                    "reviews": numeric_reviews_by_evidence.get(evidence_id, []),
                    "document_reviews": numeric_document_reviews_by_evidence.get(evidence_id, []),
                }
                for evidence_id in sorted({str(prior_row.evidence_id), str(current_row.evidence_id)})
                if evidence_id in numeric_evidence
            ],
        })
        if prior_value == current_value:
            # Do not report a current numeric difference when the latest two
            # comparable measurements match. Preserve the earlier transition.
            for old in existing:
                old.is_active = False
                old.superseded_by_change_id = None
                old.explanation = (
                    (old.explanation or "")
                    + " Latest adjacent comparable measurements now match; this prior transition is retained as history and is not a current numeric-difference claim."
                )
            if existing:
                db.flush()
            continue

        matching = next((
            old for old in existing
            if set(old.evidence_ids or []) == set(evidence_ids)
            and old.previous_state == f"{prior_value} {units}"
            and old.current_state == f"{current_value} {units}"
            and old.source_snapshot_fingerprint == source_snapshot_fingerprint
            and old.related_observation_count == 2
            and (_ensure_utc(old.first_observed_at) if old.first_observed_at else None)
                == _ensure_utc(prior_row.observed_at)
            and (_ensure_utc(old.last_observed_at) if old.last_observed_at else None)
                == _ensure_utc(current_row.observed_at)
        ), None)
        if matching is not None:
            results.append(matching)
            continue

        absolute_delta = current_value - prior_value
        relative_percent = (
            float((absolute_delta / prior_value) * Decimal("100"))
            if prior_value != 0 else None
        )
        explanation = (
            f"The numeric observation for '{subject_label}' attribute '{attribute}' changed "
            f"from {prior_value} {units} at {_ensure_utc(prior_row.observed_at).isoformat()} "
            f"to {current_value} {units} at {_ensure_utc(current_row.observed_at).isoformat()}. "
            f"Absolute difference: {absolute_delta} {units}. "
        )
        if relative_percent is None:
            explanation += (
                "Relative change is undefined because the prior value was zero. "
            )
        else:
            explanation += f"Relative numeric change: {relative_percent:.4f}%. "
        explanation += (
            "The values use matching units and observation kind/status. This is a "
            "descriptive measurement difference only. This does not establish direction of care impact, "
            "clinical significance, causation, or urgency; those conclusions are not inferred."
        )
        change = Change(
            person_id=person_id,
            subject_type=subject_type,
            subject_id=subject_key,
            change_type=ChangeType.TRANSITION,
            change_direction=ChangeDirection.UNKNOWN,
            previous_state=f"{prior_value} {units}",
            current_state=f"{current_value} {units}",
            magnitude=relative_percent if relative_percent is not None and isfinite(relative_percent) else None,
            previous_count=None,
            current_count=None,
            baseline_id=None,
            comparison_window_start=_ensure_utc(prior_row.observed_at),
            comparison_window_end=_ensure_utc(current_row.observed_at),
            persistence_days=None,
            is_persistent=None,
            related_observation_count=2,
            first_observed_at=_ensure_utc(prior_row.observed_at),
            last_observed_at=_ensure_utc(current_row.observed_at),
            reported_timing=None,
            confidence=None,
            baseline_coverage_status="not_applicable",
            current_coverage_status="not_applicable",
            evidence_ids=evidence_ids,
            source_snapshot_fingerprint=source_snapshot_fingerprint,
            explanation=explanation,
            time_provenance="observed_at_from_source_bound_numeric_observations",
            significance_verdict=SignificanceVerdict.INSUFFICIENT_EVIDENCE,
            attention_candidate=False,
            follow_up_candidate=False,
            confirmation_status="detected",
            is_active=True,
        )
        db.add(change)
        db.flush()
        for old in existing:
            old.is_active = False
            old.superseded_by_change_id = change.id
        if existing:
            db.flush()
        results.append(change)

    # Retire assessments whose source family no longer has eligible observations.
    # When the global scan hit its cap, absence from the returned subset is not
    # evidence of deletion, so only a complete scan can retire unseen subjects.
    if not truncated:
        unseen = (
            db.query(Change)
            .filter(
                Change.person_id == person_id,
                Change.subject_type == "numeric_measurement",
                Change.change_type == ChangeType.TRANSITION,
                Change.is_active.is_(True),
            ).all()
        )
        for old in unseen:
            if old.subject_id in evaluated_subject_keys:
                continue
            old.is_active = False
            old.superseded_by_change_id = None
            old.explanation = (old.explanation or "") + " This assessment is no longer active because its source observations are no longer eligible in the current person-scoped source set. The historical assessment is retained; this does not establish that the measured condition resolved."
        if unseen:
            db.flush()
    # A truncated source scan can support the adjacent pair, but not a claim
    # about a complete longer-term trend.
    if truncated:
        for result in results:
            if "observation history was bounded" not in (result.explanation or "").lower():
                result.explanation = (
                    (result.explanation or "")
                    + f" Observation history was bounded to {max_observations} records; no longer-term trend is inferred."
                )
    return results
