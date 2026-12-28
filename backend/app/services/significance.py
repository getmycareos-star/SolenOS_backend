from __future__ import annotations

import math
import hashlib
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import List, Optional, Dict, Any

from sqlalchemy.orm import Session
from sqlalchemy import and_, func, or_

from app.models.care import CareEvent, Caregiver, Evidence
from app.models.change import Baseline, Change
from app.models.care_continuity import CareAssertion, EvidenceObservation, EvidenceSourceRelationship, EvidenceReviewRecord
from app.models.capture_analysis import DocumentReviewEvent
from app.models.significance import SignificanceAssessment, SignificanceAssessmentEvidence
from app.models.uncertainty import Contradiction, ContradictionResolutionEvent
from app.core.change_enums import SignificanceVerdict, EvidenceStatus, BaselineConfidence
from app.core.evidence_status import (
    RETIRED_EVIDENCE_STATUSES,
    latest_unique_rows_by_scope,
    blocked_by_latest_source_reviews,
)
from app.services.assertion_currentness import load_current_assertion_ids
from app.core.care_taxonomy import (
    FUNCTIONAL_EVENT_DOMAINS,
    FUNCTIONAL_DOMAINS,
    FUNCTIONAL_DOMAIN_REGISTRY_VERSION,
    QUICK_CHECK_IN_CARE_AREAS,
    QUICK_CHECK_IN_FUNCTIONAL_DOMAINS,
)


# The domain map is the single registry for structured functional event
# identifiers. Keep the accepted event taxonomy and its domain assignment in
# one place so scoring and caregiver-facing interpretation cannot drift.
SIGNIFICANCE_ALGORITHM_VERSION = "care-significance-evidence-v6-conservative-baseline"
SIGNIFICANCE_SOURCE_SNAPSHOT_VERSION = "care-significance-source-snapshot.v6"


def verify_significance_source_snapshot(snapshot, expected_fingerprint=None):
    """Verify the preserved input digest; this does not rerun the assessor."""
    if not isinstance(snapshot, dict):
        return {"status": "unavailable", "integrity_verified": False,
                "algorithm_replay_performed": False,
                "reason": "source_snapshot_missing_or_invalid"}
    payload = snapshot.get("fingerprint_payload")
    stored = str(snapshot.get("fingerprint_sha256") or "").strip().lower()
    if not isinstance(payload, dict) or not stored:
        return {"status": "legacy_unverifiable", "integrity_verified": False,
                "algorithm_replay_performed": False,
                "algorithm_version": snapshot.get("algorithm_version"),
                "reason": "canonical_fingerprint_payload_not_preserved"}
    try:
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError):
        return {"status": "invalid", "integrity_verified": False,
                "algorithm_replay_performed": False,
                "reason": "fingerprint_payload_is_not_canonical_json"}
    computed = hashlib.sha256(raw).hexdigest()
    expected = str(expected_fingerprint or "").strip().lower()
    snapshot_match = computed == stored
    assessment_match = not expected or computed == expected
    version_match = str(payload.get("algorithm_version") or "") == str(
        snapshot.get("algorithm_version") or ""
    )
    valid = snapshot_match and assessment_match and version_match
    return {
        "status": "integrity_verified" if valid else "integrity_mismatch",
        "integrity_verified": valid,
        "algorithm_replay_performed": False,
        "algorithm_version": snapshot.get("algorithm_version"),
        "computed_fingerprint": computed,
        "snapshot_fingerprint_matches": snapshot_match,
        "assessment_fingerprint_matches": assessment_match,
        "algorithm_version_matches": version_match,
        "reason": None if valid else "snapshot_digest_or_algorithm_metadata_mismatch",
    }



def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if math.isinf(f) or math.isnan(f):
        return None
    return f


def _baseline_confidence(value: Any) -> BaselineConfidence:
    """Missing or malformed confidence must never be upgraded to moderate."""
    try:
        return BaselineConfidence(value)
    except (TypeError, ValueError):
        return BaselineConfidence.INSUFFICIENT


def _baseline_confidence_score(conf: BaselineConfidence) -> float:
    return {
        BaselineConfidence.HIGH: 1.0,
        BaselineConfidence.MODERATE: 0.7,
        BaselineConfidence.LOW: 0.4,
        BaselineConfidence.INSUFFICIENT: 0.2,
    }.get(conf, 0.2)


def _eligible_source_evidence_ids(
    db: Session, events: List[CareEvent], person_id: str
) -> set[str]:
    """Return linked evidence IDs that still exist and remain eligible for this person."""
    evidence_ids = sorted({
        str(value)
        for event in events or []
        for value in (event.evidence_ids or [])
        if value
    })
    if not evidence_ids:
        return set()
    eligible: set[str] = set()
    for offset in range(0, len(evidence_ids), 500):
        evidence_batch = evidence_ids[offset:offset + 500]
        eligible.update(
            str(row[0])
            for row in db.query(Evidence.id).filter(
                Evidence.person_id == person_id,
                Evidence.id.in_(evidence_batch),
                or_(
                    Evidence.evidence_status.is_(None),
                    func.lower(Evidence.evidence_status).notin_(
                        RETIRED_EVIDENCE_STATUSES
                    ),
                ),
            ).all()
        )
    # Review outcomes do not delete the underlying source. Keep active source
    # rows available so an assessment can be created with an explicit UNKNOWN or
    # CONTRADICTORY evidence status and a fingerprint of the review history.
    # Assertion and numeric detectors apply stricter source-eligibility gates
    # because they would otherwise compare unsupported values as if current.
    return eligible


def _eligible_assessment_events(
    events: List[CareEvent], person_id: str, now: datetime, db: Optional[Session] = None
) -> List[CareEvent]:
    """Return distinct, same-person events with at least one eligible linked source."""
    eligible = []
    seen_ids = set()
    seen_occurrences = set()
    valid_evidence_ids = (
        _eligible_source_evidence_ids(db, events, person_id) if db is not None else None
    )
    for event in events or []:
        if not event or str(event.person_id) != str(person_id):
            continue
        event_status = str(getattr(event, "status", "") or "").strip().casefold()
        if event_status in {
            "invalidated", "superseded", "unparsed_raw", "rejected",
            "withdrawn", "deleted_by_caregiver",
        }:
            continue
        if event.occurred_at and _ensure_utc(event.occurred_at) > now:
            continue
        event_id = str(event.id)
        if event_id in seen_ids:
            continue
        seen_ids.add(event_id)
        source_ids = tuple(sorted(str(value) for value in (event.evidence_ids or []) if value))
        if valid_evidence_ids is not None and source_ids and not (set(source_ids) & valid_evidence_ids):
            continue

        # Prefer the server-issued idempotency key. Where older records have
        # no key, collapse only exact same-type/same-time/same-source repeats.
        # A shared source alone is not enough to merge events at different
        # times or in different care domains.
        ingestion_key = str(getattr(event, "ingestion_key", None) or "").strip()
        if ingestion_key:
            occurrence_identity = ("ingestion", ingestion_key)
        elif source_ids:
            occurred_at = _ensure_utc(event.occurred_at)
            occurrence_identity = (
                "source_occurrence",
                str(event.event_type or "").strip().casefold(),
                occurred_at.isoformat() if occurred_at else "unknown_time",
                getattr(event, "occurred_at_precision", None) or "unknown",
                source_ids,
            )
        else:
            occurrence_identity = ("event", event_id)
        if occurrence_identity in seen_occurrences:
            continue
        seen_occurrences.add(occurrence_identity)
        eligible.append(event)
    return eligible


