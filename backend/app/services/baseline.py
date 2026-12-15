from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple
from sqlalchemy.orm import Session
from sqlalchemy import func, or_
from app.models.care import CareEvent, Evidence
from app.models.care_continuity import CareAssertion, EvidenceReviewRecord
from app.models.change import Baseline, Change
from app.core.change_enums import BaselineType, BaselineConfidence
from app.services.temporal_intelligence import utc_now
from app.services.observation_coverage import assess_observation_coverage
from app.services.assertion_currentness import load_current_assertion_ids, load_unresolved_dependent_ids
from app.core.evidence_status import RETIRED_EVIDENCE_STATUSES, latest_unique_rows_by_scope


LONGITUDINAL_FETCH_BATCH_SIZE = 500
BASELINE_ANALYSIS_VERSION = "longitudinal-baseline-v6-subject-scope-temporal-confidence"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def select_baseline_window(
    reference_time: datetime,
    candidate_windows: List[Tuple[datetime, datetime]],
    min_days: int = 30,
    max_gap_days: int = 60,
) -> Optional[Tuple[datetime, datetime]]:
    candidate_windows = sorted(candidate_windows, key=lambda w: w[0])
    best_window = None
    best_score = -1
    for window_start, window_end in candidate_windows:
        duration = (window_end - window_start).days
        gap = (reference_time - window_end).days
        if duration < min_days:
            continue
        if gap > max_gap_days:
            continue
        score = duration - gap * 0.5
        if score > best_score:
            best_score = score
            best_window = (window_start, window_end)
    return best_window


