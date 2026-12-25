"""Person-scoped retrieval for structured functional independence observations.

Authentication and caregiver permission checks belong to the calling API or
LCR workflow. This repository helper enforces the person/evidence join and
removes superseded observations before the deterministic projection runs.
"""
from __future__ import annotations

from typing import Any
from datetime import datetime, timedelta, timezone
import json

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.evidence_status import RETIRED_EVIDENCE_STATUSES
from app.models.care import CareEvent, Evidence
from app.models.care_continuity import CareAssertion, EvidenceObservation, EvidenceSourceRelationship
from app.services.assertion_currentness import load_current_assertion_ids
from app.models.change import Baseline
from app.core.change_enums import BaselineConfidence, BaselineType
from app.services.capture_review import normalize_source_grounded_functional_detail
from app.services.observation_coverage import assess_observation_coverage
from app.services.baseline import _baseline_confidence_for_history


MAX_FUNCTIONAL_INDEPENDENCE_OBSERVATIONS = 2000



def load_functional_independence_baselines(
    db: Session,
    person_id: str,
    *,
    as_of: datetime | None = None,
    source_rows: list[dict[str, Any]] | None = None,
    history_truncated: bool = False,
    currentness_complete: bool = True,
) -> list[dict[str, Any]]:
    """Load persisted or derive read-only activity-and-measure-specific baselines.

    The canonical scope is subject_type='functional_activity' and
    subject_id='<activity>:<measure>'. A domain-wide baseline is never reused
    for a different activity or measure. Persisted baselines must already be
    qualified and source-backed. A derived reference requires stable accepted
    LCR history, an untruncated scan, high-confidence observation density and
    exact fully covered subject-level observation coverage. No baseline row
    or accepted care fact is written by this loader.
    """
    from datetime import datetime, timezone

    # A persisted baseline is only safe to reuse when its source assertions can
    # be checked against current correction/dependency lineage. An unavailable
    # currentness ledger blocks both persisted and newly derived baselines.
    if not currentness_complete:
        return []

    reference = as_of or datetime.now(timezone.utc)
    rows = db.query(Baseline).filter(
        Baseline.person_id == person_id,
        Baseline.subject_type == "functional_activity",
        Baseline.baseline_type == BaselineType.PERSONAL_HISTORICAL,
        Baseline.confidence == BaselineConfidence.HIGH,
        Baseline.coverage_status == "covered",
        Baseline.history_completeness == "complete",
        Baseline.is_active.is_(True),
        Baseline.is_stable.is_(True),
        Baseline.documentation_bias_flag.is_(False),
        Baseline.superseded_by_baseline_id.is_(None),
    ).order_by(Baseline.window_end.desc(), Baseline.created_at.desc()).limit(500).all()

    eligible: list[dict[str, Any]] = []
    requested_evidence_ids: set[str] = set()
    candidates: list[tuple[Baseline, str, str, str]] = []
    for row in rows:
        subject_parts = str(row.subject_id or "").split(":", 1)
        if len(subject_parts) != 2:
            continue
        activity, measure = subject_parts
        if measure not in {"assistance_required", "demonstrated_ability"}:
            continue
        if not row.window_start or not row.window_end or row.window_end <= row.window_start:
            continue
        if _baseline_utc(row.window_end) >= _baseline_utc(reference):
            continue
        if int(row.event_count or 0) < 1:
            continue
        raw_state = str(row.state_value or "").strip()
        if not raw_state:
            continue
        try:
            parsed_state = json.loads(raw_state)
            if isinstance(parsed_state, dict):
                raw_state = str(
                    parsed_state.get("level")
                    or parsed_state.get(measure)
                    or parsed_state.get("state")
                    or ""
                ).strip()
            elif isinstance(parsed_state, str):
                raw_state = parsed_state.strip()
        except (TypeError, ValueError):
            pass
        from app.services.functional_independence import _level
        level = _level(raw_state)
        if not level:
            continue
        evidence_ids = [str(value) for value in (row.evidence_ids or []) if value]
        if not evidence_ids:
            continue
        requested_evidence_ids.update(evidence_ids)
        candidates.append((row, activity, measure, level))

    evidence_by_id = {}
    if requested_evidence_ids:
        evidence_rows = db.query(Evidence).filter(
            Evidence.person_id == person_id,
            Evidence.id.in_(sorted(requested_evidence_ids)),
            func.lower(Evidence.evidence_status) == "active",
        ).all()
        evidence_by_id = {str(item.id): item for item in evidence_rows}

    for row, activity, measure, level in candidates:
        evidence_ids = [str(value) for value in (row.evidence_ids or []) if value]
        # A baseline is rejected as a whole if any cited source is no longer
        # active and available in this person's record.
        if not evidence_ids or any(value not in evidence_by_id for value in evidence_ids):
            continue
        eligible.append({
            "baseline_id": str(row.id),
            "activity": activity,
            "measure": measure,
            "level": level,
            "window_start": row.window_start,
            "window_end": row.window_end,
            "event_count": int(row.event_count or 0),
            "confidence": "high",
            "coverage_status": "covered",
            "history_completeness": "complete",
            "evidence_ids": evidence_ids[:50],
            "evidence_ids_total_count": len(evidence_ids),
            "evidence_ids_truncated": len(evidence_ids) > 50,
            "qualification": "coverage_qualified_personal_historical_baseline",
            "baseline_source": "persisted_personal_historical_baseline",
            "provisional": False,
            "documentation_bias_flag": False,
            "documentation_bias_assessed": True,
            "coverage_limitations": ["Coverage is a recorded statement about observation, not proof of continuous monitoring."],
        })
    # If no persisted activity-level baseline is available, derive a read-only
    # reference only from stable accepted observations and exact subject-level
    # observation coverage. A domain-wide declaration is never borrowed.
    if source_rows and not history_truncated:
        from app.services.functional_independence import build_functional_independence_intelligence

        projection = build_functional_independence_intelligence(
            source_rows, person_id=person_id, as_of=reference, truncated=False,
            include_full_occasions=True,
        )
        persisted_scopes = {f"{item['activity']}:{item['measure']}" for item in eligible}
        baseline_cutoff = reference - timedelta(days=42)
        for profile in projection.get("profiles") or []:
            activity = str(profile.get("activity") or "")
            if not activity:
                continue
            for measure in ("assistance_required", "demonstrated_ability"):
                scope = f"{activity}:{measure}"
                if scope in persisted_scopes:
                    continue
                track = (profile.get("measure_profiles") or {}).get(measure) or {}
                occasions = track.get("occasions") or []
                if not occasions or track.get("occasions_truncated"):
                    continue
                historical = [
                    item for item in occasions
                    if item.get("occurred_at") and _baseline_utc(item["occurred_at"]) < baseline_cutoff
                ]
                if not historical or any(item.get("conflicting") for item in historical):
                    continue
                levels = {item.get("level") for item in historical}
                if len(levels) != 1:
                    continue
                level = next(iter(levels))
                if not level:
                    continue
                days = {_baseline_utc(item["occurred_at"]).date() for item in historical}
                confidence = _baseline_confidence_for_history(
                    coverage_complete=True, history_truncated=False,
                    event_count=len(historical), distinct_observation_days=len(days),
                )
                if confidence != BaselineConfidence.HIGH:
                    continue
                window_start = min(_baseline_utc(item["occurred_at"]) for item in historical)
                window_end = baseline_cutoff
                if window_end <= window_start:
                    continue
                coverage = assess_observation_coverage(
                    db, person_id, "functional_activity", window_start, window_end, scope,
                )
                if coverage.get("coverage_status") != "covered" or coverage.get("coverage_fraction") != 1.0:
                    continue
                coverage_records = coverage.get("records") or []
                coverage_evidence_ids = sorted({
                    str(evidence_id)
                    for record in coverage_records
                    for evidence_id in (record.source_evidence_ids or [])
                    if evidence_id
                })
                if not coverage_records or not coverage_evidence_ids:
                    continue
                active_coverage_evidence = db.query(Evidence.id).filter(
                    Evidence.person_id == person_id,
                    Evidence.id.in_(coverage_evidence_ids),
                    func.lower(Evidence.evidence_status) == "active",
                ).all()
                if {str(row[0]) for row in active_coverage_evidence} != set(coverage_evidence_ids):
                    continue
                baseline_evidence_ids = sorted({
                    str(evidence_id) for item in historical
                    for evidence_id in (item.get("evidence_ids") or []) if evidence_id
                })
                if not baseline_evidence_ids:
                    continue
                eligible.append({
                    "baseline_id": None,
                    "activity": activity,
                    "measure": measure,
                    "level": level,
                    "window_start": window_start,
                    "window_end": window_end,
                    "event_count": len(historical),
                    "distinct_observation_days": len(days),
                    "confidence": confidence.value,
                    "coverage_status": "covered",
                    "coverage_fraction": 1.0,
                    "history_completeness": "complete",
                    "documentation_bias_flag": None,
                    "documentation_bias_assessed": False,
                    "evidence_ids": baseline_evidence_ids[:50],
                    "evidence_ids_total_count": len(baseline_evidence_ids),
                    "evidence_ids_truncated": len(baseline_evidence_ids) > 50,
                    "qualification": "provisional_coverage_qualified_historical_reference",
                    "baseline_source": "derived_read_only_from_accepted_lcr_observations",
                    "provisional": True,
                    "documentation_bias_assessed": False,
                    "coverage_limitations": coverage.get("limitations") or [],
                })
    return eligible