def _evidence_status_from_events(db: Session, events: List[CareEvent], person_id: str,
                                 subject_type: str, subject_id: str,
                                 valid_evidence_ids: Optional[set[str]] = None) -> EvidenceStatus:
    if not events:
        return EvidenceStatus.UNKNOWN

    if valid_evidence_ids is None:
        valid_evidence_ids = _eligible_source_evidence_ids(db, events, person_id)
    evidence_ids = [
        str(eid) for event in events for eid in (event.evidence_ids or [])
        if str(eid) in valid_evidence_ids
    ]
    if (
        any(event.evidence_ids for event in events)
        and not evidence_ids
        and not any(not event.evidence_ids for event in events)
    ):
        return EvidenceStatus.UNKNOWN

    contradictions = []
    # Conflicts may be linked by evidence IDs or by the same care subject.
    # Legacy events can legitimately lack evidence IDs, so subject matching
    # must not be skipped when the source event has no attached evidence.
    evidence_set = set(evidence_ids)
    contradiction_rows = (
        db.query(Contradiction)
        .filter(
            Contradiction.person_id == person_id,
            or_(
                Contradiction.resolution_status.in_(
                    ("unresolved", "open", "reopened", "partially_resolved",
                     "contested", "pending", "in_review")
                ),
                and_(
                    Contradiction.unresolved_remainder.is_not(None),
                    Contradiction.unresolved_remainder != "",
                ),
            ),
        )
        .all()
    )
    for c in contradiction_rows:
        c_ev = set(c.evidence_ids or [])
        if c_ev and evidence_set and (evidence_set & c_ev):
            contradictions.append(c)
        elif c.subject_type == subject_type and c.subject_id == subject_id:
            contradictions.append(c)
    if contradictions:
        return EvidenceStatus.CONTRADICTORY

    # A caregiver's explicit reliability review can also contest a source
    # without creating a separate contradiction row. Use the latest append-only
    # reliability decision per evidence item; an older contested review must
    # not override a later supported/undetermined review.
    if evidence_ids:
        reliability_reviews = db.query(EvidenceReviewRecord).filter(
            EvidenceReviewRecord.person_id == person_id,
            EvidenceReviewRecord.evidence_id.in_(sorted(evidence_set)),
            EvidenceReviewRecord.review_type == "reliability",
        ).order_by(
            EvidenceReviewRecord.created_at.asc(),
            EvidenceReviewRecord.id.asc(),
        ).all()
        latest_reliability, ambiguous_reliability_scopes = latest_unique_rows_by_scope(
            reliability_reviews, ("evidence_id",), "created_at"
        )
        if any((evidence_id,) in ambiguous_reliability_scopes for evidence_id in evidence_set):
            return EvidenceStatus.UNKNOWN
        if any(
            str(review.outcome or "").strip().casefold() == "contested"
            for review in latest_reliability.values()
        ):
            return EvidenceStatus.CONTRADICTORY

        quality_reviews = db.query(EvidenceReviewRecord).filter(
            EvidenceReviewRecord.person_id == person_id,
            EvidenceReviewRecord.evidence_id.in_(sorted(evidence_set)),
            EvidenceReviewRecord.review_type == "quality",
        ).order_by(
            EvidenceReviewRecord.created_at.asc(),
            EvidenceReviewRecord.id.asc(),
        ).all()
        latest_quality, ambiguous_quality_scopes = latest_unique_rows_by_scope(
            quality_reviews, ("evidence_id",), "created_at"
        )
        if any((evidence_id,) in ambiguous_quality_scopes for evidence_id in evidence_set):
            return EvidenceStatus.UNKNOWN
        # An explicit "insufficient" quality review on every currently eligible
        # source means the event has no adequate source basis for a significance
        # conclusion. Do not silently treat it as ordinary reported evidence.
        if evidence_set and set(latest_quality) == evidence_set and all(
            str(review.outcome or "").strip().casefold() == "insufficient"
            for review in latest_quality.values()
        ):
            return EvidenceStatus.UNKNOWN

    # Source prose cannot establish professional identity or authority. This
    # schema has no verified professional credential binding for the evidence
    # author, so no evidence is promoted to CONFIRMED by text matching.
    return EvidenceStatus.REPORTED



def _contextual_associations(db: Session, person_id: str, events: List[CareEvent],
                             now: datetime) -> List[Dict[str, Any]]:
    if not events:
        return []
    # Events without an occurrence timestamp cannot establish a temporal
    # association. Exclude them rather than passing None into min()/max(),
    # which raises when legacy or partially captured evidence has no date.
    dated_events = [
        event for event in events
        if _ensure_utc(event.occurred_at) is not None
        and (getattr(event, "occurred_at_precision", None) or "unknown") in ("exact", "date")
    ]
    if not dated_events:
        return []
    dated_occurrences = [
        _ensure_utc(event.occurred_at) for event in dated_events
    ]
    start = min(dated_occurrences)
    end = max(dated_occurrences)
    window_start = start - timedelta(days=14)
    window_end = end + timedelta(days=14)
    own_types = set(e.event_type for e in events)
    others = (
        db.query(CareEvent)
        .filter(
            CareEvent.person_id == person_id,
            or_(
                CareEvent.status.is_(None),
                func.lower(func.trim(CareEvent.status)).notin_(
                    ("invalidated", "superseded", "unparsed_raw", "rejected",
                     "withdrawn", "deleted_by_caregiver")
                ),
            ),
            CareEvent.occurred_at >= window_start,
            CareEvent.occurred_at <= window_end,
            CareEvent.occurred_at <= now,
            CareEvent.occurred_at_precision.in_(("exact", "date")),
            ~CareEvent.event_type.in_(own_types),
        )
        .all()
    )
    eligible_evidence_ids = _eligible_source_evidence_ids(db, others, person_id)
    associations = []
    for other in others:
        source_ids = [str(value) for value in (other.evidence_ids or []) if value]
        if source_ids and not (set(source_ids) & eligible_evidence_ids):
            continue
        associations.append({
            "id": other.id,
            "event_type": other.event_type,
            "title": other.title,
            "occurred_at": _ensure_utc(other.occurred_at).isoformat() if other.occurred_at else None,
            "evidence_ids": [
                source_id for source_id in source_ids
                if source_id in eligible_evidence_ids
            ],
        })
    return associations


# Backward-compatible internal alias; the canonical registry lives in core.care_taxonomy.
_FUNCTIONAL_EVENT_DOMAINS = FUNCTIONAL_EVENT_DOMAINS
_FUNCTIONAL_IMPACT_EVENT_TYPES = frozenset(FUNCTIONAL_EVENT_DOMAINS)


MIN_PERSISTENCE_DAYS = 14


def _temporally_comparable_events(events: List[CareEvent]) -> List[CareEvent]:
    """Only exact instants and explicit calendar dates support temporal windows."""
    return [
        event for event in events
        if event.occurred_at is not None
        and (getattr(event, "occurred_at_precision", None) or "unknown") in ("exact", "date")
    ]


def _event_calendar_date(event: CareEvent):
    """Return the event's local calendar date when its IANA timezone is known."""
    occurred_at = _ensure_utc(event.occurred_at)
    if occurred_at is None:
        return None
    timezone_name = str(getattr(event, "occurred_at_timezone", None) or "").strip()
    if timezone_name:
        try:
            return occurred_at.astimezone(ZoneInfo(timezone_name)).date()
        except (ZoneInfoNotFoundError, ValueError):
            # Keep the timestamp visible, but do not crash reassessment because
            # a legacy or malformed timezone label cannot be resolved.
            pass
    return occurred_at.date()


def _persistence_measurement(events: List[CareEvent]) -> Dict[str, Any]:
    """Measure spread across dated reports, never continuous presence between them."""
    comparable = _temporally_comparable_events(events)
    dates = sorted({
        _event_calendar_date(event)
        for event in comparable
        if _event_calendar_date(event) is not None
    })
    span_days = (dates[-1] - dates[0]).days if len(dates) >= 2 else 0
    established = len(dates) >= 2 and span_days >= MIN_PERSISTENCE_DAYS
    return {
        "score": 1.0 if established else 0.0,
        "status": "observed_across_distinct_dates" if established else (
            "observed_but_below_minimum_span" if len(dates) >= 2 else "unknown"
        ),
        "span_days": span_days if len(dates) >= 2 else None,
        "distinct_dates": [value.isoformat() for value in dates],
        "minimum_days": MIN_PERSISTENCE_DAYS,
        "calendar_date_basis": "event_timezone_when_available_else_utc",
        "event_ids": [str(event.id) for event in comparable],
    }


