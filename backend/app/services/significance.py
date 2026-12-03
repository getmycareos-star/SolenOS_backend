from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Dict, Any

from sqlalchemy.orm import Session

from app.models.care import CareEvent, Caregiver
from app.models.change import Baseline, Change
from app.models.significance import SignificanceAssessment
from app.models.uncertainty import Contradiction
from app.core.change_enums import SignificanceVerdict, EvidenceStatus, BaselineConfidence


# Structured event-type identifiers only; free-text caregiver prose cannot
# independently establish functional impact.
_FUNCTIONAL_IMPACT_EVENT_TYPES = frozenset({
    "fall",
    "injury",
    "mobility_assistance_required",
    "transfer_assistance_required",
})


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


def _baseline_confidence_score(conf: BaselineConfidence) -> float:
    return {
        BaselineConfidence.HIGH: 1.0,
        BaselineConfidence.MODERATE: 0.7,
        BaselineConfidence.LOW: 0.4,
        BaselineConfidence.INSUFFICIENT: 0.2,
    }.get(conf, 0.2)


def _evidence_status_from_events(db: Session, events: List[CareEvent], person_id: str,
                                 subject_type: str, subject_id: str) -> EvidenceStatus:
    if not events:
        return EvidenceStatus.UNKNOWN

    evidence_ids = [eid for e in events for eid in (e.evidence_ids or [])]

    contradictions = []
    # Conflicts may be linked by evidence IDs or by the same care subject.
    # Legacy events can legitimately lack evidence IDs, so subject matching
    # must not be skipped when the source event has no attached evidence.
    evidence_set = set(evidence_ids)
    contradiction_rows = (
        db.query(Contradiction)
        .filter(
            Contradiction.person_id == person_id,
            Contradiction.resolution_status.in_(
                ("unresolved", "reopened", "qualified", "partially_resolved")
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
            CareEvent.status.notin_(("invalidated", "superseded", "unparsed_raw")),
            CareEvent.occurred_at >= window_start,
            CareEvent.occurred_at <= window_end,
            CareEvent.occurred_at <= now,
            ~CareEvent.event_type.in_(own_types),
        )
        .all()
    )
    return [
        {
            "event_type": o.event_type,
            "title": o.title,
            "occurred_at": _ensure_utc(o.occurred_at).isoformat() if o.occurred_at else None,
            "evidence_ids": o.evidence_ids or [],
        }
        for o in others
    ]


def _functional_impact(events: List[CareEvent]) -> bool:
    return any(
        isinstance(event.event_type, str)
        and event.event_type.strip().lower() in _FUNCTIONAL_IMPACT_EVENT_TYPES
        for event in events
    )


def assess_change(
    db: Session,
    change: Change,
    baseline: Optional[Baseline],
    comparison: Dict[str, Any],
    events: List[CareEvent],
    now: datetime,
) -> SignificanceAssessment:
    now = _ensure_utc(now) or datetime.now(timezone.utc)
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
    baseline_confidence = comparison.get("baseline_confidence", "moderate")
    try:
        baseline_conf_enum = BaselineConfidence(baseline_confidence)
    except (TypeError, ValueError):
        baseline_conf_enum = BaselineConfidence.MODERATE

    baseline_event_count = (baseline.event_count if baseline else 0)
    current_count = change.current_count or 0
    evidence_ids = list(change.evidence_ids or [])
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

    event_span_days = 0
    if len(events) >= 2:
        starts = [_ensure_utc(e.occurred_at) for e in events if e.occurred_at]
        if starts:
            event_span_days = max(0, int((max(starts) - min(starts)).total_seconds() // 86400))
    # Occurrence timestamps establish a span or clustering, not continuous
    # persistence between observations. Persistence remains unmeasured here.
    persistence_score = 0.0
    clustering = 1.0 if (len(events) >= 2 and event_span_days <= 14) else 0.0

    functional = _functional_impact(events)
    functional_score = 1.0 if functional else 0.0

    # Distinct caregiver identities, not display names, establish independent
    # reporting. Two caregivers can legitimately share the same name.
    corroboration_score = min((len(reporter_ids) - 1) / 2.0, 1.0) if reporter_ids else 0.0

    associations = _contextual_associations(db, person_id, events, now)
    contextual_score = 1.0 if associations else 0.0

    evidence_confidence = (
        _baseline_confidence_score(baseline_conf_enum) * 0.55
        + 0.45 * (0.6 if reporters else 0.3)
    )
    evidence_confidence = round(min(max(evidence_confidence, 0.0), 1.0), 3)

    evidence_status = _evidence_status_from_events(db, events, person_id, subject_type, subject_id)

    dims: List[Dict[str, Any]] = [
        {"name": "magnitude", "score": round(magnitude_score, 3), "label": _magnitude_label(change, relative_change),
         "evidence_ids": [e for e in evidence_ids if e != (baseline.id if baseline else None)]},
        {"name": "persistence", "score": round(persistence_score, 3),
         "label": "continuous persistence not established by occurrence timestamps",
         "measurement_status": "unknown", "evidence_ids": [e.id for e in events]},
        {"name": "novelty", "score": round(novelty, 3),
         "label": (
             "no prior event recorded in explicitly covered baseline window" if novelty
             else (
                 "prior absence is not established because baseline coverage is incomplete or unknown"
                 if baseline_event_count == 0 else "events recorded in baseline window"
             )
         ),
         "evidence_ids": [] if novelty else list(evidence_ids)},
        {"name": "recurrence", "score": round(recurrence, 3),
         "label": f"{current_count} events in window", "evidence_ids": [e.id for e in events]},
        {"name": "deviation_from_baseline", "score": round(magnitude_score, 3),
         "label": "relative to personal baseline" if coverage_comparable else "not comparable: observation coverage is incomplete or unknown", "evidence_ids": list(evidence_ids)},
        {"name": "clustering", "score": round(clustering, 3),
         "label": "events clustered" if clustering else "not clustered",
         "evidence_ids": [e.id for e in events]},
        {"name": "functional_consequence", "score": round(functional_score, 3),
         "label": "functional impact documented" if functional else "functional impact not documented",
         "evidence_ids": [e.id for e in events] if functional else []},
        {"name": "corroboration", "score": round(corroboration_score, 3),
         "label": f"{len(set(reporters))} reporter(s)", "evidence_ids": [e.id for e in events]},
        {"name": "contextual_relevance", "score": round(contextual_score, 3),
         "label": f"{len(associations)} associated event(s) within 14 days" if associations
         else "no associated events within 14 days",
         "evidence_ids": [a["evidence_ids"][0] for a in associations if a.get("evidence_ids")]},
        {"name": "uncertainty", "score": round(1.0 - evidence_confidence, 3),
         "label": _uncertainty_label(baseline_conf_enum, evidence_status, current_count),
         "evidence_ids": list(evidence_ids)},
    ]

    possible_context: List[str] = []
    possible_context.append("continuous persistence is not established by occurrence timestamps alone")
    if (
        comparison.get("baseline_coverage_status") == "covered"
        and comparison.get("current_coverage_status") == "covered"
    ):
        possible_context.append(
            "Both comparison windows have explicit observation-coverage records; this supports comparing recorded rates but does not prove every event was captured."
        )
    else:
        possible_context.append(
            "Observation coverage is incomplete or unknown; recorded event rates may reflect documentation changes."
        )
    if evidence_status == EvidenceStatus.REPORTED:
        possible_context.append("observations are caregiver-reported; no clinician verification recorded")
    if functional_score == 0.0:
        possible_context.append("functional impact not documented for this observation")
    if not associations:
        possible_context.append("no associated care events (e.g. medication change, hospitalization) within 14 days")
    else:
        possible_context.append("associated events are temporally proximate — association does not establish causation")
    if baseline_conf_enum in (BaselineConfidence.LOW, BaselineConfidence.INSUFFICIENT):
        possible_context.append("baseline is sparse/unstable; deviation should be confirmed with additional observations")
    if baseline and baseline.documentation_bias_flag:
        possible_context.append("documentation pattern changed vs baseline; apparent increase may reflect recording, not reality")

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
    )
    db.add(assessment)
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

    if ctype in ("emergence", "onset", "increase", "recurrence"):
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
    parts = []
    parts.append(f"{change.subject_type} {change.change_type.value} detected.")
    if baseline:
        if (
            comparison.get("baseline_coverage_status") == "covered"
            and comparison.get("current_coverage_status") == "covered"
        ):
            parts.append(
                f"Compared to the explicitly covered baseline window "
                f"({_iso(baseline.window_start)} to {_iso(baseline.window_end)}): "
                f"baseline count {baseline.event_count}, current count {change.current_count}."
            )
        else:
            parts.append(
                f"A baseline window exists ({_iso(baseline.window_start)} to {_iso(baseline.window_end)}), "
                f"but its comparison is limited by observation coverage "
                f"(baseline: {comparison.get('baseline_coverage_status', 'unknown')}; "
                f"current: {comparison.get('current_coverage_status', 'unknown')}). "
                f"The recorded baseline count {baseline.event_count} does not establish prior absence."
            )
    rel = comparison.get("relative_change_percent")
    if rel is not None and (
        comparison.get("baseline_coverage_status") == "covered"
        and comparison.get("current_coverage_status") == "covered"
    ):
        if math.isinf(rel):
            parts.append("Relative change: infinite (zero recorded in the explicitly covered baseline window to present).")
        else:
            parts.append(f"Relative change: {rel:.1f}%.")
    reporter_txt = f"Reported by {', '.join(reporters)}." if reporters else "No reporter attribution."
    parts.append(reporter_txt)
    parts.append(f"Evidence status: {evidence_status.value}.")
    parts.append(f"Significance verdict: {verdict.value}.")
    if possible_context:
        parts.append("Uncertainty / unknowns: " + " | ".join(possible_context) + ".")
    parts.append("This is an interpretation of longitudinal change, not a diagnosis.")
    return " ".join(parts)


def _iso(dt: Optional[datetime]) -> str:
    if not dt:
        return "unknown"
    dt = _ensure_utc(dt)
    return dt.date().isoformat()
