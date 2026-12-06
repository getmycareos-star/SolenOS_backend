"""Persist structured wellbeing observations from caregiver-reviewed documents.

Extraction candidates are never written as observations until an authorized caregiver
accepts them. The original document evidence remains the source of truth.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.models.care import Evidence, Person
from app.models.care_continuity import EvidenceObservation
from app.services.capture_review import normalize_source_grounded_wellbeing_detail
from app.core.evidence_status import RETIRED_EVIDENCE_STATUSES


def persist_document_wellbeing_observation(
    db: Session,
    *,
    person_id: str,
    caregiver_id: str,
    evidence_id: str,
    source_text: str,
    candidate: dict[str, Any],
    reported_at: datetime | None = None,
    occurred_at: datetime | None = None,
    duplicate_source: bool = False,
) -> str | None:
    """Append one exact-source observation after caregiver acceptance.

    Returns the observation ID, or None when the candidate is not a supported
    wellbeing observation. It never creates an observation from a paraphrase,
    an ambiguous/repeated source span, a duplicate upload, or retired evidence.
    """
    if duplicate_source:
        return None
    # Document passages can mention relatives, clinicians, or other residents.
    # Do not attach their wellbeing to the care recipient merely because the
    # document was uploaded into this person's record.
    person_name = db.query(Person.name).filter(Person.id == person_id).scalar()
    def normalized_subject(value: Any) -> str:
        import re
        return re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()
    subject_key = normalized_subject(candidate.get("subject"))
    person_key = normalized_subject(person_name)
    explicit_patient_roles = {
        "patient", "the patient", "resident", "the resident",
        "care recipient", "the care recipient", "client", "the client",
    }
    if not subject_key or (subject_key not in explicit_patient_roles and subject_key != person_key):
        return None
    evidence = db.query(Evidence).filter(
        Evidence.id == evidence_id,
        Evidence.person_id == person_id,
        Evidence.type == "document",
    ).with_for_update().first()
    if evidence is None:
        raise ValueError("Document evidence is not available in this person's care record")
    if str(evidence.evidence_status or "").strip().casefold() in RETIRED_EVIDENCE_STATUSES:
        raise ValueError("Retired document evidence cannot create an active wellbeing observation")

    quote = candidate.get("source_quote")
    subject = candidate.get("subject")
    observation = candidate.get("observation")
    if not all(isinstance(value, str) and value.strip() for value in (quote, subject, observation)):
        return None
    import re
    subject_pattern = r"(?<![A-Za-z0-9])" + re.escape(subject.strip()) + r"(?![A-Za-z0-9])"
    if re.search(subject_pattern, quote, re.IGNORECASE) is None:
        return None
    if source_text.count(quote) != 1:
        return None
    if quote not in source_text or observation.casefold() not in quote.casefold():
        return None

    start = source_text.find(quote)
    end = start + len(quote)
    canonical = candidate.get("canonical_candidate")
    canonical = canonical if isinstance(canonical, dict) else {}
    if (
        canonical.get("source_span_start") != start
        or canonical.get("source_span_end") != end
        or canonical.get("source_excerpt") != quote
    ):
        return None

    detail = normalize_source_grounded_wellbeing_detail(
        source_text=quote,
        observation_text=observation,
    )
    if detail is None:
        return None

    existing = db.query(EvidenceObservation.id).filter(
        EvidenceObservation.person_id == person_id,
        EvidenceObservation.evidence_id == evidence_id,
        EvidenceObservation.source_span_start == start,
        EvidenceObservation.source_span_end == end,
        EvidenceObservation.source_passage == quote,
        EvidenceObservation.attribute == detail["attribute"],
        EvidenceObservation.extraction_method == "caregiver_reviewed_document",
    ).first()
    if existing:
        return str(existing[0])

    source_context = canonical.get("source_attribution") or "not_stated"
    context_parts = [
        "Structured detail extracted from a caregiver-reviewed document passage.",
        "The document has not been independently verified as a clinical fact.",
        f"Document attribution: {source_context}.",
        str(detail.get("context") or ""),
    ]
    if canonical.get("temporal_context"):
        context_parts.append(f"Document time context: {canonical['temporal_context']}.")
    if canonical.get("statement_kind") == "recommendation":
        context_parts.append("The source contains a recommendation; completion is not established.")
    if canonical.get("negation_status") == "explicitly_negated" and not detail.get("negated"):
        # General document negation can refer to a different clause. Preserve
        # the source qualifier as uncertainty instead of converting it to a
        # positive wellbeing state.
        detail["epistemic_status"] = "uncertain"
        detail["ambiguity_note"] = "The passage contains negative wording that needs review in its full context."

    row = EvidenceObservation(
        person_id=person_id,
        evidence_id=evidence_id,
        observation_kind="document_report",
        epistemic_status=detail["epistemic_status"],
        subject_label=subject.strip()[:160],
        attribute=detail["attribute"],
        value_text=observation.strip()[:2000],
        normalized_value=detail.get("normalized_value"),
        units=detail.get("units"),
        context=" ".join(part for part in context_parts if part),
        occurred_at=occurred_at,
        occurred_at_precision="date" if occurred_at is not None else "unknown",
        reported_at=reported_at or datetime.now(timezone.utc),
        observer_label=source_context,
        observer_caregiver_id=None,
        observation_method="caregiver-reviewed document extraction",
        source_passage=quote,
        source_span_start=start,
        source_span_end=end,
        negated=detail.get("negated"),
        hedge_marker=detail.get("hedge_marker"),
        ambiguity_note=detail.get("ambiguity_note"),
        extraction_method="caregiver_reviewed_document",
        extraction_version="document-wellbeing-v1",
        extraction_run_id=str(canonical.get("candidate_id") or ""),
        created_by_caregiver_id=caregiver_id,
    )
    db.add(row)
    db.flush()
    return str(row.id)