def _functional_impact_details(events: List[CareEvent]) -> List[Dict[str, Any]]:
    details = []
    for event in events:
        event_type = event.event_type.strip().lower() if isinstance(event.event_type, str) else ""
        domain = _FUNCTIONAL_EVENT_DOMAINS.get(event_type)
        if domain:
            details.append({
                "domain": domain, "event_type": event_type, "event_id": str(event.id),
                "direction": "unknown",
                "impact_eligible": True,
                "interpretation": "structured functional event recorded; direction and degree require caregiver review",
            })
            continue

        # Quick Check-In stores its selected care areas inside the original
        # caregiver-report payload. These are useful domain signals, but they
        # are not specific functional events and must not independently raise
        # the significance score or imply decline.
        if event_type != "quick_daily_checkin":
            continue
        try:
            event_payload = json.loads(event.description or "{}")
        except (TypeError, ValueError):
            continue
        quick = event_payload.get("quick_check_in") if isinstance(event_payload, dict) else None
        if not isinstance(quick, dict):
            continue
        if quick.get("epistemic_status") != "caregiver_reported":
            continue
        if quick.get("scope") != "selected_areas_only":
            continue
        if quick.get("kind") not in {"same_as_usual", "change", "concern", "uncertain"}:
            continue
        selected_areas = quick.get("selected_areas")
        if not isinstance(selected_areas, list):
            continue
        for area in sorted({
            value for value in selected_areas
            if isinstance(value, str) and value in QUICK_CHECK_IN_CARE_AREAS
        }):
            details.append({
                "domain": QUICK_CHECK_IN_FUNCTIONAL_DOMAINS[area],
                "event_type": event_type,
                "event_id": str(event.id),
                "care_area": area,
                "check_in_kind": quick.get("kind"),
                "epistemic_status": "caregiver_reported",
                "direction": "unknown",
                "impact_eligible": False,
                "interpretation": "caregiver selected this area in a check-in; this is not a specific or verified functional change",
            })
    return details


def _functional_impact(events: List[CareEvent]) -> bool:
    return any(
        detail.get("impact_eligible", True)
        for detail in _functional_impact_details(events)
    )


def _explicit_reporter_by_evidence_id(evidence_rows) -> dict[str, str]:
    """Return only explicitly attributed reporters; uploaders are not reporters."""
    return {
        str(row.id): str(row.reported_by_caregiver_id)
        for row in evidence_rows
        if row.reported_by_caregiver_id
    }


def _reviewed_independent_corroborated_events(
    db: Session, person_id: str, events: List[CareEvent],
    valid_evidence_ids: Optional[set[str]] = None,
) -> List[Dict[str, Any]]:
    """Require reviewed independent sources scoped to the specific care event.

    Different caregiver IDs alone are not corroboration. A pair must be
    explicitly reviewed as independent and linked to the event it supports.
    """
    corroborated = []
    independent_statuses = ("independent", "independent_source", "independently_observed")
    corroboration_types = ("corroborates", "independently_corroborates")
    candidate_evidence_ids = (
        set(valid_evidence_ids) if valid_evidence_ids is not None else {
            str(value) for event in events for value in (event.evidence_ids or []) if value
        }
    )
    latest_reviews = {}
    ambiguous_review_scopes = set()
    if candidate_evidence_ids:
        review_rows = db.query(EvidenceReviewRecord).filter(
            EvidenceReviewRecord.person_id == person_id,
            EvidenceReviewRecord.evidence_id.in_(sorted(candidate_evidence_ids)),
            EvidenceReviewRecord.review_type.in_(("quality", "reliability")),
        ).order_by(
            EvidenceReviewRecord.created_at.asc(),
            EvidenceReviewRecord.id.asc(),
        ).all()
        latest_reviews, ambiguous_review_scopes = latest_unique_rows_by_scope(
            review_rows, ("evidence_id", "review_type"), "created_at"
        )
    # A source explicitly judged insufficient, explicitly contested, or having
    # ambiguous latest review chronology cannot serve as independent corroboration.
    blocked_evidence_ids = {
        evidence_id
        for evidence_id in candidate_evidence_ids
        if (
            (evidence_id, "quality") in ambiguous_review_scopes
            or (evidence_id, "reliability") in ambiguous_review_scopes
            or (
                (review := latest_reviews.get((evidence_id, "quality"))) is not None
                and str(review.outcome or "").strip().casefold() == "insufficient"
            )
            or (
                (review := latest_reviews.get((evidence_id, "reliability"))) is not None
                and str(review.outcome or "").strip().casefold() == "contested"
            )
        )
    }
    corroboration_evidence_ids = candidate_evidence_ids - blocked_evidence_ids
    for event in events:
        source_ids = sorted({
            str(value) for value in (event.evidence_ids or []) if value
            and str(value) in corroboration_evidence_ids
        })
        if len(source_ids) < 2:
            continue
        # Load every event-scoped relationship for the candidate pair, not
        # only positive independent reviews. Otherwise a contradictory
        # shared-origin review is invisible and a stale positive row can
        # incorrectly establish corroboration.
        relationships = db.query(EvidenceSourceRelationship).filter(
            EvidenceSourceRelationship.person_id == person_id,
            EvidenceSourceRelationship.scope_type == "event",
            EvidenceSourceRelationship.scope_id == str(event.id),
            EvidenceSourceRelationship.source_evidence_id.in_(source_ids),
            EvidenceSourceRelationship.related_evidence_id.in_(source_ids),
        ).all()
        if not relationships:
            continue
        independent_pairs: set[tuple[str, str]] = set()
        shared_pairs: set[tuple[str, str]] = set()
        for relationship in relationships:
            left = str(relationship.source_evidence_id)
            right = str(relationship.related_evidence_id)
            if left == right:
                continue
            pair = tuple(sorted((left, right)))
            status = str(relationship.source_independence_status or "").strip().casefold()
            relationship_type = str(relationship.relationship_type or "").strip().casefold().replace("-", "_").replace(" ", "_")
            if (
                status in independent_statuses
                and relationship_type in corroboration_types
                and relationship.origin_group_key is None
            ):
                independent_pairs.add(pair)
            if (
                status in {"shared_origin", "copied_or_same_origin", "dependent", "not_independent"}
                or relationship_type in {"same_origin", "copied_from", "forwarded_from", "derived_from"}
                or relationship.origin_group_key is not None
            ):
                shared_pairs.add(pair)
        # Fail closed: any shared-origin declaration for the same pair
        # invalidates the positive independent classification pending review.
        conflicting_pairs = independent_pairs & shared_pairs
        accepted_pairs = independent_pairs - shared_pairs
        if not accepted_pairs:
            if conflicting_pairs:
                corroborated.append({
                    "event_id": str(event.id),
                    "pairs": [],
                    "conflicting_pairs": [
                        {"source_evidence_ids": list(pair), "status": "independence_conflict"}
                        for pair in sorted(conflicting_pairs)
                    ],
                    "status": "independence_conflict_requires_review",
                })
            continue
        evidence_rows = db.query(Evidence).filter(
            Evidence.person_id == person_id,
            Evidence.id.in_(source_ids),
        ).all()
        reporter_by_id = _explicit_reporter_by_evidence_id(evidence_rows)
        valid_pairs = []
        for left, right in sorted(accepted_pairs):
            if left not in reporter_by_id or right not in reporter_by_id:
                continue
            if reporter_by_id[left] == reporter_by_id[right]:
                continue
            supporting_reviews = [
                relationship for relationship in relationships
                if {
                    str(relationship.source_evidence_id),
                    str(relationship.related_evidence_id),
                } == {left, right}
                and str(relationship.source_independence_status or "").strip().casefold() in independent_statuses
                and str(relationship.relationship_type or "").strip().casefold().replace("-", "_").replace(" ", "_") in corroboration_types
                and relationship.origin_group_key is None
            ]
            valid_pairs.append({
                "source_evidence_ids": [left, right],
                "reporter_ids": sorted([reporter_by_id[left], reporter_by_id[right]]),
                "relationship_ids": sorted(str(item.id) for item in supporting_reviews),
                "status": "independence_conflict_reviewed" if (left, right) in (independent_pairs & shared_pairs) else "independent_reviewed",
            })
        if valid_pairs:
            corroborated.append({
                "event_id": str(event.id),
                "pairs": valid_pairs,
                "status": "reviewed_independent_sources_scoped_to_event",
            })
    return corroborated