def _baseline_utc(value: datetime | str) -> datetime:
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        parsed = value
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)



def _chronological_key(row: dict[str, Any]) -> tuple[Any, ...]:
    occurred = row.get("occurred_at") or row.get("observed_at")
    recorded = row.get("recorded_at")
    return (
        occurred is None,
        occurred or recorded,
        recorded,
        str(row.get("id") or ""),
    )


def _sample_both_ends(
    rows: list[dict[str, Any]], limit: int,
) -> tuple[list[dict[str, Any]], bool]:
    ordered = sorted(rows, key=_chronological_key)
    if len(ordered) <= limit:
        return ordered, False
    if limit == 1:
        return ordered[-1:], True
    oldest_count = limit // 2
    newest_count = limit - oldest_count
    return ordered[:oldest_count] + ordered[-newest_count:], True


def load_functional_independence_observations_with_coverage(
    db: Session,
    person_id: str,
    *,
    limit: int = MAX_FUNCTIONAL_INDEPENDENCE_OBSERVATIONS,
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Load caregiver-entered or caregiver-accepted evidence with separate history/currentness coverage.

    Direct structured Daily Care observations are eligible. Qwen-generated
    suggestions are excluded until caregiver acceptance creates a CareAssertion.
    Accepted Daily Care assertions must retain a valid source event/evidence
    link. Document assertions must be caregiver accepted, source quoted and
    explicitly dated. Upload/recording time is never substituted for event time.
    """
    bounded_limit = max(1, min(int(limit), MAX_FUNCTIONAL_INDEPENDENCE_OBSERVATIONS))
    superseded_ids = db.query(EvidenceObservation.supersedes_observation_id).filter(
        EvidenceObservation.person_id == person_id,
        EvidenceObservation.supersedes_observation_id.is_not(None),
    )
    observation_query = (
        db.query(EvidenceObservation, Evidence)
        .join(Evidence, Evidence.id == EvidenceObservation.evidence_id)
        .filter(
            EvidenceObservation.person_id == person_id,
            Evidence.person_id == person_id,
            EvidenceObservation.epistemic_status.in_(("reported", "observed", "verified")),
            # Qwen extraction is a pending suggestion until a caregiver
            # accepts it into CareAssertion. Only deterministic fields the
            # caregiver submitted directly are eligible from this table.
            EvidenceObservation.extraction_method == "structured_daily_capture",
            Evidence.evidence_status.is_(None)
            | (~func.lower(Evidence.evidence_status).in_(RETIRED_EVIDENCE_STATUSES)),
            ~EvidenceObservation.id.in_(superseded_ids),
        )
    )
    event_time = func.coalesce(
        EvidenceObservation.occurred_at,
        EvidenceObservation.observed_at,
    )
    chronological = (
        event_time.asc().nullslast(),
        EvidenceObservation.recorded_at.asc(),
        EvidenceObservation.id.asc(),
    )
    observation_probe = observation_query.order_by(*chronological).limit(bounded_limit + 1).all()
    observations_truncated = len(observation_probe) > bounded_limit
    if observations_truncated:
        oldest_count = max(1, bounded_limit // 2)
        newest_count = max(1, bounded_limit - oldest_count)
        oldest = observation_query.order_by(*chronological).limit(oldest_count).all()
        newest = observation_query.order_by(
            event_time.desc().nullslast(),
            EvidenceObservation.recorded_at.desc(),
            EvidenceObservation.id.desc(),
        ).limit(newest_count).all()
        observation_pairs = {
            str(observation.id): (observation, evidence)
            for observation, evidence in oldest + newest
        }.values()
    else:
        observation_pairs = observation_probe

    observation_pairs = list(observation_pairs)
    observation_ids = {str(observation.id) for observation, _evidence in observation_pairs}
    evidence_ids_for_observations = {
        str(observation.evidence_id)
        for observation, _evidence in observation_pairs
        if observation.evidence_id
    }
    from app.services.care_continuity_execution import care_dependency_review_state
    observation_review = care_dependency_review_state(
        db, person_id=person_id, dependent_type="evidence_observation",
        dependent_ids=observation_ids,
    )
    evidence_review = care_dependency_review_state(
        db, person_id=person_id, dependent_type="evidence",
        dependent_ids=evidence_ids_for_observations,
    )
    lineage_relationship_rows = []
    lineage_review = {"status": "clear", "checked": True, "blocked_ids": set()}
    if evidence_ids_for_observations:
        try:
            with db.begin_nested():
                lineage_relationship_rows = db.query(EvidenceSourceRelationship).filter(
                    EvidenceSourceRelationship.person_id == person_id,
                    or_(
                        EvidenceSourceRelationship.source_evidence_id.in_(sorted(evidence_ids_for_observations)),
                        EvidenceSourceRelationship.related_evidence_id.in_(sorted(evidence_ids_for_observations)),
                    ),
                ).order_by(
                    EvidenceSourceRelationship.created_at.asc(),
                    EvidenceSourceRelationship.id.asc(),
                ).limit(MAX_FUNCTIONAL_INDEPENDENCE_OBSERVATIONS * 2 + 1).all()
            if len(lineage_relationship_rows) > MAX_FUNCTIONAL_INDEPENDENCE_OBSERVATIONS * 2:
                lineage_review = {
                    "status": "unavailable", "checked": False,
                    "blocked_ids": {str(row.id) for row in lineage_relationship_rows},
                }
                lineage_relationship_rows = []
            else:
                lineage_review = care_dependency_review_state(
                    db, person_id=person_id,
                    dependent_type="evidence_source_relationship",
                    dependent_ids={str(row.id) for row in lineage_relationship_rows},
                )
        except Exception:
            lineage_review = {
                "status": "unavailable", "checked": False,
                "blocked_ids": set(),
            }
    pending_lineage_evidence_ids = set()
    if lineage_review["status"] == "unavailable":
        pending_lineage_evidence_ids.update(evidence_ids_for_observations)
    elif lineage_review["blocked_ids"]:
        for relationship in lineage_relationship_rows:
            if str(relationship.id) in lineage_review["blocked_ids"]:
                for evidence_id in (relationship.source_evidence_id, relationship.related_evidence_id):
                    if evidence_id:
                        pending_lineage_evidence_ids.add(str(evidence_id))

    blocked_observation_ids = set(observation_review["blocked_ids"])
    blocked_evidence_ids = (
        set(evidence_review["blocked_ids"]) | pending_lineage_evidence_ids
    )
    observation_currentness_complete = (
        observation_review["checked"] is True
        and evidence_review["checked"] is True
        and lineage_review["checked"] is True
        and not blocked_observation_ids
        and not blocked_evidence_ids
    )
    observation_pairs = [
        (observation, evidence)
        for observation, evidence in observation_pairs
        if str(observation.id) not in blocked_observation_ids
        and str(observation.evidence_id) not in blocked_evidence_ids
    ]

    source_rows: list[dict[str, Any]] = []
    for observation, _evidence in observation_pairs:
        source_rows.append({
            "id": str(observation.id),
            "person_id": str(observation.person_id),
            "evidence_id": str(observation.evidence_id),
            "epistemic_status": observation.epistemic_status,
            "attribute": observation.attribute,
            "value_text": observation.value_text,
            "normalized_value": observation.normalized_value,
            "context": observation.context,
            "occurred_at": observation.occurred_at,
            "occurred_at_precision": observation.occurred_at_precision,
            "reported_at": _evidence.reported_at,
            "evidence_ids": [str(observation.evidence_id)],
            "occurred_at_timezone": observation.occurred_at_timezone,
            "observed_at": observation.observed_at,
            "recorded_at": observation.recorded_at,
            "source_passage": observation.source_passage,
            "source_span_start": observation.source_span_start,
            "source_span_end": observation.source_span_end,
            "negated": observation.negated,
            "hedge_marker": observation.hedge_marker,
            "ambiguity_note": observation.ambiguity_note,
            "observer_label": observation.observer_label,
            "observer_caregiver_id": observation.observer_caregiver_id,
            "created_by_caregiver_id": observation.created_by_caregiver_id,
            "supersedes_observation_id": observation.supersedes_observation_id,
            "source_kind": "daily_care_observation",
        })

    # Document review writes a CareAssertion rather than an EvidenceObservation.
    # Include only caregiver-accepted observation candidates, never pending,
    # rejected, corrected-without-approval, medication, or diagnosis candidates.
    eligible_assertion_ids, assertion_currentness_complete = load_current_assertion_ids(db, person_id)
    assertion_rows = []
    if assertion_currentness_complete and eligible_assertion_ids:
        assertion_rows = (
            db.query(CareAssertion)
            .filter(
                CareAssertion.person_id == person_id,
                CareAssertion.id.in_(sorted(eligible_assertion_ids)),
            CareAssertion.field == "observation",
            CareAssertion.assertion_kind.in_(("document_reviewed_observation", "time_bound_observation")),
            CareAssertion.assertion_status.in_(("accepted", "caregiver_reviewed")),
            CareAssertion.epistemic_state.in_(("reported", "observed", "verified")),
            )
            .order_by(
                CareAssertion.observed_at.asc().nullslast(),
                CareAssertion.recorded_at.asc(),
                CareAssertion.id.asc(),
            )
            .limit(bounded_limit * 2 + 1)
            .all()
        )
    assertion_candidates: list[tuple[CareAssertion, dict[str, Any], dict[str, Any]]] = []
    evidence_ids: set[str] = set()
    for assertion in assertion_rows:
        source_context = assertion.source_context if isinstance(assertion.source_context, dict) else {}
        document_candidate = source_context.get("document_candidate")
        document_candidate = document_candidate if isinstance(document_candidate, dict) else {}
        if (
            source_context.get("kind") != "caregiver_reviewed_document_candidate"
            or source_context.get("review_status") != "accepted_by_caregiver"
            or document_candidate.get("field_type") != "observation"
            or document_candidate.get("negation_status") == "explicitly_negated"
            or document_candidate.get("modality") == "tentative"
            or document_candidate.get("conditionality") == "conditional"
            or document_candidate.get("statement_kind") == "recommendation"
        ):
            continue
        quote = str(assertion.source_text or "").strip()
        if not quote:
            continue
        normalized = normalize_source_grounded_functional_detail(
            source_text=quote,
            observation_text=quote,
        )
        if normalized is None:
            continue
        linked_ids = [
            str(value) for value in (assertion.evidence_ids or []) if value
        ]
        if not linked_ids:
            continue
        evidence_ids.update(linked_ids)
        assertion_candidates.append((assertion, source_context, normalized))

    evidence_by_id = {}
    if evidence_ids:
        evidence_rows = db.query(Evidence).filter(
            Evidence.person_id == person_id,
            Evidence.id.in_(sorted(evidence_ids)),
            Evidence.evidence_status.is_(None)
            | (~func.lower(Evidence.evidence_status).in_(RETIRED_EVIDENCE_STATUSES)),
        ).all()
        evidence_by_id = {str(row.id): row for row in evidence_rows}

    for assertion, source_context, normalized in assertion_candidates:
        linked_ids = [
            str(value) for value in (assertion.evidence_ids or [])
            if str(value) in evidence_by_id
        ]
        if not linked_ids:
            continue
        document_candidate = source_context.get("document_candidate") or {}
        precision = str(document_candidate.get("event_date_precision") or "unknown")
        # The document review route only sets day precision when an ISO event
        # date is present in the quoted source. No upload-time fallback.
        source_context_values = {
            "source_kind": "caregiver_reviewed_document",
            "document_source_attribution": str(document_candidate.get("source_attribution") or ""),
            "document_page_number": str(document_candidate.get("page_number") or ""),
            "document_statement_kind": str(document_candidate.get("statement_kind") or ""),
            "document_temporal_context": str(document_candidate.get("temporal_context") or ""),
            "assistance_required": json.loads(normalized["context"]).get("assistance_required"),
            "assistance_received": json.loads(normalized["context"]).get("assistance_received"),
            "demonstrated_ability": json.loads(normalized["context"]).get("demonstrated_ability"),
        }
        source_rows.append({
            "id": str(assertion.id),
            "person_id": str(assertion.person_id),
            "evidence_id": linked_ids[0],
            "linked_evidence_ids": linked_ids,
            "epistemic_status": assertion.epistemic_state,
            "attribute": normalized["attribute"],
            "value_text": quote,
            "normalized_value": normalized["normalized_value"],
            "context": source_context_values,
            "occurred_at": assertion.observed_at,
            "occurred_at_precision": precision,
            "observed_at": assertion.observed_at,
            "recorded_at": assertion.recorded_at,
            "source_passage": quote,
            "source_span_start": document_candidate.get("source_span_start"),
            "source_span_end": document_candidate.get("source_span_end"),
            "negated": bool(document_candidate.get("negation_status") == "explicitly_negated"),
            "hedge_marker": normalized.get("hedge_marker"),
            "ambiguity_note": normalized.get("ambiguity_note"),
            "observer_label": {
                "patient_reported": "The person reported",
                "caregiver_reported": "A family caregiver reported",
                "professional_observed": "A healthcare professional observed",
                "professional_documented": "A healthcare professional documented",
            }.get(
                str(document_candidate.get("source_attribution") or ""),
                "Source document",
            ),
            # The caregiver accepted this document candidate; that does not
            # make them the person who originally observed or authored it.
            "observer_caregiver_id": None,
            "created_by_caregiver_id": assertion.created_by_caregiver_id,
            "source_kind": "caregiver_reviewed_document",
            "document_page_number": document_candidate.get("page_number"),
            "source_attribution": document_candidate.get("source_attribution"),
        })

    # Qwen-generated Daily Care suggestions are provisional before review.
    # They become eligible only after the caregiver explicitly accepts them
    # into CareAssertion. The source event and evidence links are revalidated.
    daily_assertions = []
    if assertion_currentness_complete and eligible_assertion_ids:
        daily_assertions = (
            db.query(CareAssertion)
            .filter(
                CareAssertion.person_id == person_id,
                CareAssertion.id.in_(sorted(eligible_assertion_ids)),
            CareAssertion.assertion_kind == "time_bound_observation",
            CareAssertion.assertion_status == "caregiver_reviewed",
            CareAssertion.epistemic_state.in_(("reported", "observed", "verified")),
            CareAssertion.source_event_id.is_not(None),
            CareAssertion.source_label == "Caregiver-reported Daily Care observation; explicitly reviewed",
            )
            .order_by(
                CareAssertion.observed_at.asc().nullslast(),
                CareAssertion.recorded_at.asc(),
                CareAssertion.id.asc(),
            )
            .limit(bounded_limit * 2 + 1)
            .all()
        )
    daily_event_ids = sorted({
        str(assertion.source_event_id) for assertion in daily_assertions
        if assertion.source_event_id
    })
    events_by_id = {}
    if daily_event_ids:
        event_rows = db.query(CareEvent).filter(
            CareEvent.person_id == person_id,
            CareEvent.id.in_(daily_event_ids),
            CareEvent.event_type.in_({
                "structured_daily_capture", "quick_daily_checkin", "daily_care_entry",
            }),
        ).all()
        events_by_id = {str(event.id): event for event in event_rows}

    daily_evidence_ids = sorted({
        str(value)
        for assertion in daily_assertions
        for value in (assertion.evidence_ids or [])
        if value
    })
    daily_evidence_by_id = {}
    if daily_evidence_ids:
        daily_evidence = db.query(Evidence).filter(
            Evidence.person_id == person_id,
            Evidence.id.in_(daily_evidence_ids),
            Evidence.evidence_status.is_(None)
            | (~func.lower(Evidence.evidence_status).in_(RETIRED_EVIDENCE_STATUSES)),
        ).all()
        daily_evidence_by_id = {str(item.id): item for item in daily_evidence}

    for assertion in daily_assertions:
        event = events_by_id.get(str(assertion.source_event_id))
        if event is None:
            continue
        event_evidence_ids = {str(item) for item in (event.evidence_ids or [])}
        linked_ids = [
            str(value) for value in (assertion.evidence_ids or [])
            if str(value) in daily_evidence_by_id and str(value) in event_evidence_ids
        ]
        if not linked_ids:
            continue
        accepted_value = str(assertion.asserted_value or "").strip()
        accepted_statement = accepted_value.split(":", 1)[-1].strip()
        if not accepted_statement:
            continue
        normalized = normalize_source_grounded_functional_detail(
            source_text=accepted_statement,
            observation_text=accepted_statement,
        )
        if normalized is None:
            continue
        source_text = str(assertion.source_text or daily_evidence_by_id[linked_ids[0]].source_text or "")
        span_start = source_text.find(accepted_statement)
        matches_original_source = span_start >= 0
        span_end = span_start + len(accepted_statement) if matches_original_source else None
        source_passage = accepted_statement if matches_original_source else source_text
        context_values = json.loads(normalized["context"])
        context_values.update({
            "source_kind": "caregiver_reviewed_daily_capture",
            "caregiver_reviewed": True,
            "accepted_wording_matches_original_source": matches_original_source,
            "reviewed_by_caregiver_id": str(assertion.created_by_caregiver_id or ""),
        })
        source_rows.append({
            "id": str(assertion.id),
            "person_id": str(assertion.person_id),
            "evidence_id": linked_ids[0],
            "linked_evidence_ids": linked_ids,
            "epistemic_status": normalized["epistemic_status"],
            "attribute": normalized["attribute"],
            "value_text": accepted_statement,
            "normalized_value": normalized["normalized_value"],
            "context": context_values,
            "occurred_at": event.occurred_at,
            "occurred_at_precision": event.occurred_at_precision or "unknown",
            "occurred_at_timezone": event.occurred_at_timezone,
            "observed_at": event.occurred_at,
            "recorded_at": assertion.recorded_at,
            "source_passage": source_passage,
            "source_span_start": span_start if matches_original_source else None,
            "source_span_end": span_end,
            "negated": normalized["negated"],
            "hedge_marker": normalized.get("hedge_marker"),
            "ambiguity_note": normalized.get("ambiguity_note"),
            "observer_label": "Family caregiver",
            "observer_caregiver_id": event.created_by_caregiver_id,
            "created_by_caregiver_id": assertion.created_by_caregiver_id,
            "source_kind": "caregiver_reviewed_daily_capture",
            "source_event_id": str(event.id),
            "source_attribution": "caregiver_reported",
        })

    source_rows, combined_truncated = _sample_both_ends(source_rows, bounded_limit)
    history_truncated = bool(
        observations_truncated
        or len(assertion_rows) > bounded_limit * 2
        or len(daily_assertions) > bounded_limit * 2
        or combined_truncated
    )
    return source_rows, history_truncated, bool(
        assertion_currentness_complete and observation_currentness_complete
    )


def load_functional_independence_observations(
    db: Session,
    person_id: str,
    *,
    limit: int = MAX_FUNCTIONAL_INDEPENDENCE_OBSERVATIONS,
) -> tuple[list[dict[str, Any]], bool]:
    """Backward-compatible fail-closed loader for consumers needing one completeness flag.

    New consumers should use ``load_functional_independence_observations_with_coverage``
    so bounded-history truncation is not confused with an unavailable lineage check.
    """
    rows, history_truncated, currentness_complete = (
        load_functional_independence_observations_with_coverage(
            db, person_id, limit=limit,
        )
    )
    return rows, bool(history_truncated or not currentness_complete)