def get_longitudinal_event_counts(
    db: Session,
    person_id: str,
    event_type: str,
    subject_id: Optional[str],
    now: datetime,
) -> dict:
    now = _ensure_utc(now)
    current_assertion_ids, currentness_established = load_current_assertion_ids(db, person_id)
    if not currentness_established:
        return {
            "total_events": 0, "current_window_count": 0, "historical_count": 0,
            "current_window_start": now - timedelta(days=42), "current_window_end": now,
            "recent_events": [], "all_events": [], "history_truncated": True,
            "currentness_established": False,
        }
    pending_change_ids, change_ledger_established = load_unresolved_dependent_ids(
        db, person_id, "change"
    )
    pending_event_ids, event_ledger_established = load_unresolved_dependent_ids(
        db, person_id, "care_event"
    )
    if not change_ledger_established or not event_ledger_established or pending_event_ids:
        return {
            "total_events": 0, "current_window_count": 0, "historical_count": 0,
            "current_window_start": now - timedelta(days=42), "current_window_end": now,
            "recent_events": [], "all_events": [], "history_truncated": True,
            "currentness_established": False,
        }
    query = db.query(CareEvent).filter(
        CareEvent.person_id == person_id,
        CareEvent.id.notin_(sorted(pending_event_ids)),
        CareEvent.event_type == event_type,
        func.lower(CareEvent.status).notin_((
            "invalidated", "superseded", "unparsed_raw", "rejected",
            "withdrawn", "deleted_by_caregiver",
        )),
        # Only explicitly dated or precisely timed records may enter a
        # comparison window. Legacy timestamps with unknown precision remain
        # visible as history but cannot manufacture an exact baseline.
        CareEvent.occurred_at_precision.in_(("exact", "date")),
        # Exclude future-dated records, while allowing a one-second timestamp
        # tolerance for capture/reference-time ordering at the instant of entry.
        # Scheduled items days ahead must never inflate an occurrence count.
        CareEvent.occurred_at <= now + timedelta(seconds=1),
    )
    if subject_id:
        # A change's subject_id identifies the assessed subject, not a CareEvent
        # primary key. Scope the event population through same-person, same-domain
        # assessments' explicit source links instead of accidentally treating the
        # subject identifier as an event identifier.
        # A first assessment has no prior Change row to provide source links.
        # Resolve the subject through caregiver-accepted LCR assertions as well,
        # using their canonical source CareEvent IDs. Reported/review-required
        # assertions are deliberately excluded from the longitudinal source set.
        assertion_event_ids = {
            row[0]
            for row in db.query(CareAssertion.source_event_id)
            .filter(
                CareAssertion.person_id == person_id,
                CareAssertion.subject_type == event_type,
                CareAssertion.subject_id == subject_id,
                CareAssertion.assertion_status.in_(("accepted", "caregiver_reviewed")),
                CareAssertion.epistemic_state.in_(("reported", "observed", "verified")),
                CareAssertion.id.in_(sorted(current_assertion_ids)),
                CareAssertion.source_event_id.is_not(None),
            )
            .all()
            if row[0]
        }
        previously_linked_event_ids = {
            event_id
            for row in db.query(Change.evidence_ids)
            .filter(
                Change.person_id == person_id,
                Change.id.notin_(sorted(pending_change_ids)),
                Change.subject_type == event_type,
                Change.subject_id == subject_id,
            )
            .all()
            for event_id in (row[0] or [])
            if event_id
        }
        linked_event_ids = sorted(assertion_event_ids | previously_linked_event_ids)
        if not linked_event_ids:
            return {
                "total_events": 0,
                "current_window_count": 0,
                "historical_count": 0,
                "current_window_start": now - timedelta(days=42),
                "current_window_end": now,
                "recent_events": [],
                "all_events": [],
                "history_truncated": False,
            }
        query = query.filter(CareEvent.id.in_(linked_event_ids))
    # Read the complete eligible history using bounded fetch batches. The batch
    # size controls database cursor memory, not the number of care events that
    # participate in longitudinal comparison. A hard row cap silently discards
    # older evidence and can turn an incomplete baseline into a false change.
    queried_events = list(
        query.order_by(CareEvent.occurred_at.desc(), CareEvent.id.asc())
        .yield_per(LONGITUDINAL_FETCH_BATCH_SIZE)
    )

    # A persisted event is not eligible for a current longitudinal assessment
    # when every linked source has been withdrawn, invalidated, superseded, or
    # is missing from this person's evidence set. Legacy events with no source
    # links remain visible; they are not silently discarded for lacking a file.
    linked_evidence_ids = sorted({
        str(value)
        for event in queried_events
        for value in (event.evidence_ids or [])
        if value
    })
    valid_evidence_ids: set[str] = set()
    for offset in range(0, len(linked_evidence_ids), LONGITUDINAL_FETCH_BATCH_SIZE):
        evidence_batch = linked_evidence_ids[offset:offset + LONGITUDINAL_FETCH_BATCH_SIZE]
        valid_evidence_ids.update(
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
    latest_reviews = {}
    ambiguous_review_scopes = set()
    if valid_evidence_ids:
        review_rows = db.query(EvidenceReviewRecord).filter(
            EvidenceReviewRecord.person_id == person_id,
            EvidenceReviewRecord.evidence_id.in_(sorted(valid_evidence_ids)),
            EvidenceReviewRecord.review_type.in_(("quality", "reliability")),
        ).order_by(EvidenceReviewRecord.created_at.asc()).all()
        latest_reviews, ambiguous_review_scopes = latest_unique_rows_by_scope(
            review_rows, ("evidence_id", "review_type"), "created_at"
        )
    blocked_evidence_ids = {
        evidence_id
        for evidence_id in valid_evidence_ids
        if (
            (evidence_id, "quality") in ambiguous_review_scopes
            or (evidence_id, "reliability") in ambiguous_review_scopes
        ) or (
            (review := latest_reviews.get((evidence_id, "quality"))) is not None
            and str(review.outcome or "").strip().casefold() == "insufficient"
        ) or (
            (review := latest_reviews.get((evidence_id, "reliability"))) is not None
            and str(review.outcome or "").strip().casefold() == "contested"
        )
    }
    valid_evidence_ids.difference_update(blocked_evidence_ids)
    queried_events = [
        event for event in queried_events
        if not event.evidence_ids
        or any(str(value) in valid_evidence_ids for value in (event.evidence_ids or []) if value)
    ]

    history_truncated = False
    queried_events.sort(key=lambda event: (_ensure_utc(event.occurred_at), event.id))
    # A copied event is only deduplicated when the same source evidence anchors
    # the same occurrence time. Reusing one document to describe multiple events
    # must not collapse distinct dated occurrences into one count.
    events = []
    seen_event_identities = set()
    for event in queried_events:
        evidence_signature = tuple(sorted({str(value) for value in (event.evidence_ids or []) if str(value) in valid_evidence_ids}))
        if evidence_signature:
            identity = ("evidence-occurrence", evidence_signature, _ensure_utc(event.occurred_at))
        else:
            identity = ("event", event.id)
        if identity in seen_event_identities:
            continue
        seen_event_identities.add(identity)
        events.append(event)

    six_weeks_ago = now - timedelta(days=42)
    current_window_count = sum(1 for e in events if _ensure_utc(e.occurred_at) >= six_weeks_ago)
    historical_count = sum(1 for e in events if _ensure_utc(e.occurred_at) < six_weeks_ago)
    recent_events = [e for e in events if _ensure_utc(e.occurred_at) >= six_weeks_ago]
    return {
        "total_events": len(events),
        "current_window_count": current_window_count,
        "historical_count": historical_count,
        "current_window_start": six_weeks_ago,
        "current_window_end": now,
        "recent_events": recent_events,
        "all_events": events,
        "history_truncated": history_truncated,
    }



def _baseline_confidence_for_history(
    *, coverage_complete: bool, history_truncated: bool,
    event_count: int, distinct_observation_days: int,
) -> BaselineConfidence:
    if not coverage_complete or history_truncated:
        return BaselineConfidence.LOW
    if event_count >= 5 and distinct_observation_days >= 3:
        return BaselineConfidence.HIGH
    if event_count >= 2 and distinct_observation_days >= 2:
        return BaselineConfidence.MODERATE
    return BaselineConfidence.LOW


def _assess_baseline_coverage(
    db: Session,
    person_id: str,
    event_type: str,
    subject_id: Optional[str],
    window_start: datetime,
    window_end: datetime,
) -> dict:
    """Assess the baseline denominator at the exact care-subject scope.

    Domain-wide rows (subject_id NULL) and subject-specific rows are separate.
    A broad domain declaration never certifies a narrower subject baseline.
    """
    return assess_observation_coverage(
        db, person_id, event_type, window_start, window_end, subject_id or None
    )

def build_baseline(
    db: Session,
    person_id: str,
    event_type: str,
    subject_id: Optional[str],
    reference_time: Optional[datetime] = None,
) -> Optional[Baseline]:
    now = _ensure_utc(reference_time) or _ensure_utc(utc_now())
    counts = get_longitudinal_event_counts(db, person_id, event_type, subject_id, now)
    if counts.get("currentness_established") is False:
        # Preserve the last known baseline; an unavailable lineage scan is not
        # evidence that the person has no historical events.
        return None
    events = counts["all_events"]
    if not events:
        # Do not leave an old baseline active after every source has been
        # withdrawn or invalidated. Preserve it as history, but prevent later
        # consumers from treating it as the current comparison reference.
        stale_baselines = db.query(Baseline).filter(
            Baseline.person_id == person_id,
            Baseline.subject_type == event_type,
            Baseline.subject_id == (subject_id or ""),
            Baseline.baseline_type == BaselineType.PERSONAL_HISTORICAL,
            Baseline.is_active.is_(True),
        ).all()
        for stale in stale_baselines:
            stale.is_active = False
        if stale_baselines:
            db.flush()
        return None
    baseline_window_end = now - timedelta(days=42)
    baseline_events = [
        event for event in events
        if _ensure_utc(event.occurred_at) < baseline_window_end
    ]
    if baseline_events:
        # Use the full available historical span, ending before the comparison
        # window. This preserves older longitudinal evidence without pretending
        # that events outside an arbitrary lookback never happened.
        window_start = min(_ensure_utc(event.occurred_at) for event in baseline_events)
        window_end = baseline_window_end
    else:
        window_start = now - timedelta(days=180)
        window_end = baseline_window_end
    event_count = len(baseline_events)
    window_days = max((_ensure_utc(window_end) - _ensure_utc(window_start)).days, 1)
    coverage = _assess_baseline_coverage(
        db, person_id, event_type, subject_id, window_start, window_end
    )
    coverage_complete = coverage["coverage_status"] == "covered"
    history_truncated = bool(counts.get("history_truncated"))
    baseline_complete = coverage_complete and not history_truncated
    # Do not expose a normalized rate as the person's historical baseline when
    # the bounded query may have omitted earlier events.
    frequency_per_period = (
        event_count / (window_days / 30.0)
        if baseline_complete and event_count
        else 0.0 if baseline_complete else None
    )
    # A burst of entries on one day is not a stable personal baseline.
    # Require observations across distinct days before confidence rises.
    distinct_observation_days = {
        _ensure_utc(event.occurred_at).date()
        for event in baseline_events
        if event.occurred_at is not None
    }
    confidence = _baseline_confidence_for_history(
        coverage_complete=coverage_complete,
        history_truncated=history_truncated,
        event_count=event_count,
        distinct_observation_days=len(distinct_observation_days),
    )
    observation_density = coverage["coverage_fraction"]
    evidence_ids = sorted({e.id for e in baseline_events if e.id})
    existing_baselines = (
        db.query(Baseline)
        .filter(
            Baseline.person_id == person_id,
            Baseline.subject_type == event_type,
            Baseline.subject_id == (subject_id or ""),
            Baseline.baseline_type == BaselineType.PERSONAL_HISTORICAL,
            Baseline.is_active.is_(True),
        )
        .order_by(Baseline.created_at.desc())
        .all()
    )
    for existing in existing_baselines:
        same_source_events = (
            set(existing.evidence_ids or []) == set(evidence_ids)
            if evidence_ids
            else (
                not (existing.evidence_ids or [])
                and _ensure_utc(existing.window_start).date() == _ensure_utc(window_start).date()
                and _ensure_utc(existing.window_end).date() == _ensure_utc(window_end).date()
            )
        )
        same_density = (
            existing.observation_density is None and observation_density is None
        ) or (
            existing.observation_density is not None
            and observation_density is not None
            and abs(existing.observation_density - observation_density) < 1e-9
        )
        if (
            same_source_events
            and existing.event_count == event_count
            and _ensure_utc(existing.window_start) == _ensure_utc(window_start)
            and _ensure_utc(existing.window_end) == _ensure_utc(window_end)
            and existing.confidence == confidence
            and bool(existing.is_stable) == baseline_complete
            and same_density
            and bool(existing.documentation_bias_flag) == (not baseline_complete)
            and existing.coverage_status == coverage["coverage_status"]
            and existing.history_completeness == ("truncated" if history_truncated else "complete")
            and existing.analysis_version == BASELINE_ANALYSIS_VERSION
        ):
            return existing

    # A coverage update or changed source history changes baseline provenance.
    # Preserve the prior baseline as history and keep one active baseline only.
    for existing in existing_baselines:
        existing.is_active = False
    if existing_baselines:
        db.flush()

    baseline = Baseline(
        person_id=person_id,
        subject_type=event_type,
        subject_id=subject_id or "",
        baseline_type=BaselineType.PERSONAL_HISTORICAL,
        window_start=window_start,
        window_end=window_end,
        event_count=event_count,
        frequency_per_period=frequency_per_period,
        confidence=confidence,
        is_stable=baseline_complete,
        observation_density=observation_density,
        coverage_status=coverage["coverage_status"],
        history_completeness="truncated" if history_truncated else "complete",
        analysis_version=BASELINE_ANALYSIS_VERSION,
        documentation_bias_flag=not baseline_complete,
        state_value=None,
        evidence_ids=evidence_ids,
    )
    db.add(baseline)
    db.flush()
    for existing in existing_baselines:
        existing.superseded_by_baseline_id = baseline.id
    if existing_baselines:
        db.flush()
    return baseline


def compare_to_baseline(
    baseline: Baseline,
    current_count: int,
    current_window_days: int = 42,
) -> dict:
    if baseline.frequency_per_period is None:
        frequency_delta = None
        relative_change = None
    else:
        current_frequency = current_count / (current_window_days / 30.0) if current_window_days > 0 else 0.0
        frequency_delta = current_frequency - baseline.frequency_per_period
        if baseline.frequency_per_period == 0:
            relative_change = float('inf') if current_frequency > 0 else 0.0
        else:
            relative_change = (
                (frequency_delta / baseline.frequency_per_period) * 100
                if baseline.frequency_per_period > 0
                else None
            )
    return {
        "baseline_event_count": baseline.event_count,
        "baseline_window_days": max((_ensure_utc(baseline.window_end) - _ensure_utc(baseline.window_start)).days, 1),
        "baseline_frequency_per_period": baseline.frequency_per_period,
        "current_count": current_count,
        "current_window_days": current_window_days,
        "frequency_delta": frequency_delta,
        "relative_change_percent": relative_change,
        "baseline_confidence": baseline.confidence.value,
        "baseline_is_stable": baseline.is_stable,
        "observation_density": baseline.observation_density,
        "baseline_coverage_status": baseline.coverage_status,
        "baseline_history_completeness": baseline.history_completeness,
        "baseline_analysis_version": baseline.analysis_version,
        "baseline_coverage_limitations": (
            [
                "The baseline observation coverage was recorded by a caregiver. It does not prove continuous monitoring or that every event was noticed."
            ]
            if baseline.coverage_status == "covered"
            else [
                "The person's usual pattern is not established because observation coverage for the baseline period is incomplete or unknown."
            ]
        ),
    }
