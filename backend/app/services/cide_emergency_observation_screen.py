"""Deterministic emergency screen for structured LCR observations.

This adapter covers evidence observations that do not necessarily have a
CareEvent or CareAssertion projection. It writes only an auditable decision;
it never mutates source evidence.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.evidence_status import RETIRED_EVIDENCE_STATUSES
from app.models.care import Evidence
from app.models.care_continuity import EvidenceObservation
from app.services.cide_decision_engine import (
    _emergency_candidate,
    _persist_decision,
    detect_emergency_signals,
)


def screen_structured_emergency_observations(
    db: Session, person_id: str, reference_time: datetime | None = None,
) -> dict:
    now = reference_time or datetime.now(timezone.utc)
    superseded_ids = db.query(EvidenceObservation.supersedes_observation_id).filter(
        EvidenceObservation.person_id == person_id,
        EvidenceObservation.supersedes_observation_id.is_not(None),
    )
    rows = (
        db.query(EvidenceObservation, Evidence)
        .join(Evidence, Evidence.id == EvidenceObservation.evidence_id)
        .filter(
            ~EvidenceObservation.id.in_(superseded_ids),
            EvidenceObservation.person_id == person_id,
            Evidence.person_id == person_id,
            EvidenceObservation.epistemic_status.in_(("reported", "observed", "verified")),
            or_(
                Evidence.evidence_status.is_(None),
                ~func.lower(Evidence.evidence_status).in_(RETIRED_EVIDENCE_STATUSES),
            ),
        )
        .order_by(EvidenceObservation.recorded_at.desc(), EvidenceObservation.id.asc())
        .limit(300)
        .all()
    )
    created, evaluated = [], []
    for observation, evidence in rows:
        context = observation.context or []
        text_value = " ".join((
            observation.attribute or "",
            observation.value_text or "",
            observation.normalized_value or "",
            observation.source_passage or "",
            str(context),
            evidence.source_type or "",
        ))
        signals = detect_emergency_signals(text_value)
        if observation.negated:
            # A source-level negation suppresses ordinary warning phrases, but
            # "not breathing" itself is a positive life-threatening sign.
            signals = [item for item in signals if item["code"] == "breathing_absent"]
        if not signals:
            continue
        refs = [
            {"source_type": "evidence_observation", "source_id": str(observation.id)},
            {"source_type": "evidence", "source_id": str(evidence.id)},
        ]
        candidate = _emergency_candidate(
            person_id,
            f"emergency:observation:{observation.id}",
            refs,
            signals,
            {
                "attribute": observation.attribute,
                "value_text": observation.value_text,
                "normalized_value": observation.normalized_value,
                "source_passage": observation.source_passage,
                "epistemic_status": observation.epistemic_status,
                "occurred_at": observation.occurred_at.isoformat() if observation.occurred_at else None,
                "observed_at": observation.observed_at.isoformat() if observation.observed_at else None,
                "recorded_at": observation.recorded_at.isoformat() if observation.recorded_at else None,
                "evidence_status": evidence.evidence_status,
                "evidence_ids": [str(evidence.id)],
            },
            observation.occurred_at or observation.observed_at,
            observation.recorded_at,
            [str(observation.id), str(evidence.id)],
        )
        decision, was_created = _persist_decision(db, candidate, now)
        evaluated.append(str(decision.id))
        if was_created:
            created.append(str(decision.id))
    db.flush()
    return {"created_count": len(created), "created_decision_ids": created, "decision_ids": evaluated}