def _independent_reporter_count(
    events: List[CareEvent], valid_evidence_ids: Optional[set[str]] = None
) -> int:
    """Maximum distinct reporter/source matches after collapsing shared sources."""
    rows = [event for event in events if event.created_by_caregiver_id]
    if not rows:
        return 0
    parent = list(range(len(rows)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left, right):
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    source_owner = {}
    for index, event in enumerate(rows):
        source_ids = {
            str(value) for value in (event.evidence_ids or []) if value
            and (valid_evidence_ids is None or str(value) in valid_evidence_ids)
        }
        if not source_ids:
            source_ids = {f"care_event:{event.id}"}
        for source_id in source_ids:
            if source_id in source_owner:
                union(index, source_owner[source_id])
            else:
                source_owner[source_id] = index

    group_reporters = {}
    for index, event in enumerate(rows):
        group_reporters.setdefault(find(index), set()).add(str(event.created_by_caregiver_id))
    reporter_to_group = {}

    def match(group, visited):
        for reporter in sorted(group_reporters[group]):
            if reporter in visited:
                continue
            visited.add(reporter)
            prior_group = reporter_to_group.get(reporter)
            if prior_group is None or match(prior_group, visited):
                reporter_to_group[reporter] = group
                return True
        return False

    count = 0
    for group in sorted(group_reporters):
        if match(group, set()):
            count += 1
    return count


def assess_change(
    db: Session,
    change: Change,
    baseline: Optional[Baseline],
    comparison: Dict[str, Any],
    events: List[CareEvent],
    now: datetime,
) -> SignificanceAssessment:
    now = _ensure_utc(now) or datetime.now(timezone.utc)
    events = _eligible_assessment_events(events, change.person_id, now, db=db)
    valid_evidence_ids = _eligible_source_evidence_ids(db, events, change.person_id)
    person_id = change.person_id
    subject_type = change.subject_type
    subject_id = change.subject_id

    coverage_comparable = (
        comparison.get("baseline_coverage_status") == "covered"
        and comparison.get("current_coverage_status") == "covered"
    )
    # A rate delta is meaningful only when both observation windows are explicitly
    # covered. Unknown coverage must never become an infinite or high-magnitude change.
    relative_change = (
        _float(comparison.get("relative_change_percent"))
        if coverage_comparable else None
    )
    baseline_conf_enum = _baseline_confidence(
        comparison.get("baseline_confidence", "insufficient")
    )

    baseline_event_count = (baseline.event_count if baseline else 0)
    # Cessation assessments carry prior baseline events as supporting history;
    # those rows must not be re-counted as current-window occurrences.
    current_count = (
        int(change.current_count or 0)
        if change.change_type.value == "cessation"
        else len({str(event.id) for event in events})
    )
    # Event IDs are the assessment's derived occurrence records. Evidence
    # IDs are eligible only while the underlying person-scoped source remains
    # live; retain withdrawn links in the immutable source snapshot below for
    # audit, but never let them support a score or dimension.
    eligible_source_ids = {
        str(event.id) for event in events
    } | set(valid_evidence_ids)
    evidence_ids = [
        str(source_id) for source_id in (change.evidence_ids or [])
        if str(source_id) in eligible_source_ids
    ]
    reporter_ids = list(dict.fromkeys(
        str(event.created_by_caregiver_id)
        for event in events
        if event.created_by_caregiver_id
    ))
    reporters = _resolve_reporters(db, events)

    magnitude_score = 0.0
    if relative_change is not None:
        magnitude_score = min(abs(relative_change) / 100.0, 1.0)
        if math.isinf(relative_change) and current_count > 0:
            magnitude_score = 1.0

    novelty = 1.0 if baseline_event_count == 0 and comparison.get("baseline_coverage_status") == "covered" else 0.0
    recurrence = 1.0 if current_count >= 2 else 0.0

    persistence_measurement = _persistence_measurement(events)
    temporally_comparable_events = _temporally_comparable_events(events)
    distinct_observation_dates = [
        datetime.fromisoformat(value).date()
        for value in persistence_measurement["distinct_dates"]
    ]
    event_span_days = int(persistence_measurement["span_days"] or 0)
    persistence_score = float(persistence_measurement["score"])
    clustering = 1.0 if (
        len(temporally_comparable_events) >= 2 and event_span_days <= 14
    ) else 0.0

    functional_details = _functional_impact_details(events)
    functional = any(detail.get("impact_eligible", True) for detail in functional_details)
    functional_score = 1.0 if functional else 0.0

    # Reporter diversity is descriptive only. Corroboration requires an
    # explicit, person-scoped, source-independence review linked to this event.
    reporter_source_pair_candidates = _independent_reporter_count(events, valid_evidence_ids)
    reviewed_corroboration = _reviewed_independent_corroborated_events(
        db, person_id, events, valid_evidence_ids
    )
    corroboration_score = min(sum(
        1 for item in reviewed_corroboration
        if item.get("status") == "reviewed_independent_sources_scoped_to_event"
    ), 1.0)

    associations = _contextual_associations(db, person_id, events, now)
    contextual_score = 1.0 if associations else 0.0

    evidence_confidence = (
        _baseline_confidence_score(baseline_conf_enum) * 0.55
        + 0.45 * (0.6 if reporters else 0.3)
    )
    evidence_confidence = round(min(max(evidence_confidence, 0.0), 1.0), 3)

    evidence_status = _evidence_status_from_events(
        db, events, person_id, subject_type, subject_id, valid_evidence_ids
    )

    dims: List[Dict[str, Any]] = [
        {"name": "magnitude", "score": round(magnitude_score, 3), "label": _magnitude_label(change, relative_change),
         "evidence_ids": [e for e in evidence_ids if e != (baseline.id if baseline else None)]},
        {"name": "persistence", "score": round(persistence_score, 3),
         "label": (
             f"Reports were recorded on {len(distinct_observation_dates)} different dates over {event_span_days} days. "
             "This shows persistence in the records only; it does not show that the issue continued between reports."
             if len(distinct_observation_dates) >= 2
             else "There are not enough clearly dated reports to tell how long this change lasted."
         ),
         "measurement_status": persistence_measurement["status"],
         "minimum_persistence_days": persistence_measurement["minimum_days"],
         "observed_span_days": event_span_days if len(distinct_observation_dates) >= 2 else None,
         "distinct_observation_dates": [value.isoformat() for value in distinct_observation_dates],
         "evidence_ids": [event.id for event in temporally_comparable_events]},
        {"name": "novelty", "score": round(novelty, 3),
         "label": (
             "No earlier report was found during a period when records were being kept; this does not prove it never happened." if novelty
             else (
                 "There is not enough earlier information to tell whether this is new."
                 if baseline_event_count == 0 else "Earlier reports of this were also recorded."
             )
         ),
         "evidence_ids": [] if novelty else list(evidence_ids)},
        {"name": "recurrence", "score": round(recurrence, 3),
         "label": f"{current_count} separate report(s) were recorded during this period.", "evidence_ids": [e.id for e in events]},
        {"name": "deviation_from_baseline", "score": round(magnitude_score, 3),
         "label": "Compared with the person's earlier records." if coverage_comparable else "A fair comparison is not possible because records may be incomplete.", "evidence_ids": list(evidence_ids)},
        {"name": "clustering", "score": round(clustering, 3),
         "label": "Several reports were recorded close together." if clustering else "The available reports do not show a close grouping.",
         "evidence_ids": [e.id for e in events]},
        {"name": "functional_consequence", "score": round(functional_score, 3),
         "label": (
             "A specific structured functional event was recorded; direction and degree need review."
             if functional else
             "A caregiver selected one or more care areas in a check-in; this is a reported signal, not a verified functional change."
             if functional_details else
             "No structured functional event or selected care area was linked to these reports."
         ),
         "domains": functional_details,
         "evidence_ids": [item["event_id"] for item in functional_details]},
        {"name": "corroboration", "score": round(corroboration_score, 3),
         "label": ("Separate, independently recorded sources support this report." if reviewed_corroboration else "Independent confirmation has not been established."), "measurement_status": "assessed" if reviewed_corroboration else "not_established", "reporter_source_pair_candidates": reporter_source_pair_candidates, "reviewed_corroboration": reviewed_corroboration, "evidence_ids": [item["event_id"] for item in reviewed_corroboration]},
        {"name": "contextual_relevance", "score": round(contextual_score, 3),
         "label": f"{len(associations)} other care event(s) were recorded within two weeks; this does not show they caused the change." if associations
         else "No other care events were recorded nearby in time.",
         "evidence_ids": [a["id"] for a in associations]},
        {"name": "uncertainty", "score": round(1.0 - evidence_confidence, 3),
         "label": _uncertainty_label(baseline_conf_enum, evidence_status, current_count),
         "evidence_ids": list(evidence_ids)},
    ]

    possible_context: List[str] = []
    if len(distinct_observation_dates) >= 2:
        possible_context.append(
            f"Reports were recorded on {len(distinct_observation_dates)} different dates over {event_span_days} days. "
            "This does not show that the change continued between those dates."
        )
    else:
        possible_context.append("There are not enough clearly dated reports to tell how long this change lasted.")
    if (
        comparison.get("baseline_coverage_status") == "covered"
        and comparison.get("current_coverage_status") == "covered"
    ):
        possible_context.append(
            "Records were kept during both comparison periods. This makes the counts more useful, but it does not prove that every event was recorded."
        )
    else:
        possible_context.append(
            "The record may not include everything that happened during both periods, so the counts may not be directly comparable."
        )
    if evidence_status == EvidenceStatus.REPORTED:
        possible_context.append("These details were reported by caregivers and have not been confirmed by a care professional.")
    if functional_score == 0.0:
        possible_context.append("No change in everyday activities was linked to these reports.")
    if not associations:
        possible_context.append("No other care events were recorded close to these dates.")
    else:
        possible_context.append("Other care events were recorded close to these dates. This does not show that one caused another.")
    if baseline_conf_enum in (BaselineConfidence.LOW, BaselineConfidence.INSUFFICIENT):
        possible_context.append("There are too few earlier records to describe a reliable usual pattern.")
    if baseline and baseline.documentation_bias_flag:
        possible_context.append("The amount of recording changed, so more entries may reflect more reporting rather than a real change.")

    verdict, significance_confidence = _decide_verdict(
        change, baseline_event_count, current_count, magnitude_score, recurrence,
        novelty, persistence_score, corroboration_score, contextual_score,
        functional_score, evidence_status, evidence_confidence,
    )

    attention_candidate = (
        verdict == SignificanceVerdict.MEANINGFUL_CANDIDATE
        and evidence_status != EvidenceStatus.CONTRADICTORY
        and (novelty == 1.0 or recurrence == 1.0 or magnitude_score >= 0.7 or clustering == 1.0 or functional_score == 1.0)
        and (corroboration_score >= 0.3 or functional_score == 1.0 or persistence_score >= 0.5)
    )
    # Do not turn one uncorroborated, non-functional report into an
    # automatic follow-up. The verdict logic above deliberately classifies
    # that case as insufficient evidence; the persisted follow-up flag must
    # preserve the same boundary instead of reintroducing a task downstream.
    isolated_unverified_report = (
        current_count == 1
        and evidence_status == EvidenceStatus.REPORTED
        and recurrence == 0.0
        and functional_score == 0.0
        and corroboration_score < 0.3
        and contextual_score == 0.0
    )
    follow_up_candidate = (
        verdict == SignificanceVerdict.MEANINGFUL_CANDIDATE
        or (
            verdict == SignificanceVerdict.INSUFFICIENT_EVIDENCE
            and not isolated_unverified_report
        )
    )

    explanation = _build_explanation(
        change, baseline, comparison, events, reporters, evidence_status, verdict,
        significance_confidence, possible_context,
    )

    source_snapshot = [
        {
            "id": str(event.id),
            "event_type": event.event_type,
            "title": event.title,
            "description": event.description,
            "tags": list(event.tags or []),
            "location": event.location,
            "status": event.status,
            "occurred_at": _ensure_utc(event.occurred_at).isoformat() if event.occurred_at else None,
            "precision": getattr(event, "occurred_at_precision", None) or "unknown",
            "timezone": getattr(event, "occurred_at_timezone", None),
            "recorded_at": _ensure_utc(event.recorded_at).isoformat() if event.recorded_at else None,
            "evidence_ids": sorted(str(value) for value in (event.evidence_ids or [])),
            "reporter_id": str(event.created_by_caregiver_id) if event.created_by_caregiver_id else None,
        }
        for event in sorted(events, key=lambda item: str(item.id))
    ]
    event_ids = sorted({str(event.id) for event in events if event.id})
    source_reference_ids = sorted({
        str(source_id)
        for event in events for source_id in (event.evidence_ids or [])
        if source_id
    } | {
        str(source_id) for source_id in (change.evidence_ids or []) if source_id
    })

    event_evidence_ids = {
        str(source_id) for event in events for source_id in (event.evidence_ids or [])
        if source_id
    }
    # Snapshot every conflict that is directly tied to this subject or its
    # evidence. Include resolved conflicts as historical inputs; a resolved
    # label does not erase the review decision or any recorded remainder.
    all_person_conflicts = db.query(Contradiction).filter(
        Contradiction.person_id == person_id
    ).order_by(Contradiction.created_at.asc(), Contradiction.id.asc()).all()
    relevant_conflict_rows = []
    for row in all_person_conflicts:
        row_evidence_ids = {str(value) for value in (row.evidence_ids or []) if value}
        row_assertion_ids = {str(value) for value in (row.source_assertion_ids or []) if value}
        if (
            row_evidence_ids.intersection(event_evidence_ids)
            or row_assertion_ids.intersection(source_reference_ids)
            or (row.subject_type == subject_type and row.subject_id == subject_id)
        ):
            relevant_conflict_rows.append(row)
    relevant_conflict_ids = [str(row.id) for row in relevant_conflict_rows]
    conflict_resolution_rows = (
        db.query(ContradictionResolutionEvent).filter(
            ContradictionResolutionEvent.person_id == person_id,
            ContradictionResolutionEvent.contradiction_id.in_(relevant_conflict_ids),
        ).order_by(
            ContradictionResolutionEvent.created_at.asc(),
            ContradictionResolutionEvent.id.asc(),
        ).all()
        if relevant_conflict_ids else []
    )
    # Assertions can be linked to evidence without a source_event_id (notably
    # accepted document-review claims). Include those exact same-person claims
    # in the assessment snapshot instead of assuming event linkage is universal.
    all_person_assertions = db.query(CareAssertion).filter(
        CareAssertion.person_id == person_id
    ).all()
    current_assertion_ids, currentness_established = load_current_assertion_ids(db, person_id)
    relevant_assertions = [
        row for row in all_person_assertions
        if currentness_established and str(row.id) in current_assertion_ids
        if (
            str(row.id) in set(source_reference_ids)
            or str(row.source_event_id or "") in set(event_ids)
            or bool(
                {str(value) for value in (row.evidence_ids or []) if value}
                .intersection(set(source_reference_ids))
            )
        )
    ]
    source_reference_snapshot = []
    if source_reference_ids:
        for row in db.query(Evidence).filter(
            Evidence.person_id == person_id,
            Evidence.id.in_(source_reference_ids),
        ).order_by(Evidence.id.asc()).all():
            source_reference_snapshot.append({
                "record_type": "evidence", "id": str(row.id),
                "status": row.evidence_status, "epistemic_status": row.epistemic_status,
                "evidence_kind": row.evidence_kind, "source_type": row.source_type,
                "reported_by_caregiver_id": str(row.reported_by_caregiver_id) if row.reported_by_caregiver_id else None,
                "uploaded_by_caregiver_id": str(row.uploaded_by_caregiver_id) if row.uploaded_by_caregiver_id else None,
                "occurred_at": _ensure_utc(row.occurred_at).isoformat() if row.occurred_at else None,
                "precision": row.occurred_at_precision,
                "ingested_at": _ensure_utc(row.ingested_at).isoformat() if row.ingested_at else None,
                "source_text_sha256": row.source_text_sha256,
            })
        for row in db.query(EvidenceObservation).filter(
            EvidenceObservation.person_id == person_id,
            or_(
                EvidenceObservation.id.in_(source_reference_ids),
                EvidenceObservation.evidence_id.in_(source_reference_ids),
            ),
        ).order_by(EvidenceObservation.id.asc()).all():
            source_reference_snapshot.append({
                "source_type": "evidence_observation", "id": str(row.id),
                "evidence_id": str(row.evidence_id),
                "epistemic_status": row.epistemic_status,
                "subject_label": row.subject_label, "attribute": row.attribute,
                "value_text": row.value_text, "normalized_value": row.normalized_value,
                "units": row.units, "source_passage_sha256": hashlib.sha256(str(row.source_passage or "").encode("utf-8")).hexdigest(),
                "occurred_at": _ensure_utc(row.occurred_at).isoformat() if row.occurred_at else None,
                "precision": row.occurred_at_precision,
                "supersedes_observation_id": row.supersedes_observation_id,
                "negated": row.negated, "hedge_marker": row.hedge_marker,
                "ambiguity_note": row.ambiguity_note,
            })
        for row in sorted(relevant_assertions, key=lambda item: str(item.id)):
            source_reference_snapshot.append({
                "source_type": "care_assertion", "id": str(row.id),
                "subject_type": row.subject_type, "subject_id": row.subject_id,
                "field": row.field, "assertion_kind": row.assertion_kind,
                "asserted_value": row.asserted_value,
                "source_label": row.source_label,
                "source_text_sha256": hashlib.sha256(str(row.source_text or "").encode("utf-8")).hexdigest(),
                "assertion_status": row.assertion_status,
                "epistemic_state": row.epistemic_state,
                "observed_at": _ensure_utc(row.observed_at).isoformat() if row.observed_at else None,
                "recorded_at": _ensure_utc(row.recorded_at).isoformat() if row.recorded_at else None,
                "source_event_id": row.source_event_id,
                "evidence_ids": sorted(str(value) for value in (row.evidence_ids or [])),
            })
        for row in db.query(EvidenceReviewRecord).filter(
            EvidenceReviewRecord.person_id == person_id,
            EvidenceReviewRecord.evidence_id.in_(source_reference_ids),
        ).order_by(EvidenceReviewRecord.evidence_id.asc(), EvidenceReviewRecord.created_at.asc()).all():
            source_reference_snapshot.append({
                "source_type": "evidence_review", "id": str(row.id),
                "evidence_id": str(row.evidence_id), "review_type": row.review_type,
                "outcome": row.outcome, "policy_version": row.policy_version,
                "criteria": row.criteria,
                "rationale_sha256": hashlib.sha256(
                    str(row.rationale or "").encode("utf-8")
                ).hexdigest(),
                "source_attribution_sha256": hashlib.sha256(
                    str(row.source_attribution_snapshot or "").encode("utf-8")
                ).hexdigest(),
                "reviewed_by_caregiver_id": (
                    str(row.reviewed_by_caregiver_id)
                    if row.reviewed_by_caregiver_id else None
                ),
                "request_fingerprint": row.request_fingerprint,
                "created_at": _ensure_utc(row.created_at).isoformat() if row.created_at else None,
            })
        for row in db.query(DocumentReviewEvent).filter(
            DocumentReviewEvent.person_id == person_id,
            DocumentReviewEvent.source_evidence_id.in_(source_reference_ids),
        ).order_by(
            DocumentReviewEvent.source_evidence_id.asc(),
            DocumentReviewEvent.created_at.asc(),
            DocumentReviewEvent.id.asc(),
        ).all():
            before_digest = hashlib.sha256(
                json.dumps(row.before_state, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
            ).hexdigest()
            after_digest = hashlib.sha256(
                json.dumps(row.after_state, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
            ).hexdigest()
            source_reference_snapshot.append({
                "source_type": "document_review_event", "id": str(row.id),
                "analysis_id": str(row.analysis_id),
                "source_evidence_id": str(row.source_evidence_id),
                "candidate_index": row.candidate_index,
                "decision_version": row.decision_version,
                "decision": row.decision,
                "rationale_sha256": hashlib.sha256(str(row.rationale or "").encode("utf-8")).hexdigest(),
                "before_state_sha256": before_digest,
                "after_state_sha256": after_digest,
                "resulting_assertion_id": str(row.resulting_assertion_id) if row.resulting_assertion_id else None,
                "caregiver_id": str(row.caregiver_id),
                "created_at": _ensure_utc(row.created_at).isoformat() if row.created_at else None,
            })
        relationship_rows = db.query(EvidenceSourceRelationship).filter(
            EvidenceSourceRelationship.person_id == person_id,
            or_(
                EvidenceSourceRelationship.source_evidence_id.in_(source_reference_ids),
                EvidenceSourceRelationship.related_evidence_id.in_(source_reference_ids),
            ),
        ).order_by(EvidenceSourceRelationship.id.asc()).all()
        for row in relationship_rows:
            source_reference_snapshot.append({
                "source_type": "evidence_source_relationship", "id": str(row.id),
                "source_evidence_id": str(row.source_evidence_id),
                "related_evidence_id": str(row.related_evidence_id),
                "relationship_type": row.relationship_type,
                "source_independence_status": row.source_independence_status,
                "scope_type": row.scope_type, "scope_id": row.scope_id,
                "origin_group_key": row.origin_group_key,
            })

    fingerprint_payload = {
        "algorithm_version": SIGNIFICANCE_ALGORITHM_VERSION,
        "functional_domain_registry": {
            "version": FUNCTIONAL_DOMAIN_REGISTRY_VERSION,
            "registered_domains": sorted(FUNCTIONAL_DOMAINS),
            "event_domains": FUNCTIONAL_EVENT_DOMAINS,
            "quick_check_in_areas": sorted(QUICK_CHECK_IN_CARE_AREAS),
            "quick_check_in_domains": QUICK_CHECK_IN_FUNCTIONAL_DOMAINS,
        },
        "person_id": str(person_id),
        # Currentness is a required dependency for using CareAssertion rows.
        # Persist its outcome in the fingerprint so an assessment that had to
        # omit assertions cannot be mistaken for a complete source review.
        "source_coverage": {
            "care_assertions": {
                "status": "available" if currentness_established else "unavailable_currentness_check",
                "current_assertions_in_scope": len(relevant_assertions),
            },
        },
        "change": {
            "id": str(change.id),
            "subject_type": change.subject_type,
            "subject_id": change.subject_id,
            "change_type": change.change_type.value,
            "previous_state": change.previous_state,
            "current_state": change.current_state,
            "previous_count": change.previous_count,
            "current_count": current_count,
            "baseline_coverage_status": change.baseline_coverage_status,
            "current_coverage_status": change.current_coverage_status,
            "time_provenance": change.time_provenance,
        },
        "baseline": ({
            "id": str(baseline.id),
            "window_start": _ensure_utc(baseline.window_start).isoformat() if baseline.window_start else None,
            "window_end": _ensure_utc(baseline.window_end).isoformat() if baseline.window_end else None,
            "event_count": baseline.event_count,
            "coverage_status": baseline.coverage_status,
            "history_completeness": baseline.history_completeness,
            "analysis_version": baseline.analysis_version,
            "evidence_ids": sorted(str(value) for value in (baseline.evidence_ids or [])),
        } if baseline else None),
        "change_evidence_ids": sorted(str(value) for value in (change.evidence_ids or [])),
        "events": source_snapshot,
        "source_reference_snapshot": source_reference_snapshot,
        "contextual_association_ids": sorted(str(item["id"]) for item in associations),
        "relevant_conflicts": [
            {
                "id": str(row.id), "subject_type": row.subject_type,
                "subject_id": row.subject_id, "field": row.field,
                "description": row.description, "event_id": row.event_id,
                "effective_from": _ensure_utc(row.effective_from).isoformat() if row.effective_from else None,
                "effective_to": _ensure_utc(row.effective_to).isoformat() if row.effective_to else None,
                "resolution_status": row.resolution_status,
                "resolution_notes": row.resolution_notes,
                "resolution_scope": row.resolution_scope,
                "unresolved_remainder": row.unresolved_remainder,
                "evidence_ids": sorted(str(value) for value in (row.evidence_ids or [])),
                "source_assertion_ids": sorted(str(value) for value in (row.source_assertion_ids or [])),
                "resolved_at": _ensure_utc(row.resolved_at).isoformat() if row.resolved_at else None,
                "resolved_by": row.resolved_by_caregiver_id,
            }
            for row in relevant_conflict_rows
        ],
        "conflict_resolution_history": [
            {
                "id": str(row.id), "contradiction_id": str(row.contradiction_id),
                "previous_status": row.previous_status, "new_status": row.new_status,
                "rationale": row.rationale, "resolution_scope": row.resolution_scope,
                "unresolved_remainder": row.unresolved_remainder,
                "evidence_ids": sorted(str(value) for value in (row.evidence_ids or [])),
                "actor_caregiver_id": row.actor_caregiver_id,
                "created_at": _ensure_utc(row.created_at).isoformat() if row.created_at else None,
            }
            for row in conflict_resolution_rows
        ],
    }
    evidence_fingerprint = hashlib.sha256(
        json.dumps(fingerprint_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()

    # Persist the complete, versioned inputs, not just their digest. A digest
    # can detect a changed source set but cannot reconstruct what the assessor
    # saw after source records are corrected, withdrawn, or superseded.
    def snapshot_safe(value):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if isinstance(value, dict):
            return {str(key): snapshot_safe(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [snapshot_safe(item) for item in value]
        return value

    persisted_source_snapshot = json.loads(json.dumps(snapshot_safe({
        "snapshot_version": SIGNIFICANCE_SOURCE_SNAPSHOT_VERSION,
        "algorithm_version": SIGNIFICANCE_ALGORITHM_VERSION,
        "functional_domain_registry": fingerprint_payload["functional_domain_registry"],
        "captured_at": now.isoformat(),
        "person_id": str(person_id),
        "change": {
            "id": str(change.id),
            "subject_type": change.subject_type,
            "subject_id": change.subject_id,
            "change_type": change.change_type.value,
            "change_direction": change.change_direction.value if change.change_direction else None,
            "previous_state": change.previous_state,
            "current_state": change.current_state,
            "previous_count": change.previous_count,
            "current_count": change.current_count,
            "baseline_coverage_status": change.baseline_coverage_status,
            "current_coverage_status": change.current_coverage_status,
            "source_snapshot_fingerprint": change.source_snapshot_fingerprint,
        },
        "baseline": fingerprint_payload["baseline"],
        "comparison": comparison,
        "events": source_snapshot,
        "source_coverage": fingerprint_payload["source_coverage"],
        "source_records": source_reference_snapshot,
        "fingerprint_payload": fingerprint_payload,
        "fingerprint_sha256": evidence_fingerprint,
        "contextual_associations": associations,
        "reviewed_corroboration": reviewed_corroboration,
        "reporter_source_pair_candidates": reporter_source_pair_candidates,
        "relevant_conflicts": fingerprint_payload["relevant_conflicts"],
        "conflict_resolution_history": fingerprint_payload["conflict_resolution_history"],
    }), sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str, allow_nan=False))

    assessment = SignificanceAssessment(
        person_id=person_id,
        subject_type=subject_type,
        subject_id=subject_id,
        target_type="change",
        target_id=change.id,
        baseline_id=baseline.id if baseline else None,
        verdict=verdict,
        evidence_status=evidence_status,
        significance_confidence=round(significance_confidence, 3),
        evidence_confidence=evidence_confidence,
        dimensions=dims,
        possible_context=possible_context,
        reporters=reporters,
        attention_candidate=attention_candidate,
        follow_up_candidate=follow_up_candidate,
        explanation=explanation,
        evidence_ids=evidence_ids,
        algorithm_version=SIGNIFICANCE_ALGORITHM_VERSION,
        evidence_fingerprint=evidence_fingerprint,
        source_snapshot=persisted_source_snapshot,
        reassessment_reason="initial_assessment",
    )
    db.add(assessment)
    db.flush()

    dependency_rows = {}

    def add_dependency(source_type, source_id, evidence_role, *, occurred_at=None,
                       recorded_at=None, temporal_precision="unknown",
                       source_status="referenced", source_caregiver_id=None):
        if source_id:
            dependency_rows[(source_type, str(source_id), evidence_role)] = {
                "occurred_at": occurred_at, "recorded_at": recorded_at,
                "temporal_precision": temporal_precision or "unknown",
                "source_status": source_status or "unknown",
                "source_caregiver_id": source_caregiver_id,
            }

    for event in events:
        add_dependency(
            "care_event", event.id, "contributing_event",
            occurred_at=event.occurred_at, recorded_at=event.recorded_at,
            temporal_precision=getattr(event, "occurred_at_precision", None),
            source_status=event.status,
            source_caregiver_id=event.created_by_caregiver_id,
        )

    referenced_ids = {
        str(source_id)
        for event in events for source_id in (event.evidence_ids or [])
        if source_id
    }
    referenced_ids.update(
        str(source_id) for source_id in (change.evidence_ids or []) if source_id
    )
    if referenced_ids:
        for row in db.query(Evidence).filter(
            Evidence.person_id == person_id,
            Evidence.id.in_(sorted(referenced_ids)),
        ).all():
            add_dependency(
                "evidence", row.id, "supporting_evidence",
                occurred_at=row.occurred_at, recorded_at=row.ingested_at,
                temporal_precision=row.occurred_at_precision,
                source_status=row.evidence_status or row.epistemic_status or "recorded",
                source_caregiver_id=row.reported_by_caregiver_id or row.uploaded_by_caregiver_id,
            )
        for row in db.query(EvidenceReviewRecord).filter(
            EvidenceReviewRecord.person_id == person_id,
            EvidenceReviewRecord.evidence_id.in_(sorted(referenced_ids)),
        ).all():
            add_dependency(
                "evidence_review_record", row.id, "evidence_quality_review",
                recorded_at=row.created_at, temporal_precision="unknown",
                source_status=row.outcome,
                source_caregiver_id=row.reviewed_by_caregiver_id,
            )
        for row in db.query(EvidenceObservation).filter(
            EvidenceObservation.person_id == person_id,
            or_(
                EvidenceObservation.id.in_(sorted(referenced_ids)),
                EvidenceObservation.evidence_id.in_(sorted(referenced_ids)),
            ),
        ).all():
            add_dependency(
                "evidence_observation", row.id, "structured_observation",
                occurred_at=row.occurred_at or row.observed_at,
                recorded_at=row.recorded_at,
                temporal_precision=row.occurred_at_precision,
                source_status=row.epistemic_status,
                source_caregiver_id=row.observer_caregiver_id or row.created_by_caregiver_id,
            )
            add_dependency(
                "evidence", row.evidence_id, "observation_source_document",
                source_status="source_document",
            )
        for row in db.query(CareAssertion).filter(
            CareAssertion.person_id == person_id,
            or_(
                CareAssertion.id.in_(sorted(referenced_ids)),
                CareAssertion.source_event_id.in_(event_ids or ["__no_matching_event__"]),
            ),
        ).all():
            add_dependency(
                "care_assertion", row.id, "source_attributed_assertion",
                occurred_at=row.observed_at, recorded_at=row.recorded_at,
                temporal_precision="unknown", source_status=row.assertion_status,
                source_caregiver_id=row.created_by_caregiver_id,
            )

    if source_reference_ids:
        for row in db.query(DocumentReviewEvent).filter(
            DocumentReviewEvent.person_id == person_id,
            DocumentReviewEvent.source_evidence_id.in_(source_reference_ids),
        ).order_by(DocumentReviewEvent.created_at.asc(), DocumentReviewEvent.id.asc()).all():
            add_dependency(
                "document_review_event", row.id, "document_review_decision",
                occurred_at=None, recorded_at=row.created_at,
                temporal_precision="unknown", source_status=row.decision,
                source_caregiver_id=row.caregiver_id,
            )

    if baseline:
        add_dependency(
            "baseline", baseline.id, "comparison_baseline",
            occurred_at=baseline.window_end, recorded_at=baseline.created_at,
            temporal_precision="date", source_status=baseline.coverage_status,
        )

    for association in associations:
        add_dependency(
            "care_event", association.get("id"), "contextual_association",
            occurred_at=None, recorded_at=None,
            temporal_precision="unknown", source_status="associated_not_causal",
        )

    for contradiction in relevant_conflict_rows:
        add_dependency(
            "contradiction", contradiction.id, "related_conflict",
            source_status=contradiction.resolution_status,
        )
    for resolution in conflict_resolution_rows:
        add_dependency(
            "contradiction_resolution_event", resolution.id, "conflict_resolution_history",
            recorded_at=resolution.created_at,
            source_status=resolution.new_status,
            source_caregiver_id=resolution.actor_caregiver_id,
        )

    for (source_type, source_id, evidence_role), metadata in dependency_rows.items():
        db.add(SignificanceAssessmentEvidence(
            assessment_id=assessment.id, person_id=person_id,
            source_type=source_type, source_id=source_id, evidence_role=evidence_role,
            occurred_at=metadata["occurred_at"], recorded_at=metadata["recorded_at"],
            temporal_precision=metadata["temporal_precision"], source_status=metadata["source_status"],
            source_caregiver_id=metadata["source_caregiver_id"],
        ))
    db.flush()

    change.significance_assessment_id = assessment.id
    change.significance_verdict = verdict
    change.attention_candidate = attention_candidate
    change.follow_up_candidate = follow_up_candidate
    return assessment


def _resolve_reporters(db: Session, events: List[CareEvent]) -> List[str]:
    seen = []
    for e in events:
        if e.created_by_caregiver_id and e.created_by_caregiver_id not in seen:
            seen.append(e.created_by_caregiver_id)
    if not seen:
        return []
    rows = dict(
        db.query(Caregiver.id, Caregiver.name)
        .filter(Caregiver.id.in_(seen))
        .all()
    )
    return [rows.get(r, r) for r in seen]


def _magnitude_label(change: Change, relative_change: Optional[float]) -> str:
    if relative_change is None:
        if change.change_type.value == "emergence":
            return "first observed in available records; prior absence is not established"
        return "unquantified"
    if math.isinf(relative_change):
        return "infinite (absent -> present)"
    return f"{relative_change:.1f}% relative to baseline"


def _uncertainty_label(baseline_conf, evidence_status, current_count) -> str:
    if evidence_status == EvidenceStatus.CONTRADICTORY:
        return "conflicting observations exist"
    if baseline_conf in (BaselineConfidence.LOW, BaselineConfidence.INSUFFICIENT):
        return "baseline is sparse; significance uncertain"
    return "standard uncertainty"


def _decide_verdict(change, baseline_count, current_count, magnitude, recurrence,
                    novelty, persistence, corroboration, contextual, functional,
                    evidence_status, evidence_confidence):
    if current_count == 0 and baseline_count == 0:
        return SignificanceVerdict.NOT_MEANINGFUL, 0.0

    if evidence_status == EvidenceStatus.CONTRADICTORY:
        base = max(0.0, 0.5 - evidence_confidence)
        return SignificanceVerdict.INSUFFICIENT_EVIDENCE, round(base, 3)

    ctype = change.change_type.value

    if ctype == "cessation":
        strong_baseline = baseline_count >= 2
        if strong_baseline and current_count == 0:
            sig = 0.6 + 0.3 * evidence_confidence
            return SignificanceVerdict.MEANINGFUL_CANDIDATE, round(sig, 3)
        return SignificanceVerdict.NOT_MEANINGFUL, round(0.3 * evidence_confidence, 3)

    if ctype in ("emergence", "onset", "increase", "recurrence", "persistence"):
        is_novel = novelty == 1.0
        is_recurrent = recurrence == 1.0
        strong_signal = magnitude >= 0.5
        corroborated = corroboration >= 0.3
        contextualized = contextual == 1.0
        functional_impact = functional == 1.0
        sustained = persistence >= 0.5

        evidence_factor = 0.5 + 0.5 * evidence_confidence

        # Structured functional-impact events (for example, a recorded fall or
        # injury) can warrant caregiver review without pretending an unknown
        # historical baseline is established.
        if functional_impact and current_count > 0:
            return SignificanceVerdict.MEANINGFUL_CANDIDATE, round(0.55 * evidence_factor, 3)

        # A single unverified report of a non-functional, non-high-signal
        # observation (e.g. "seemed tired today") is insufficient evidence of
        # meaningful change. It may prompt a clarifying question, not attention.
        if (
            current_count == 1
            and not is_recurrent
            and not functional_impact
            and not corroborated
            and not contextualized
        ):
            return SignificanceVerdict.INSUFFICIENT_EVIDENCE, round(0.35 * evidence_factor, 3)

        if (is_novel or is_recurrent) and (
            strong_signal or sustained or corroborated or functional_impact or contextualized
        ):
            if is_novel and not is_recurrent and not corroborated and not sustained:
                sig = 0.55 * evidence_factor
            else:
                sig = (
                    0.6
                    + 0.25 * max(magnitude, persistence, corroboration)
                    + 0.15 * (1 if (contextualized or functional_impact) else 0)
                ) * evidence_factor
            return SignificanceVerdict.MEANINGFUL_CANDIDATE, round(min(sig, 0.9), 3)

        if strong_signal and (corroborated or sustained or functional_impact or contextualized):
            sig = 0.5 * evidence_factor
            return SignificanceVerdict.MEANINGFUL_CANDIDATE, round(sig, 3)

        if baseline_count > 0 and magnitude < 0.5 and not (is_recurrent or sustained):
            return SignificanceVerdict.NOT_MEANINGFUL, round(0.2 * evidence_confidence, 3)

    return SignificanceVerdict.INSUFFICIENT_EVIDENCE, round(0.3 * evidence_confidence, 3)


def _build_explanation(change, baseline, comparison, events, reporters,
                       evidence_status, verdict, sig_conf, possible_context):
    subject = str(change.subject_type or "care").replace("_", " ")
    change_labels = {
        "onset": "a new kind of report has appeared",
        "emergence": "a new kind of report has appeared",
        "increase": "more reports have been recorded",
        "decrease": "fewer reports have been recorded",
        "recurrence": "this has been reported again",
        "cessation": "recent reports have stopped",
        "transition": "the recorded information has changed",
        "persistence": "reports have appeared over time",
        "fluctuation": "reports have varied over time",
        "stabilization": "reports have become more consistent",
        "recovery": "reports suggest a possible improvement",
        "disappearance": "recent reports are no longer appearing",
    }
    parts = [
        f"SolenOS noticed that {subject} records may have changed: "
        f"{change_labels.get(change.change_type.value, 'the recorded information may have changed')}."
    ]

    both_periods_covered = (
        comparison.get("baseline_coverage_status") == "covered"
        and comparison.get("current_coverage_status") == "covered"
    )
    if baseline and both_periods_covered:
        parts.append(
            f"During the earlier period, {baseline.event_count} report(s) were recorded. "
            f"During the recent period, {change.current_count} report(s) were recorded. "
            "Records were kept during both periods, making this a more useful comparison."
        )
    else:
        parts.append(
            "There is not enough information about record-keeping during both periods "
            "to make a fair comparison or say that this is new."
        )

    for limitation_key in (
        "baseline_coverage_limitations",
        "current_coverage_limitations",
        "coverage_limitations",
    ):
        limitations = comparison.get(limitation_key)
        if isinstance(limitations, list):
            for limitation in limitations:
                text = str(limitation or "").strip()
                if text and text not in parts:
                    parts.append(text)

    if reporters:
        parts.append(f"The information was reported by {', '.join(reporters)}.")
    else:
        parts.append("The person who reported this could not be identified from the available record.")

    if evidence_status == EvidenceStatus.CONTRADICTORY:
        parts.append("Some reports disagree. SolenOS has kept the disagreement visible rather than choosing one account.")
    elif evidence_status == EvidenceStatus.REPORTED:
        parts.append("These details were reported by a caregiver and have not been confirmed by a care professional.")
    elif evidence_status == EvidenceStatus.INFERRED:
        parts.append("Part of this summary is based on other recorded information and needs review.")
    elif evidence_status == EvidenceStatus.CONFIRMED:
        parts.append("The available record includes confirmation, but this assessment is still not a diagnosis.")

    if possible_context:
        parts.append("What is still unclear: " + " ".join(possible_context))
    parts.append(
        "This summary is here to help caregivers review the care record. "
        "It is not a medical diagnosis and does not decide how urgent a situation is."
    )
    return " ".join(parts)


def _iso(dt: Optional[datetime]) -> str:
    if not dt:
        return "unknown"
    dt = _ensure_utc(dt)
    return dt.date().isoformat()
