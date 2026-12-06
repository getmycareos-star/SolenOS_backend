"""Person-scoped retrieval for structured functional independence observations.

Authentication and caregiver permission checks belong to the calling API or
LCR workflow. This repository helper enforces the person/evidence join and
removes superseded observations before the deterministic projection runs.
"""
from __future__ import annotations

from typing import Any
import json

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.evidence_status import RETIRED_EVIDENCE_STATUSES
from app.models.care import Evidence
from app.models.care_continuity import CareAssertion, EvidenceObservation
from app.services.capture_review import normalize_source_grounded_functional_detail


MAX_FUNCTIONAL_INDEPENDENCE_OBSERVATIONS = 2000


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


def load_functional_independence_observations(
    db: Session,
    person_id: str,
    *,
    limit: int = MAX_FUNCTIONAL_INDEPENDENCE_OBSERVATIONS,
) -> tuple[list[dict[str, Any]], bool]:
    """Load source-linked Daily Care and caregiver-reviewed document evidence.

    Only active, non-superseded observations and accepted document assertions
    are eligible. Document-derived activity details require an exact source
    quotation and an explicit source event date; upload/recording time is never
    substituted for the event date.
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
    assertion_rows = (
        db.query(CareAssertion)
        .filter(
            CareAssertion.person_id == person_id,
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

    source_rows, combined_truncated = _sample_both_ends(source_rows, bounded_limit)
    return source_rows, bool(
        observations_truncated
        or len(assertion_rows) > bounded_limit * 2
        or combined_truncated
    )
