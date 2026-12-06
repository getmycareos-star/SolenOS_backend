"""Person-scoped retrieval for structured functional independence observations.

Authentication and caregiver permission checks belong to the calling API or
LCR workflow. This repository helper enforces the person/evidence join and
removes superseded observations before the deterministic projection runs.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.evidence_status import RETIRED_EVIDENCE_STATUSES
from app.models.care import Evidence
from app.models.care_continuity import EvidenceObservation


MAX_FUNCTIONAL_INDEPENDENCE_OBSERVATIONS = 2000


def load_functional_independence_observations(
    db: Session,
    person_id: str,
    *,
    limit: int = MAX_FUNCTIONAL_INDEPENDENCE_OBSERVATIONS,
) -> tuple[list[dict[str, Any]], bool]:
    """Load active, non-superseded observations for exactly one person."""
    bounded_limit = max(1, min(int(limit), MAX_FUNCTIONAL_INDEPENDENCE_OBSERVATIONS))
    superseded_ids = db.query(EvidenceObservation.supersedes_observation_id).filter(
        EvidenceObservation.person_id == person_id,
        EvidenceObservation.supersedes_observation_id.is_not(None),
    )
    query = (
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
    probe = query.order_by(*chronological).limit(bounded_limit + 1).all()
    truncated = len(probe) > bounded_limit
    if truncated and bounded_limit > 1:
        # Preserve both ends of the timeline when the cap is reached. Keeping
        # only the oldest page would hide the latest ability; keeping only the
        # newest page would erase the earliest reference. The middle is
        # intentionally sampled out and the result remains marked partial.
        oldest_count = bounded_limit // 2
        newest_count = bounded_limit - oldest_count
        oldest = query.order_by(*chronological).limit(oldest_count).all()
        newest = query.order_by(
            event_time.desc().nullslast(),
            EvidenceObservation.recorded_at.desc(),
            EvidenceObservation.id.desc(),
        ).limit(newest_count).all()
        by_id = {
            str(observation.id): (observation, evidence)
            for observation, evidence in oldest + newest
        }
        rows = sorted(
            by_id.values(),
            key=lambda pair: (
                pair[0].occurred_at is None,
                pair[0].occurred_at or pair[0].observed_at or pair[0].recorded_at,
                str(pair[0].id),
            ),
        )
    elif truncated:
        # With a one-record cap, retain the most recent observation; no
        # longitudinal comparison can be established from a single row.
        rows = query.order_by(
            EvidenceObservation.occurred_at.desc().nullsfirst(),
            EvidenceObservation.recorded_at.desc(),
            EvidenceObservation.id.desc(),
        ).limit(1).all()
    else:
        rows = probe[:bounded_limit]
    source_rows = [
        {
            "id": observation.id,
            "person_id": observation.person_id,
            "evidence_id": observation.evidence_id,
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
            "negated": observation.negated,
            "hedge_marker": observation.hedge_marker,
            "ambiguity_note": observation.ambiguity_note,
            "observer_label": observation.observer_label,
            "observer_caregiver_id": observation.observer_caregiver_id,
            "created_by_caregiver_id": observation.created_by_caregiver_id,
            "supersedes_observation_id": observation.supersedes_observation_id,
        }
        for observation, _evidence in rows
    ]
    return source_rows, truncated
