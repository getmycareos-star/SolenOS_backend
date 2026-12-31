"""Source-grounded document intelligence on persisted extraction records.

The immutable upload and deterministic extraction remain authoritative source
material. Model output is review-only. Only an explicit caregiver acceptance
creates a source-linked CareAssertion.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from pypdf import PdfReader

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.request_metrics import current_request_id
from app.services.document_binary_storage import read_document_binary
from app.services.caregiver_permissions import require_caregiver_permission
from app.api.document_lifecycle import (
    _verify_persisted_extraction,
    _ocr_quality_by_page,
    _page_count,
    _page_parsing_text,
    _normalized_extraction_text,
    _unprocessed_page_numbers,
    _retryable_page_numbers,
    _blocked_page_numbers,
    _unreadable_page_numbers,
    MAX_PDF_PAGES,
)
from app.services.care_continuity_execution import execute_care_continuity_reconciliation
from app.services.delta_engine import reconcile_event as reconcile_document_delta
from app.models.anonymous_session import AnonymousSession
from app.models.care import Evidence
from app.models.care_continuity import CareAssertion
from app.models.capture_analysis import CaptureAnalysis, DocumentReviewEvent
from app.models.qwen_background_job import QwenBackgroundJob, QwenJobEvent
from app.models.open_loop import OpenLoopRecord, OpenLoopEvent, OpenLoopOccurrence
from app.services.task_context_engine import seed_task_context_contract, evidence_context_refs
from app.models.uncertainty import OpenQuestion
from app.core.uncertainty_enums import Priority
from app.schemas.care_continuity import CareAssertionCreate
from app.services.care_continuity import create_assertion
from app.services.lcr_context import build_lcr_context
from app.services.epistemic_contract import assertion_is_current_for_intelligence
from app.models.collaboration import EvidenceUpload
from app.services.qwen_gateway import extract_review_candidates, get_ollama_config
from app.services.uncertainty import persist_source_clarification_questions
from app.services.document_candidate_schema import canonical_candidate, candidate_warnings, medication_details_for_candidate, classify_field, split_document_pages, chunk_document_pages, apply_medication_conflict_warnings, unreadable_page_numbers
from app.services.capture_review import normalize_source_grounded_wellbeing_detail
from app.services.document_wellbeing import persist_document_wellbeing_observation

router = APIRouter(prefix="/documents", tags=["document intelligence"])
logger = logging.getLogger(__name__)
DUPLICATE_COPY_WARNING = (
    "This upload is an exact binary duplicate of an earlier evidence file; "
    "preserve the copy but do not count it as independent corroboration."
)
MAX_DOCUMENT_QWEN_PAGES = 25
MAX_DOCUMENT_QWEN_CHUNKS = 60
MAX_DOCUMENT_CANDIDATE_BATCH = 60
MAX_DOCUMENT_TEXT_MATCH_CANDIDATES = 200


def _explicit_document_event_datetime(candidate: dict, source_quote: str) -> datetime | None:
    """Return a day-precision event time only when an ISO date is explicit in event wording."""
    raw = candidate.get("event_date")
    if not isinstance(raw, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw.strip()):
        return None
    event_date = raw.strip()
    position = source_quote.find(event_date)
    if position < 0:
        return None
    prefix = source_quote[:position].casefold()
    if not re.search(
        r"\b(?:on|at|during|since|from|admitted on|discharged on|observed on|assessed on|occurred on|reported on)\s*$",
        prefix,
    ):
        return None
    try:
        return datetime.fromisoformat(event_date).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class CandidateReview(BaseModel):
    candidate_index: int = Field(ge=0)
    decision: Literal["accept", "correct", "reject", "clarify", "defer", "resume"]
    # Bind a caregiver decision to the exact suggestion they reviewed. The
    # index alone is not stable when a document analysis is refreshed or
    # candidate ordering changes between render and submission.
    expected_source_quote: str = Field(max_length=20000)
    expected_subject: str = Field(max_length=120)
    expected_observation: str = Field(max_length=500)
    expected_candidate_id: str | None = Field(default=None, max_length=128)
    expected_review_status: Literal["pending_review", "corrected_pending_approval", "deferred_by_caregiver"] = "pending_review"
    understanding_confirmed: bool = False
    corrected_subject: str | None = Field(default=None, max_length=120)
    corrected_observation: str | None = Field(default=None, max_length=500)
    rationale: str | None = Field(default=None, max_length=1000)
    defer_until: datetime | None = None


def _identity(request: Request, db: Session) -> tuple[str, str]:
    person_id = getattr(request.state, "scoped_person_id", None)
    caregiver_id = getattr(request.state, "scoped_caregiver_id", None)
    if person_id and caregiver_id:
        require_caregiver_permission(db, str(person_id), str(caregiver_id), "view_documents")
        return str(person_id), str(caregiver_id)
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="A valid SolenOS care session is required")
    token_hash = hashlib.sha256(token.strip().encode("utf-8")).hexdigest()
    session = db.query(AnonymousSession).filter(
        AnonymousSession.token_hash == token_hash,
        AnonymousSession.revoked_at.is_(None),
        AnonymousSession.expires_at > datetime.now(timezone.utc),
    ).first()
    if session is None:
        raise HTTPException(status_code=401, detail="Care session is invalid or expired")
    require_caregiver_permission(db, str(session.person_id), str(session.caregiver_id), "view_documents")
    return str(session.person_id), str(session.caregiver_id)


def _metadata(analysis: CaptureAnalysis) -> dict:
    value = analysis.candidates if isinstance(analysis.candidates, dict) else {}
    if value.get("kind") != "document_extraction_v1":
        raise HTTPException(status_code=409, detail="A persisted server-side document extraction is required first")
    return value


def _is_paginated_pdf(metadata: dict) -> bool:
    mime_type = str(metadata.get("mime_type") or "").split(";", 1)[0].strip().casefold()
    filename = str(metadata.get("filename") or "").casefold()
    return mime_type == "application/pdf" or filename.endswith(".pdf")


def _verified_pdf_page_count(
    metadata: dict,
    upload: EvidenceUpload | None = None,
    expected_person_id: str | None = None,
) -> int | None:
    """Use the preserved PDF bytes as the authority when available."""
    if not _is_paginated_pdf(metadata):
        return None
    stored_count = metadata.get("page_count")
    stored_count_is_valid = (
        isinstance(stored_count, int)
        and not isinstance(stored_count, bool)
        and 1 <= stored_count <= MAX_PDF_PAGES
    )
    if upload is None:
        return None
    if metadata.get("page_count_source") == "original_binary" and stored_count_is_valid:
        return stored_count
    try:
        reader = PdfReader(io.BytesIO(read_document_binary(upload, expected_person_id=expected_person_id)), strict=True)
        actual_count = len(reader.pages)
    except Exception:
        return None
    return actual_count if 1 <= actual_count <= MAX_PDF_PAGES else None


def _persisted_unprocessed_pages(
    analysis: CaptureAnalysis,
    metadata: dict | None = None,
    verified_page_count: int | None = None,
) -> list[int]:
    """Combine explicit failures with page gaps against the verified PDF page total."""
    value = metadata if isinstance(metadata, dict) else (
        analysis.candidates if isinstance(analysis.candidates, dict) else {}
    )
    source_text = analysis.source_text or ""
    recorded = value.get("unprocessed_page_numbers")
    persisted = {
        page for page in recorded
        if isinstance(recorded, list)
        and isinstance(page, int)
        and not isinstance(page, bool)
        and page > 0
    } if isinstance(recorded, list) else set()
    unprocessed = set(_unprocessed_page_numbers(source_text)) | persisted
    if _is_paginated_pdf(value):
        raw_page_count = verified_page_count or value.get("page_count")
        page_count = (
            raw_page_count
            if isinstance(raw_page_count, int) and not isinstance(raw_page_count, bool) and raw_page_count > 0
            else _page_count(source_text)
        )
        observed_pages = {
            int(match.group(1))
            for match in re.finditer(r"(?m)^\[Page\s+(\d+)(?:\s+OCR)?\]", source_text)
        }
        unprocessed.update(set(range(1, page_count + 1)) - observed_pages)
    return sorted(unprocessed)


def _resolve_candidate_source_page(candidate: dict, source_text: str) -> int:
    """Bind a candidate quotation to exactly one preserved source page."""
    quote = candidate.get("source_quote")
    if not isinstance(quote, str) or not quote.strip():
        raise HTTPException(status_code=409, detail="This document suggestion has no traceable source quotation")
    source_text = _page_parsing_text(source_text)
    quote = _page_parsing_text(quote)

    page_markers = list(re.finditer(r"(?m)^\[Page\s+(\d+)(?:\s+OCR)?\]", source_text))
    matching_pages: list[int] = []
    if page_markers:
        for index, marker in enumerate(page_markers):
            page_number = int(marker.group(1))
            page_end = page_markers[index + 1].start() if index + 1 < len(page_markers) else len(source_text)
            if quote in source_text[marker.end():page_end]:
                matching_pages.append(page_number)
    elif quote in source_text:
        # Non-paginated text and single-image sources are represented as page 1.
        matching_pages = [1]

    canonical = candidate.get("canonical_candidate")
    canonical_page = canonical.get("page_number") if isinstance(canonical, dict) else None
    supplied_page = candidate.get("page_number")
    if supplied_page is None:
        supplied_page = canonical_page
    if supplied_page is not None:
        if isinstance(supplied_page, bool) or not isinstance(supplied_page, int) or supplied_page < 1:
            raise HTTPException(status_code=409, detail="This document suggestion has an invalid source-page reference")
        if supplied_page not in matching_pages:
            raise HTTPException(status_code=409, detail="This document suggestion could not be matched to its quoted source page")
        return supplied_page
    if len(matching_pages) != 1:
        detail = (
            "This document quotation appears on more than one page, so its source page cannot be identified safely."
            if matching_pages else
            "This document suggestion could not be matched to a page in the preserved original text."
        )
        raise HTTPException(status_code=409, detail=detail)
    return matching_pages[0]


def _require_complete_extraction(analysis: CaptureAnalysis, upload: EvidenceUpload | None = None) -> None:
    """Do not interpret or accept facts from a document with missing page content."""
    source_text = analysis.source_text or ""
    unreadable_pages = _unreadable_page_numbers(source_text)
    metadata = _metadata(analysis)
    verified_page_count = _verified_pdf_page_count(metadata, upload, analysis.person_id)
    if _is_paginated_pdf(metadata) and verified_page_count is None:
        raise HTTPException(
            status_code=409,
            detail="The original PDF page count could not be verified. Read the saved original again before reviewing its details.",
        )
    unprocessed_pages = _persisted_unprocessed_pages(analysis, metadata, verified_page_count)
    if analysis.extraction_status != "available" or unreadable_pages or unprocessed_pages:
        details = []
        if unreadable_pages:
            details.append("unreadable pages: " + ", ".join(map(str, unreadable_pages)))
        if unprocessed_pages:
            details.append("pages not yet processed: " + ", ".join(map(str, unprocessed_pages)))
        reason = "; ".join(details) or "the extraction is not marked complete"
        raise HTTPException(
            status_code=409,
            detail=(
                "Document interpretation is blocked until every page has a complete extraction. "
                f"Found {reason}. Retry failed pages or upload a clearer copy before review."
            ),
        )


def _source(evidence_id: str, person_id: str, caregiver_id: str, db: Session):
    evidence = db.query(Evidence).filter(
        Evidence.id == evidence_id,
        Evidence.person_id == person_id,
        Evidence.type == "document",
    ).first()
    if evidence is None or evidence.evidence_status == "deleted_by_caregiver":
        raise HTTPException(status_code=404, detail="Saved document not found in this caregiver's care record")
    upload = db.query(EvidenceUpload).filter(
        EvidenceUpload.evidence_id == evidence_id,
    ).first()
    if upload is None:
        raise HTTPException(status_code=409, detail="The original uploaded document is unavailable")
    try:
        read_document_binary(upload, expected_person_id=person_id)
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Stored evidence failed its integrity check") from exc
    return evidence, upload


def _duplicate_of(evidence: Evidence) -> str | None:
    raw = evidence.extra_metadata
    try:
        details = raw if isinstance(raw, dict) else json.loads(raw or "{}")
    except (TypeError, ValueError):
        return None
    value = details.get("duplicate_of_evidence_id") if isinstance(details, dict) else None
    return str(value) if value else None


def _document_assertion_field(candidate: dict) -> str:
    field_type = str(candidate.get("field_type") or "observation")
    if field_type not in {"medication", "allergy", "diagnosis", "appointment", "care_event", "observation"}:
        field_type = "observation"
    # Canonical care fields allow document evidence to reconcile against existing LCR assertions.
    return field_type


def _document_asserted_value(candidate: dict, subject: str, observation: str) -> str:
    canonical = candidate.get("canonical_candidate")
    canonical = canonical if isinstance(canonical, dict) else {}
    canonical_warnings = canonical.get("warnings")
    candidate_warnings_list = candidate.get("warnings")
    warning_values = []
    if isinstance(canonical_warnings, list):
        warning_values.extend(str(value) for value in canonical_warnings if value)
    if isinstance(candidate_warnings_list, list):
        warning_values.extend(str(value) for value in candidate_warnings_list if value)
    # Duplicate lineage is provenance, not a change to the care assertion's
    # clinical meaning. Keep the warning on the review candidate/source metadata,
    # but exclude it from the canonical assertion payload so an exact duplicate
    # upload can safely reuse the first caregiver-approved assertion.
    warnings = list(dict.fromkeys(
        value for value in warning_values
        if value != DUPLICATE_COPY_WARNING
    ))
    warning_text = (
        "\nReview warnings: " + "; ".join(warnings[:5])
        if warnings else ""
    )
    if candidate.get("field_type") == "medication":
        details = canonical.get("medication_details")
        details = details if isinstance(details, dict) else {}
        return (
            f"Medication: {subject}\n"
            f"Strength: {details.get('strength') or 'Not stated in source'}\n"
            f"Dosage instructions: {details.get('dosage_instructions') or 'Not stated in source'}\n"
            f"Event date: {candidate.get('event_date') or 'Not stated or unresolved'}\n"
            f"Source-recorded date: {candidate.get('recorded_date') or 'Not stated in document'}\n"
            f"Source statement: {observation}{warning_text}"
        )
    return (
        f"Subject: {subject}\n"
        f"Statement: {observation}\n"
        f"Event date: {candidate.get('event_date') or 'Not stated or unresolved'}\n"
        f"Source-recorded date: {candidate.get('recorded_date') or 'Not stated in document'}{warning_text}"
    )


def _existing_assertion_for_exact_document_duplicate(
    db: Session,
    *,
    person_id: str,
    caregiver_id: str,
    evidence_id: str,
    upload: EvidenceUpload,
    field: str,
    source_quote: str,
    asserted_value: str,
    subject_type: str = "person",
    subject_id: str | None = None,
    assertion_kind: str = "document_reviewed_observation",
):
    """Reuse a prior assertion only when the uploaded binaries are exact duplicates.

    PostgreSQL advisory transaction locks serialize concurrent caregiver reviews
    of the same source span across separate duplicate-upload analyses. A row lock
    on CaptureAnalysis alone cannot protect this cross-analysis idempotency key.
    """
    if subject_id is None and subject_type == "person":
        subject_id = person_id
    # Lock by the source identity, not by the model's proposed field/subject.
    # A changed interpretation of the same duplicate source must serialize too.
    duplicate_lock_material = "\\0".join((
        person_id,
        upload.sha256,
        source_quote,
    ))
    duplicate_lock_id = int.from_bytes(
        hashlib.sha256(duplicate_lock_material.encode("utf-8")).digest()[:8],
        byteorder="big",
        signed=True,
    )
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(:lock_id)"),
            {"lock_id": duplicate_lock_id},
        )

    # Search the whole exact-source duplicate group before comparing the
    # proposed interpretation. Filtering by field/subject here would allow a
    # changed Qwen classification of the same bytes and quotation to create a
    # second, contradictory canonical assertion.
    existing = db.query(CareAssertion).filter(
        CareAssertion.person_id == person_id,
        CareAssertion.source_text == source_quote,
    ).order_by(CareAssertion.recorded_at.desc()).all()
    duplicate_group_ids = {
        str(row[0])
        for row in db.query(EvidenceUpload.evidence_id)
        .join(Evidence, Evidence.id == EvidenceUpload.evidence_id)
        .filter(
            Evidence.person_id == person_id,
            Evidence.type == "document",
            EvidenceUpload.sha256 == upload.sha256,
        ).all()
    }
    duplicate_group_ids.add(evidence_id)
    active_duplicate_assertions = [
        row for row in existing
        if duplicate_group_ids.intersection(str(value) for value in (row.evidence_ids or []))
        and row.assertion_status not in {"rejected", "superseded", "retracted", "withdrawn"}
    ]
    assertion_row = next(
        (
            row for row in active_duplicate_assertions
            if row.asserted_value == asserted_value
            and row.field == field
            and row.subject_type == subject_type
            and str(row.subject_id or "") == str(subject_id or "")
            and row.assertion_kind == assertion_kind
        ),
        None,
    )
    if active_duplicate_assertions and assertion_row is None:
        raise HTTPException(
            status_code=409,
            detail="An exact duplicate document already has a different reviewed interpretation of this passage. No second Living Care Record assertion was created.",
        )
    return assertion_row


def _persist_document_follow_up(
    db: Session,
    *,
    person_id: str,
    caregiver_id: str,
    evidence_id: str,
    analysis_id: str,
    upload: EvidenceUpload,
    candidate: dict,
    subject: str,
    observation: str,
    quote: str,
) -> str | None:
    """Create an existing Open Loop only for a clear, caregiver-accepted follow-up recommendation."""
    if candidate.get("field_type") != "appointment":
        return None
    searchable = " ".join((subject, observation, quote)).casefold()
    actionable_phrase = any(term in searchable for term in (
        "follow-up", "follow up", "clinic review", "follow-up review",
        "review within", "schedule a review", "arrange a review",
    ))
    recommendation_phrase = any(term in searchable for term in (
        "recommend", "recommended", "should arrange", "follow-up", "follow up",
        "review within", "schedule a review", "arrange a review",
    ))
    if not actionable_phrase or not recommendation_phrase:
        return None

    source_fingerprint = hashlib.sha256(
        f"{upload.sha256}|{quote}|document_follow_up".encode("utf-8")
    ).hexdigest()
    source_id = f"document-follow-up:{source_fingerprint}"
    existing = db.query(OpenLoopRecord).join(
        OpenLoopOccurrence, OpenLoopOccurrence.loop_id == OpenLoopRecord.id
    ).filter(
        OpenLoopRecord.person_id == person_id,
        OpenLoopRecord.loop_type == "follow_up",
        OpenLoopOccurrence.source_type == "document_candidate",
        OpenLoopOccurrence.source_id == source_id,
    ).first()
    if existing is not None:
        return str(existing.id)

    page_number = candidate.get("page_number")
    evidence = [{
        "kind": "document_candidate",
        "evidence_id": evidence_id,
        "analysis_id": analysis_id,
        "page_number": page_number,
        "source_quote": quote,
        "verification": "caregiver_accepted_document_candidate",
    }]
    now = datetime.now(timezone.utc)
    title = (
        "Arrange the recommended clinic review"
        if "clinic" in searchable or "review" in searchable
        else "Follow up on the hospital's recommendation"
    )
    description = (
        "The hospital document recommends a follow-up. "
        "The source wording is preserved below; this does not mean an appointment has been booked.\n\n"
        f"Source statement: {quote}"
    )
    loop = OpenLoopRecord(
        person_id=person_id,
        caregiver_id=caregiver_id,
        loop_type="follow_up",
        title=title,
        description=description,
        evidence=evidence,
        uncertainty="unknown",
        source_type="document_candidate",
        source_id=source_id,
        source_fingerprint=source_fingerprint,
        status="open",
        priority="normal",
        created_at=now,
        updated_at=now,
        version=1,
    )
    db.add(loop)
    db.flush()
    seed_task_context_contract(
        db, loop=loop, caregiver_id=caregiver_id,
        context_refs=[
            *evidence_context_refs(evidence),
            {"type": "capture_analysis", "id": analysis_id},
        ],
        context_note=(
            "This follow-up was created from a caregiver-approved document recommendation. "
            "The source recommendation is context, not proof that the appointment was booked or the action completed."
        ),
        expectations=[{
            "id": "document-recommendation-outcome",
            "outcome": "The document's recommended follow-up is addressed and the actual outcome is recorded.",
            "acceptance_criteria": [
                "The caregiver records whether the recommended follow-up was arranged or why it was not pursued.",
                "The resulting appointment or other outcome is linked to a saved care-record source.",
            ],
        }],
        change_reason="Initial task and outcome contract inherited from a caregiver-approved document recommendation.",
        replace_system_default_expectations=True,
    )
    occurrence = OpenLoopOccurrence(
        loop_id=loop.id,
        person_id=person_id,
        caregiver_id=caregiver_id,
        source_type="document_candidate",
        source_id=source_id,
        source_fingerprint=source_fingerprint,
        evidence=evidence,
        idempotency_key=source_id,
        occurred_at=now,
        created_at=now,
    )
    db.add(occurrence)
    db.add(OpenLoopEvent(
        loop_id=loop.id,
        person_id=person_id,
        caregiver_id=caregiver_id,
        event_type="created_from_document_review",
        before_state=None,
        after_state={
            "id": loop.id,
            "loop_type": "follow_up",
            "title": title,
            "description": description,
            "status": "open",
            "source_type": "document_candidate",
            "source_id": source_id,
            "evidence": evidence,
            "uncertainty": "unknown",
            "created_at": now.isoformat(),
        },
        evidence=evidence,
        idempotency_key=source_id,
        actor=caregiver_id,
        created_at=now,
    ))
    db.flush()
    return str(loop.id)


def _medication_quantity_signature(value: Any) -> tuple[str, str] | None:
    """Extract one comparable amount/unit pair; never guess conversions or parse ambiguous text."""
    text_value = str(value or "").casefold()
    matches = re.findall(
        r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*(mcg|μg|ug|mg|g|ml|units?)\b",
        text_value,
    )
    if len(matches) != 1:
        return None
    amount, unit = matches[0]
    unit = {"μg": "mcg", "ug": "mcg", "unit": "units"}.get(unit, unit)
    try:
        from decimal import Decimal, InvalidOperation
        normalized_amount = str(Decimal(amount).normalize())
    except (InvalidOperation, ValueError):
        return None
    return normalized_amount, unit


def _match_exact_medication_record(
    candidate_subject: Any,
    medication_records: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, int]:
    """Match one complete normalized medicine name; preserve strength and ambiguity."""
    import unicodedata

    def tokens(value: Any) -> tuple[str, ...]:
        normalized = unicodedata.normalize("NFKC", str(value or "")).casefold()
        return tuple(re.findall(r"[a-z0-9]+", normalized))

    normalized_subject = tokens(candidate_subject)
    if not normalized_subject:
        return None, 0
    matches = [
        item for item in medication_records
        if isinstance(item, dict)
        and normalized_subject == tokens(item.get("name"))
    ]
    return (matches[0] if len(matches) == 1 else None), len(matches)

def _explicit_medication_frequency(value: Any) -> str | None:
    text_value = str(value or "").casefold()
    patterns = (
        ("once_daily", r"\b(?:once|one time)\s+(?:a|per)\s+day\b|\bonce daily\b"),
        ("twice_daily", r"\b(?:twice|two times)\s+(?:a|per)\s+day\b|\btwice daily\b"),
        ("three_times_daily", r"\b(?:three times|thrice)\s+(?:a|per)\s+day\b"),
        ("four_times_daily", r"\b(?:four times)\s+(?:a|per)\s+day\b"),
        ("weekly", r"\bonce weekly\b|\bone time a week\b|\bweekly\b"),
        ("as_needed", r"\b(?:as needed|when needed|prn)\b"),
        ("at_bedtime", r"\b(?:at bedtime|every night|nightly)\b"),
    )
    found = [label for label, pattern in patterns if re.search(pattern, text_value)]
    every_hours = re.findall(r"\bevery\s+(\d{1,3})\s+hours?\b", text_value)
    if len(every_hours) == 1:
        found.append("every_" + every_hours[0] + "_hours")
    return found[0] if len(found) == 1 else None


def _explicit_medication_route(value: Any) -> str | None:
    text_value = str(value or "").casefold()
    patterns = (
        ("oral", r"\b(?:by mouth|orally|oral)\b"),
        ("topical", r"\b(?:topical|apply to skin|on the skin)\b"),
        ("intravenous", r"\b(?:intravenous|into a vein|i\.v\.)\b"),
        ("subcutaneous", r"\b(?:subcutaneous|under the skin)\b"),
        ("inhaled", r"\b(?:inhaled|by inhalation|inhale)\b"),
        ("rectal", r"\brectal\b"),
        ("ophthalmic", r"\b(?:ophthalmic|into the eye|eye drops)\b"),
        ("otic", r"\b(?:otic|into the ear|ear drops)\b"),
        ("sublingual", r"\b(?:sublingual|under the tongue)\b"),
    )
    found = [label for label, pattern in patterns if re.search(pattern, text_value)]
    return found[0] if len(found) == 1 else None


def _medication_document_instruction_conflicts(
    candidate: dict[str, Any],
    active_medication: dict[str, Any],
) -> list[str]:
    """Compare only explicit, single-quantity values with the same unit."""
    canonical = candidate.get("canonical_candidate")
    canonical = canonical if isinstance(canonical, dict) else candidate
    details = canonical.get("medication_details")
    details = details if isinstance(details, dict) else {}
    comparisons = (
        ("strength", details.get("strength"), active_medication.get("strength")),
        ("dose", details.get("dosage_instructions"), active_medication.get("dose")),
    )
    conflicts = []
    for field, source_value, current_value in comparisons:
        source_signature = _medication_quantity_signature(source_value)
        if field == "dose" and re.search(r"\b(tablet|capsule)\b", str(source_value or "").casefold()):
            # A tablet count or per-unit strength is not directly comparable to
            # the total prescribed amount without a validated regimen parser.
            source_signature = None
        current_signature = _medication_quantity_signature(current_value)
        if (
            source_signature is not None
            and current_signature is not None
            and source_signature[1] == current_signature[1]
            and source_signature[0] != current_signature[0]
        ):
            conflicts.append(field)
    # Compare only explicit schedule/route markers. Do not infer a regimen from
    # abbreviations, tablet counts, or a partial instruction string.
    current_instructions = active_medication.get("instructions")
    current_instructions = current_instructions if isinstance(current_instructions, dict) else {}
    source_dose_text = details.get("dosage_instructions")
    current_dose_text = " ".join(str(value) for value in (
        active_medication.get("dose"),
        current_instructions.get("frequency"),
        current_instructions.get("schedule"),
    ) if value)
    source_frequency = _explicit_medication_frequency(source_dose_text)
    current_frequency = _explicit_medication_frequency(current_dose_text)
    if source_frequency and current_frequency and source_frequency != current_frequency:
        conflicts.append("dose")

    source_route = _explicit_medication_route(source_dose_text)
    current_route = _explicit_medication_route(" ".join(str(value) for value in (
        active_medication.get("route"), current_instructions.get("route"), current_dose_text
    ) if value))
    if source_route and current_route and source_route != current_route:
        conflicts.append("route")
    return list(dict.fromkeys(conflicts))


def _persist_unmatched_document_medication_question(
    db: Session,
    *,
    person_id: str,
    caregiver_id: str,
    evidence_id: str,
    analysis_id: str,
    upload: EvidenceUpload,
    candidate: dict[str, Any],
    matching_status: str,
) -> str | None:
    """Keep an explicit discharge medication change reviewable when no unique LCR record matches."""
    if candidate.get("field_type") != "medication":
        return None
    subject = str(candidate.get("subject") or "").strip()
    quote = str(candidate.get("source_quote") or "").strip()
    observation = str(candidate.get("observation") or "").strip()
    if not subject or not quote:
        return None
    reported_change_kind = _reported_medication_change_kind(quote + " " + observation)
    change_language = reported_change_kind is not None
    if not change_language:
        return None

    existing_questions = db.query(OpenQuestion).filter(
        OpenQuestion.person_id == person_id,
        OpenQuestion.subject_type.in_(("medication", "medication_report")),
        OpenQuestion.intended_answerer_role == "professional",
        OpenQuestion.status == "open",
    ).all()
    for question in existing_questions:
        context_items = question.context if isinstance(question.context, list) else []
        same_candidate = any(
            isinstance(item, dict)
            and item.get("source_sha256") == upload.sha256
            and str(item.get("candidate_subject") or "").casefold() == subject.casefold()
            and item.get("source_quote") == quote
            for item in context_items
        )
        if not same_candidate:
            continue
        if evidence_id not in (question.evidence_ids or []):
            question.evidence_ids = list(dict.fromkeys([
                *(str(value) for value in (question.evidence_ids or [])),
                evidence_id,
            ]))
        if not any(
            isinstance(item, dict) and item.get("document_evidence_id") == evidence_id
            for item in context_items
        ):
            context_items.append({
                "source_kind": "duplicate_document_candidate",
                "document_evidence_id": evidence_id,
                "analysis_id": analysis_id,
                "source_sha256": upload.sha256,
                "candidate_subject": subject,
                "source_quote": quote,
                "candidate_observation": observation,
                "matching_status": matching_status,
            })
            question.context = context_items
        db.add(question)
        db.flush()
        return str(question.id)

    rationale = (
        "A hospital document explicitly reports a medication change, but SolenOS could not "
        "link it to exactly one saved medication record."
    )
    question = OpenQuestion(
        person_id=person_id,
        question=(
            f"The hospital document reports a change to {subject}, but this medicine has not "
            "been matched to one saved medicine record. Find or add the correct medicine record, "
            "then confirm the current instructions with the prescribing clinician or pharmacist "
            "before anyone acts on it. SolenOS has not changed the medication record."
        ),
        subject_type="medication_report",
        subject_id=f"document:{evidence_id}:{(candidate.get('canonical_candidate') or {}).get('candidate_id') or uuid.uuid4()}",
        claim_id=None,
        intended_answerer_role="professional",
        intended_answerer_label="Prescribing professional or pharmacist",
        necessity="necessary",
        necessity_rationale=rationale,
        status="open",
        priority=Priority.HIGH,
        evidence_ids=[evidence_id],
        context=[{
            "source_kind": "document_extraction",
            "document_evidence_id": evidence_id,
            "source_record_refs": [{"record_type": "evidence", "record_id": evidence_id}],
            "analysis_id": analysis_id,
            "source_sha256": upload.sha256,
            "page_number": candidate.get("page_number"),
            "candidate_subject": subject,
            "reported_medication_name": subject,
            "candidate_observation": observation,
            "source_quote": quote,
            "reported_change_kind": reported_change_kind,
            "matching_status": matching_status,
            "candidate_medication_details": (
                (candidate.get("canonical_candidate") or {}).get("medication_details")
                if isinstance(candidate.get("canonical_candidate"), dict) else None
            ),
            "interpretation": "unmatched_document_report_not_a_current_medication_instruction",
        }],
        created_by_caregiver_id=caregiver_id,
    )
    db.add(question)
    db.flush()
    return str(question.id)


def _reported_medication_change_kind(source_text: str) -> str | None:
    """Classify explicit source wording without turning negated status into a change."""
    value = str(source_text or "").casefold()
    negated_status = re.search(
        r"\b(?:not|never)\s+(?:(?:been|yet)\s+)?(?:discontinued|discontinue|discontinuing|stopped|stop|stopping|held|hold|holding|suspended|suspend|suspending)\b"
        r"|\b(?:don't|doesn't|didn't|shouldn't|mustn't|can't|cannot|won't|wouldn't|couldn't)\s+(?:ever\s+)?(?:be\s+)?(?:discontinued|discontinue|discontinuing|stopped|stop|stopping|held|hold|holding|suspended|suspend|suspending)\b"
        r"|\b(?:isn't|aren't|wasn't|weren't|hasn't|haven't|hadn't)\s+(?:(?:been|ever)\s+)?(?:discontinued|discontinue|discontinuing|stopped|stop|stopping|held|hold|holding|suspended|suspend|suspending)\b"
        r"|\b(?:was|were|is|are)\s+not\s+(?:discontinued|stopped|held|suspended)\b"
        r"|\b(?:do|does|did|should|must|may|can|will|would|could)\s+not\s+(?:be\s+)?(?:discontinued|discontinue|stopped|stop|stopping|held|hold|suspended|suspend)\b"
        r"|\bnot\s+to\s+(?:be\s+)?(?:discontinued|discontinue|stopped|stop|held|hold|suspended|suspend)\b"
        r"|\b(?:no\s+(?:need|plan|intention|instruction)\s+to|not\s+(?:recommended|advised|ordered|instructed)\s+to)\s+(?:stop|discontinue|hold|suspend)\b"
        r"|\b(?:did|does|do|was|were|is|are)\s+not\s+(?:advise|advised|recommend|recommended|order|ordered|instruct|instructed)\s+(?:to\s+)?(?:stop|discontinue|hold|suspend|stopping|discontinuing)\b"
        r"|\bno\s+(?:discontinuation|stoppage|hold)\b"
        r"|\bwithout\s+(?:(?:the\s+medicine|medication)\s+being\s+)?(?:discontinuation|stopping|discontinuing|holding|suspending)\b",
        value,
    )
    other_instruction_change = re.search(
        r"\b(dose changed|new dose|dose increased|dose decreased|dose reduced|dose lowered|dose raised|dose adjusted|"
        r"strength changed|new strength|different strength|new formulation|route changed|frequency changed|"
        r"schedule changed|new instructions|new prescription|new medication)\b",
        value,
    )
    if negated_status:
        return "medication_instruction_change_reported" if other_instruction_change else None
    if re.search(r"\b(discontinued|discontinue|discontinuing|stopped|stop|stopping)\b", value):
        return "discontinuation_reported"
    if re.search(r"\b(restart|restarted|resume|resumed)\b", value):
        return "restart_or_resumption_reported"
    if re.search(r"\b(held|hold|suspend|suspended)\b", value):
        return "temporary_hold_reported"
    if other_instruction_change:
        return "medication_instruction_change_reported"
    return None


def _persist_medication_document_conflict_question(
    db: Session,
    *,
    person_id: str,
    caregiver_id: str,
    evidence_id: str,
    analysis_id: str,
    upload: EvidenceUpload,
    candidate: dict,
    medication_record: dict,
) -> str | None:
    """Record a professional clarification when source text conflicts with a current LCR medication."""
    if candidate.get("field_type") != "medication":
        return None
    subject = str(candidate.get("subject") or "").strip()
    quote = str(candidate.get("source_quote") or "").strip()
    observation = str(candidate.get("observation") or "").strip()
    if not subject or not quote:
        return None
    source_language = (quote + " " + observation).casefold()
    reported_change_kind = _reported_medication_change_kind(source_language)
    change_language = reported_change_kind is not None
    normalize = lambda value: re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())
    if normalize(subject) != normalize(medication_record.get("name")):
        return None
    instruction_conflicts = _medication_document_instruction_conflicts(candidate, medication_record)
    if not change_language and not instruction_conflicts:
        return None
    medication_id = str(medication_record.get("medication_id") or "")
    if not medication_id:
        return None
    current_status_claims = db.query(CareAssertion).filter(
        CareAssertion.person_id == person_id,
        CareAssertion.subject_id == medication_id,
        CareAssertion.subject_type.in_(("medication", "medications")),
        CareAssertion.field.in_(("status", "medication_status")),
        CareAssertion.assertion_kind == "current_state",
        CareAssertion.assertion_status.in_(("accepted", "caregiver_reviewed")),
    ).order_by(CareAssertion.recorded_at.desc(), CareAssertion.id.desc()).all()
    # A hospital document may concern a medicine currently recorded as active,
    # paused, held, or discontinued. Reconciliation must not silently skip it
    # merely because the current caregiver-reviewed status is not "active".
    expected_status = str(medication_record.get("status") or "active").strip().casefold()
    current_status_claim = next(
        (
            row for row in current_status_claims
            if str(row.asserted_value or "").strip().casefold() == expected_status
            and row.epistemic_state in {"reported", "observed", "verified"}
        ),
        None,
    )
    if current_status_claim is None:
        return None

    existing_questions = db.query(OpenQuestion).filter(
        OpenQuestion.person_id == person_id,
        OpenQuestion.subject_type == "medication",
        OpenQuestion.subject_id == medication_id,
        OpenQuestion.intended_answerer_role == "professional",
        OpenQuestion.status == "open",
    ).all()
    for question in existing_questions:
        context_items = question.context if isinstance(question.context, list) else []
        same_source = any(
            isinstance(item, dict) and item.get("source_sha256") == upload.sha256
            for item in context_items
        )
        if evidence_id in (question.evidence_ids or []) or same_source:
            # Identical uploads remain separate evidence records. Preserve the
            # duplicate's lineage on the existing professional question so
            # every document status row reports the conflict and deletion of
            # either source cannot silently orphan the clarification.
            linked_evidence_ids = list(dict.fromkeys([
                *(str(value) for value in (question.evidence_ids or [])),
                evidence_id,
            ]))
            if linked_evidence_ids != list(question.evidence_ids or []):
                question.evidence_ids = linked_evidence_ids
            if not any(
                isinstance(item, dict) and item.get("document_evidence_id") == evidence_id
                for item in context_items
            ):
                context_items.append({
                    "source_kind": "duplicate_document_candidate",
                    "analysis_id": analysis_id,
                    "document_evidence_id": evidence_id,
                    "source_sha256": upload.sha256,
                    "page_number": candidate.get("page_number"),
                    "candidate_subject": subject,
                    "candidate_observation": observation,
                    "source_quote": quote,
                    "interpretation": "same_binary_document_duplicate_linked_to_existing_professional_question",
                })
                question.context = context_items
            db.add(question)
            db.flush()
            return str(question.id)

    evidence_ids = list(dict.fromkeys([
        evidence_id,
        *(str(value) for value in (medication_record.get("evidence_ids") or [])),
        *(str(value) for value in (current_status_claim.evidence_ids or [])),
    ]))
    necessity_rationale = (
        "A source-grounded hospital document candidate differs from a caregiver-reviewed medication record. "
        "The current instruction requires professional confirmation before any medication decision."
    )
    context = [{
        "source_kind": "document_extraction",
        "source_id": evidence_id,
        "source_record_refs": [{"record_type": "evidence", "record_id": evidence_id}],
        "necessity_assessment": {
            "necessity_rationale": necessity_rationale,
            "decision_dependency": (
                "The current medication instruction cannot be represented accurately in the care record "
                "until the prescribing clinician or pharmacist confirms whether the hospital document reflects a change."
            ),
            "evidence_ids": list(evidence_ids),
        },
        "analysis_id": analysis_id,
        "document_evidence_id": evidence_id,
        "source_sha256": upload.sha256,
        "page_number": candidate.get("page_number"),
        "candidate_subject": subject,
        "candidate_observation": observation,
        "source_quote": quote,
        "existing_medication_assertion_id": current_status_claim.id,
        "existing_medication_name": medication_record.get("name"),
        "existing_medication_status": expected_status,
        "existing_medication_dose": medication_record.get("dose"),
        "existing_medication_strength": medication_record.get("strength"),
        "candidate_medication_details": (
            (candidate.get("canonical_candidate") or {}).get("medication_details")
            if isinstance(candidate.get("canonical_candidate"), dict) else None
        ),
        "instruction_conflict_fields": instruction_conflicts,
        "reported_change_kind": reported_change_kind,
        "reported_change_requires_status_confirmation": reported_change_kind in {
            "discontinuation_reported",
            "restart_or_resumption_reported",
            "temporary_hold_reported",
        },
        "existing_medication_review_after_days": medication_record.get("review_after_days"),
        "interpretation": "unconfirmed_document_candidate_against_current_lcr_medication",
    }]
    question = OpenQuestion(
        person_id=person_id,
        question=(
            (
                f"The hospital document says {subject} was discontinued. "
                if reported_change_kind == "discontinuation_reported" else
                f"The hospital document says {subject} was restarted or resumed. "
                if reported_change_kind == "restart_or_resumption_reported" else
                f"The hospital document reports a temporary hold for {subject}. "
                if reported_change_kind == "temporary_hold_reported" else
                f"The hospital document reports a medication instruction for {subject}. "
            )
            + f"The care record last shows its status as {expected_status.replace('_', ' ')}. "
            "Please confirm the current medicine status and any changed instructions with the prescribing clinician or pharmacist before anyone acts on it. "
            "SolenOS has not advised stopping, restarting, or changing it."
        ),
        subject_type="medication",
        subject_id=medication_id,
        claim_id=current_status_claim.id,
        intended_answerer_role="professional",
        intended_answerer_label="Prescribing professional or pharmacist",
        necessity="necessary",
        necessity_rationale=necessity_rationale,
        status="open",
        priority=Priority.HIGH,
        evidence_ids=evidence_ids,
        context=context,
        created_by_caregiver_id=caregiver_id,
    )
    db.add(question)
    db.flush()
    return str(question.id)


def _analysis_for_evidence(evidence_id: str, person_id: str, caregiver_id: str, db: Session):
    rows = db.query(CaptureAnalysis).filter(
        CaptureAnalysis.person_id == person_id,
        CaptureAnalysis.source_evidence_id == evidence_id,
    ).order_by(CaptureAnalysis.created_at.desc()).all()
    for row in rows:
        if isinstance(row.candidates, dict) and row.candidates.get("kind") == "document_extraction_v1":
            return row
    raise HTTPException(status_code=409, detail="Run server-side extraction before document understanding")


def _lock_document_source_and_analysis(
    db: Session,
    evidence_id: str,
    person_id: str,
    analysis_id: str,
    expected_binary_sha256: str,
    caregiver_id: str,
):
    """Hold source/analysis locks only for the short review-state persistence phase."""
    evidence = db.query(Evidence).filter(
        Evidence.id == evidence_id,
        Evidence.person_id == person_id,
        Evidence.type == "document",
    ).populate_existing().with_for_update().first()
    if evidence is None or evidence.evidence_status == "deleted_by_caregiver":
        raise HTTPException(status_code=404, detail="Saved document not found in this caregiver's care record")
    require_caregiver_permission(db, person_id, caregiver_id, "view_documents")
    upload = db.query(EvidenceUpload).filter(EvidenceUpload.evidence_id == evidence_id).populate_existing().first()
    if upload is None or upload.sha256 != expected_binary_sha256:
        raise HTTPException(status_code=409, detail="The original document changed while it was being reviewed")
    analysis = db.query(CaptureAnalysis).filter(
        CaptureAnalysis.id == analysis_id,
        CaptureAnalysis.person_id == person_id,
        CaptureAnalysis.source_evidence_id == evidence_id,
    ).populate_existing().with_for_update().first()
    if analysis is None:
        raise HTTPException(status_code=404, detail="Document extraction no longer exists")
    return evidence, upload, analysis


def _intelligence(analysis: CaptureAnalysis) -> dict:
    metadata = _metadata(analysis)
    intelligence = metadata.get("document_intelligence")
    return intelligence if isinstance(intelligence, dict) else {}


def _document_review_defer_due(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return True
    try:
        due = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return True
    if due.tzinfo is None or due.utcoffset() is None:
        due = due.replace(tzinfo=timezone.utc)
    return due.astimezone(timezone.utc) <= datetime.now(timezone.utc)


def _response(analysis: CaptureAnalysis, upload: EvidenceUpload | None = None) -> dict:
    metadata = _metadata(analysis)
    intelligence = _intelligence(analysis)
    source_text = analysis.source_text or ""
    verified_pdf_page_count = _verified_pdf_page_count(metadata, upload)
    page_count_verified = not _is_paginated_pdf(metadata) or verified_pdf_page_count is not None
    unprocessed_pages = _persisted_unprocessed_pages(analysis, metadata, verified_pdf_page_count)
    retryable_pages = _retryable_page_numbers(source_text)
    blocked_pages = _blocked_page_numbers(source_text)
    unreadable_pages = _unreadable_page_numbers(source_text)
    metadata_page_count = metadata.get("page_count")
    page_count = (
        verified_pdf_page_count
        if _is_paginated_pdf(metadata) and verified_pdf_page_count is not None
        else metadata_page_count
        if isinstance(metadata_page_count, int) and not isinstance(metadata_page_count, bool) and metadata_page_count > 0
        else _page_count(source_text)
    )
    metadata_processed_pages = metadata.get("processed_page_numbers")
    unprocessed_page_set = set(unprocessed_pages)
    if isinstance(metadata_processed_pages, list):
        recorded_processed_pages = metadata_processed_pages
    else:
        # Legacy rows may not have a processed-page manifest. Derive only pages
        # with actual source markers; never infer that an absent PDF page was read.
        recorded_processed_pages = [
            int(match.group(1))
            for match in re.finditer(r"(?m)^\[Page\s+(\d+)(?:\s+OCR)?\]", source_text)
        ]
        if not recorded_processed_pages and source_text.strip() and not (
            str(metadata.get("mime_type") or "").split(";", 1)[0].strip().casefold() == "application/pdf"
            or str(metadata.get("filename") or "").casefold().endswith(".pdf")
        ):
            recorded_processed_pages = [1]
    processed_pages = sorted({
        page for page in recorded_processed_pages
        if isinstance(page, int)
        and not isinstance(page, bool)
        and page > 0
        and page not in unprocessed_page_set
        and page not in set(unreadable_pages)
    })
    stored_observations = intelligence.get("observations") if isinstance(intelligence.get("observations"), list) else []
    all_observations = stored_observations
    extraction_complete = (
        analysis.extraction_status == "available"
        and page_count_verified
        and not unprocessed_pages
        and not _unreadable_page_numbers(source_text)
    )
    if not extraction_complete:
        # Never expose previously generated candidates for a document whose
        # current persisted extraction is incomplete. Review writes are also
        # blocked independently in review_document_candidate.
        all_observations = []
    visible_indexes = intelligence.get("visible_candidate_indexes")
    if not isinstance(visible_indexes, list):
        visible_indexes = list(range(min(MAX_DOCUMENT_CANDIDATE_BATCH, len(all_observations))))
    visible_indexes = [
        index for index in visible_indexes
        if isinstance(index, int) and 0 <= index < len(all_observations)
    ]
    observations = [
        {**all_observations[index], "candidate_index": index}
        for index in visible_indexes
        if isinstance(all_observations[index], dict)
    ]
    next_candidate_offset = intelligence.get("next_candidate_offset")
    if not isinstance(next_candidate_offset, int) or next_candidate_offset < 0:
        next_candidate_offset = min(MAX_DOCUMENT_CANDIDATE_BATCH, len(all_observations))
    has_more_candidates = next_candidate_offset < len(all_observations)
    return {
        "analysis_id": str(analysis.id),
        "source_evidence_id": str(analysis.source_evidence_id),
        "document_name": metadata.get("filename") or "Uploaded document",
        "document_type": metadata.get("document_type") or "general_care_document",
        "page_count": page_count,
        "extraction_status": analysis.extraction_status,
        "page_count_verified": page_count_verified,
        "intelligence_status": intelligence.get("status") or "not_run",
        "processed_page_count": intelligence.get("processed_page_count"),
        "total_page_count": (
            page_count
            if _is_paginated_pdf(metadata)
            else intelligence.get("total_page_count") or page_count
        ),
        "processed_page_numbers": intelligence.get("processed_page_numbers", []),
        "unprocessed_page_numbers": intelligence.get("unprocessed_page_numbers", []),
        "extraction_processed_page_count": len(processed_pages),
        "extraction_processed_page_numbers": processed_pages,
        "extraction_unprocessed_page_numbers": unprocessed_pages,
        "retryable_page_numbers": retryable_pages,
        "blocked_page_numbers": blocked_pages,
        "unreadable_page_numbers": unreadable_pages,
        "ocr_quality_by_page": _ocr_quality_by_page(analysis.source_text or ""),
        "model_provenance": intelligence.get("model_provenance"),
        "processing_history": intelligence.get("processing_history", []),
        "candidate_overflow": has_more_candidates,
        "has_more_candidates": has_more_candidates,
        "remaining_candidate_count": max(0, len(all_observations) - next_candidate_offset),
        "extraction_method": metadata.get("extraction_method"),
        "extracted_char_count": len(analysis.source_text or ""),
        "observations": observations,
        "open_questions": intelligence.get("open_questions", []),
        "interpretation_blocked": not extraction_complete,
        "review_required": extraction_complete and any(
            isinstance(item, dict) and (
                item.get("review_status") in {"pending_review", "corrected_pending_approval"}
                or (
                    item.get("review_status") == "deferred_by_caregiver"
                    and _document_review_defer_due(item.get("deferred_until"))
                )
            )
            for item in all_observations
        ),
        "written_to_lcr": any(
            isinstance(item, dict) and item.get("review_status") == "accepted_by_caregiver"
            for item in stored_observations
        ),
    }


@router.get("/intelligence")
def list_document_intelligence(
    request: Request,
    limit: int = Query(default=50, ge=1, le=100),
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_documents")
    rows = db.query(CaptureAnalysis).filter(
        CaptureAnalysis.person_id == person_id,
    ).order_by(CaptureAnalysis.created_at.desc()).limit(500).all()
    document_analyses = []
    candidate_evidence_ids = set()
    for analysis in rows:
        metadata = analysis.candidates if isinstance(analysis.candidates, dict) else {}
        if metadata.get("kind") != "document_extraction_v1":
            continue
        evidence_id = str(analysis.source_evidence_id or "")
        if not evidence_id:
            continue
        document_analyses.append((analysis, evidence_id))
        candidate_evidence_ids.add(evidence_id)

    # Check ownership in one query rather than issuing one query per analysis.
    # This also lets us account for saved analyses beyond the visible page limit
    # without turning the list endpoint into an N+1 query.
    valid_evidence_ids = set()
    if candidate_evidence_ids:
        valid_evidence_ids = {
            str(row[0])
            for row in db.query(Evidence.id).filter(
                Evidence.id.in_(candidate_evidence_ids),
                Evidence.person_id == person_id,
                Evidence.type == "document",
                (Evidence.evidence_status.is_(None)) | (Evidence.evidence_status != "deleted_by_caregiver"),
            ).all()
        }

    uploads_by_evidence_id = {}
    if valid_evidence_ids:
        uploads_by_evidence_id = {
            str(row.evidence_id): row
            for row in db.query(EvidenceUpload).filter(
                EvidenceUpload.evidence_id.in_(valid_evidence_ids)
            ).all()
        }

    # Detect a conservative same-readable-text match after extraction. This
    # is a suggestion only: originals are retained and no version or duplicate
    # relationship is created without a caregiver decision.
    latest_by_evidence = {}
    for analysis, evidence_id in document_analyses:
        if len(latest_by_evidence) >= MAX_DOCUMENT_TEXT_MATCH_CANDIDATES:
            break
        if evidence_id in valid_evidence_ids and evidence_id not in latest_by_evidence:
            latest_by_evidence[evidence_id] = analysis
    text_fingerprints = {}
    possible_text_matches = {}
    for evidence_id, analysis in reversed(list(latest_by_evidence.items())):
        upload = uploads_by_evidence_id.get(evidence_id)
        metadata = analysis.candidates if isinstance(analysis.candidates, dict) else {}
        source_text = analysis.source_text or ""
        if (
            upload is None
            or analysis.extraction_status != "available"
            or metadata.get("kind") != "document_extraction_v1"
            or metadata.get("binary_sha256") != upload.sha256
            or metadata.get("source_text_sha256") != hashlib.sha256(source_text.strip().encode("utf-8")).hexdigest()
            or _unreadable_page_numbers(source_text)
        ):
            continue
        verified_page_count = _verified_pdf_page_count(metadata, upload)
        if _is_paginated_pdf(metadata) and verified_page_count is None:
            continue
        if _persisted_unprocessed_pages(analysis, metadata, verified_page_count):
            continue
        text_without_quality = re.sub(r"(?m)^\[OCR quality:.*\]\s*$", "", _page_parsing_text(source_text))
        normalized_text = _normalized_extraction_text(text_without_quality).casefold()
        if len(normalized_text) < 80:
            continue
        fingerprint = hashlib.sha256(normalized_text.encode("utf-8")).hexdigest()
        previous = text_fingerprints.get(fingerprint)
        if previous and previous["binary_sha256"] != upload.sha256:
            possible_text_matches[evidence_id] = previous
        text_fingerprints[fingerprint] = {
            "evidence_id": evidence_id,
            "document_name": metadata.get("filename") or "another saved document",
            "binary_sha256": upload.sha256,
        }

    items = []
    seen_evidence_ids = set()
    for analysis, evidence_id in document_analyses:
        if evidence_id not in valid_evidence_ids:
            continue
        if evidence_id in seen_evidence_ids:
            continue
        seen_evidence_ids.add(evidence_id)
        if len(items) < limit:
            response = _response(analysis, uploads_by_evidence_id.get(evidence_id))
            text_match = possible_text_matches.get(evidence_id)
            if text_match:
                response["possible_text_duplicate_of_evidence_id"] = text_match["evidence_id"]
                response["possible_text_duplicate_document_name"] = text_match["document_name"]
            items.append(response)
    # A completed worker job is not proof that document extraction was
    # persisted. Keep that distinction visible to the caregiver: if the
    # completed job has no corresponding saved analysis, surface it as a
    # retryable failure instead of silently dropping it from the queue view.
    processing_jobs = []
    seen_evidence_ids = set()
    jobs = []
    if inspect(db.get_bind()).has_table("qwen_background_jobs"):
        jobs = db.query(QwenBackgroundJob).filter(
            QwenBackgroundJob.person_id == person_id,
            QwenBackgroundJob.workflow == "document_intake",
            QwenBackgroundJob.status.in_(["queued", "processing", "failed", "cancelled", "completed"]),
        ).order_by(QwenBackgroundJob.created_at.desc()).limit(500).all()
    jobs_with_evidence = []
    job_evidence_ids = set()
    for job in jobs:
        try:
            evidence_ids = json.loads(job.evidence_ids_json or "[]")
        except (TypeError, ValueError):
            continue
        if not isinstance(evidence_ids, list):
            continue
        owned_ids = [value for value in evidence_ids if isinstance(value, str)]
        jobs_with_evidence.append((job, owned_ids))
        job_evidence_ids.update(owned_ids)

    # Match completed jobs to persisted document analyses independently of
    # the visible analysis page and its bounded recent-history query.
    analyzed_evidence_ids = set()
    if job_evidence_ids:
        analysis_rows = db.query(
            CaptureAnalysis.source_evidence_id, CaptureAnalysis.candidates
        ).filter(
            CaptureAnalysis.person_id == person_id,
            CaptureAnalysis.source_evidence_id.in_(job_evidence_ids),
        ).all()
        analyzed_evidence_ids = {
            str(source_evidence_id)
            for source_evidence_id, candidates in analysis_rows
            if source_evidence_id
            and isinstance(candidates, dict)
            and candidates.get("kind") == "document_extraction_v1"
        }

    for job, evidence_ids in jobs_with_evidence:
        for evidence_id in evidence_ids:
            if not isinstance(evidence_id, str) or evidence_id in seen_evidence_ids:
                continue
            seen_evidence_ids.add(evidence_id)
            # The job is scoped to this same person and caregiver. Confirm the
            # evidence still belongs to that scope before exposing job status.
            owned = db.query(Evidence.id).filter(
                Evidence.id == evidence_id,
                Evidence.person_id == person_id,
                Evidence.type == "document",
                (Evidence.evidence_status.is_(None)) | (Evidence.evidence_status != "deleted_by_caregiver"),
            ).first()
            if owned is None:
                continue
            if job.status == "completed" and evidence_id in analyzed_evidence_ids:
                continue
            completed_without_analysis = job.status == "completed"
            cancelled_job = job.status == "cancelled"
            processing_jobs.append({
                "evidence_id": evidence_id,
                "job_id": job.id,
                "status": "failed" if completed_without_analysis or cancelled_job else job.status,
                "attempt_count": job.attempt_count,
                "error_code": job.error_code or (
                    "completed_without_analysis" if completed_without_analysis
                    else "cancelled" if cancelled_job
                    else None
                ),
            })
    return {
        "items": items,
        "count": len(items),
        "processing_jobs": processing_jobs,
        "identity_scope": "server_session_person_and_document_permission",
    }


@router.post("/{evidence_id}/queue", status_code=202)
def queue_document_intake(evidence_id: str, request: Request, db: Session = Depends(get_db)):
    """Queue or resume document OCR and understanding without blocking the caregiver."""
    person_id, caregiver_id = _identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_documents")
    _evidence, _upload = _source(evidence_id, person_id, caregiver_id, db)

    job = db.query(QwenBackgroundJob).filter(
        QwenBackgroundJob.person_id == person_id,
        QwenBackgroundJob.workflow == "document_intake",
        QwenBackgroundJob.evidence_ids_json == json.dumps([evidence_id]),
    ).order_by(QwenBackgroundJob.created_at.desc()).first()

    if job is not None and job.status in {"queued", "processing"}:
        return {
            "job_id": job.id,
            "evidence_id": evidence_id,
            "status": job.status,
            "idempotent_replay": True,
        }

    if job is not None and job.status == "completed":
        completed_analysis = db.query(CaptureAnalysis).filter(
            CaptureAnalysis.person_id == person_id,
            CaptureAnalysis.source_evidence_id == evidence_id,
        ).order_by(CaptureAnalysis.created_at.desc(), CaptureAnalysis.id.desc()).first()
        completed_metadata = completed_analysis.candidates if completed_analysis and isinstance(completed_analysis.candidates, dict) else {}
        if completed_metadata.get("kind") == "document_extraction_v1":
            return {
                "job_id": job.id,
                "evidence_id": evidence_id,
                "status": "completed",
                "analysis_available": True,
                "idempotent_replay": True,
            }

    previous_status = job.status if job is not None else None
    if job is None:
        job = QwenBackgroundJob(
            person_id=person_id,
            caregiver_id=caregiver_id,
            task_text="Process saved document for caregiver review.",
            context_text=json.dumps({"originating_request_id": current_request_id()}),
            evidence_ids_json=json.dumps([evidence_id]),
            workflow="document_intake",
            status="queued",
        )
        db.add(job)
        db.flush()
    else:
        try:
            existing_job_context = json.loads(job.context_text or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            existing_job_context = {}
        if isinstance(existing_job_context, dict) and not existing_job_context.get("originating_request_id"):
            originating_request_id = current_request_id()
            if originating_request_id:
                existing_job_context["originating_request_id"] = originating_request_id
                job.context_text = json.dumps(existing_job_context, sort_keys=True)
        job.status = "queued"
        job.attempt_count = 0
        job.available_at = datetime.now(timezone.utc)
        job.locked_at = None
        job.completed_at = None
        job.error_code = None
        job.result_text = None

    db.add(QwenJobEvent(
        job_id=job.id,
        person_id=person_id,
        caregiver_id=caregiver_id,
        event_type="document_intake_retried" if previous_status else "document_intake_queued",
        from_status=previous_status,
        to_status="queued",
        metadata_json={
            "source_evidence_id": evidence_id,
            "written_to_lcr": False,
            "originating_request_id": current_request_id(),
        },
    ))
    db.commit()
    db.refresh(job)
    return {
        "job_id": job.id,
        "evidence_id": evidence_id,
        "status": job.status,
        "idempotent_replay": False,
    }


@router.post("/{evidence_id}/intelligence", status_code=201)
def analyze_saved_document(evidence_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_documents")
    evidence, upload = _source(evidence_id, person_id, caregiver_id, db)
    analysis = _analysis_for_evidence(evidence_id, person_id, caregiver_id, db)
    metadata = _metadata(analysis)
    duplicate_of_evidence_id = _duplicate_of(evidence)
    if metadata.get("binary_sha256") != upload.sha256:
        raise HTTPException(status_code=409, detail="The extraction does not match the preserved original file")
    _verify_persisted_extraction(analysis, upload, db)
    _require_complete_extraction(analysis, upload)
    metadata = _metadata(analysis)
    original_candidates = copy.deepcopy(metadata)
    existing = _intelligence(analysis)
    resume_intelligence = {}
    if existing:
        pending_pages = existing.get("unprocessed_page_numbers")
        stored_observations = existing.get("observations") if isinstance(existing.get("observations"), list) else []
        next_candidate_offset = existing.get("next_candidate_offset")
        if not isinstance(next_candidate_offset, int) or next_candidate_offset < 0:
            next_candidate_offset = min(MAX_DOCUMENT_CANDIDATE_BATCH, len(stored_observations))
        has_more_candidates = next_candidate_offset < len(stored_observations)
        if existing.get("status") == "partial" and (
            (isinstance(pending_pages, list) and pending_pages) or has_more_candidates
        ):
            resume_intelligence = existing
        else:
            try:
                evidence, upload, current_analysis = _lock_document_source_and_analysis(
                    db, evidence_id, person_id, str(analysis.id), upload.sha256, caregiver_id
                )
                if _metadata(current_analysis) != original_candidates:
                    db.rollback()
                    return _response(current_analysis, upload)
                analysis = current_analysis
                persist_source_clarification_questions(
                    db,
                    person_id=person_id,
                    caregiver_id=caregiver_id,
                    source_kind="document_extraction",
                    source_record_type="evidence",
                    source_record_id=str(evidence.id),
                    evidence_ids=[str(evidence.id)],
                    questions=existing.get("open_questions") or [],
                )
                db.commit()
            except HTTPException:
                db.rollback()
                raise
            except Exception:
                db.rollback()
                logger.exception("Could not backfill saved document clarification questions for evidence %s", evidence.id)
            return _response(analysis, upload)

    # If page extraction is complete, reveal the next bounded candidate group
    # only after the caregiver has made a final decision on the current group.
    if resume_intelligence and not (resume_intelligence.get("unprocessed_page_numbers") or []):
        stored = resume_intelligence.get("observations") if isinstance(resume_intelligence.get("observations"), list) else []
        visible = resume_intelligence.get("visible_candidate_indexes")
        if not isinstance(visible, list):
            visible = list(range(min(MAX_DOCUMENT_CANDIDATE_BATCH, len(stored))))
        visible = [index for index in visible if isinstance(index, int) and 0 <= index < len(stored)]
        batch_final = all(
            stored[index].get("review_status") in {"accepted_by_caregiver", "rejected_by_caregiver"}
            for index in visible
            if isinstance(stored[index], dict)
        )
        next_offset = resume_intelligence.get("next_candidate_offset")
        if not isinstance(next_offset, int) or next_offset < 0:
            next_offset = min(MAX_DOCUMENT_CANDIDATE_BATCH, len(stored))
        if next_offset < len(stored) and batch_final:
            evidence, upload, current_analysis = _lock_document_source_and_analysis(
                db, evidence_id, person_id, str(analysis.id), upload.sha256, caregiver_id
            )
            if _metadata(current_analysis) != original_candidates:
                db.rollback()
                return _response(current_analysis, upload)
            analysis = current_analysis
            updated = copy.deepcopy(metadata)
            intelligence = updated["document_intelligence"]
            end = min(next_offset + MAX_DOCUMENT_CANDIDATE_BATCH, len(stored))
            intelligence["visible_candidate_indexes"] = list(range(next_offset, end))
            intelligence["next_candidate_offset"] = end
            intelligence["candidate_overflow"] = end < len(stored)
            intelligence["status"] = "partial" if intelligence["candidate_overflow"] or intelligence.get("unreadable_page_numbers") else "available"
            analysis.candidates = updated
            db.add(analysis)
            db.commit()
            db.refresh(analysis)
            return _response(analysis, upload)
        if next_offset < len(stored):
            evidence, upload, current_analysis = _lock_document_source_and_analysis(
                db, evidence_id, person_id, str(analysis.id), upload.sha256, caregiver_id
            )
            db.rollback()
            return _response(current_analysis, upload)

    source_text = (analysis.source_text or "").strip()
    if not source_text:
        raise HTTPException(status_code=422, detail="No persisted extracted text is available; no document interpretation was generated")
    # Process each page independently so a long discharge packet cannot be
    # silently truncated to the first 12k characters by the Qwen gateway.
    raw_observations = []
    all_open_questions = []
    page_inputs = split_document_pages(source_text)
    unreadable_pages = unreadable_page_numbers(source_text)
    all_page_numbers = sorted({int(match.group(1)) for match in re.finditer(r"(?m)^\[Page\s+(\d+)", source_text)})
    if not page_inputs:
        raise HTTPException(status_code=422, detail="No readable page text is available for document understanding")

    if resume_intelligence:
        page_window_start = resume_intelligence.get("next_page_window_start")
        chunk_offset = resume_intelligence.get("next_chunk_offset", 0)
        if not isinstance(page_window_start, int) or page_window_start < 0:
            pending = set(resume_intelligence.get("unprocessed_page_numbers") or [])
            page_window_start = next(
                (index for index, (number, _) in enumerate(page_inputs) if number in pending),
                0,
            )
        if not isinstance(chunk_offset, int) or chunk_offset < 0:
            chunk_offset = 0
    else:
        page_window_start = 0
        chunk_offset = 0

    selected_pages = page_inputs[page_window_start:page_window_start + MAX_DOCUMENT_QWEN_PAGES]
    qwen_chunks = chunk_document_pages(selected_pages)
    selected_chunks = qwen_chunks[chunk_offset:chunk_offset + MAX_DOCUMENT_QWEN_CHUNKS]
    next_chunk_offset = chunk_offset + len(selected_chunks)
    if next_chunk_offset < len(qwen_chunks):
        next_page_window_start = page_window_start
        next_chunk_offset_to_store = next_chunk_offset
        unprocessed_pages = {number for number, _ in qwen_chunks[next_chunk_offset:]}
        unprocessed_pages.update(number for number, _ in page_inputs[page_window_start + len(selected_pages):])
    else:
        next_page_window_start = page_window_start + len(selected_pages)
        next_chunk_offset_to_store = 0
        unprocessed_pages = {number for number, _ in page_inputs[next_page_window_start:]}
    unprocessed_pages = sorted(unprocessed_pages)
    for page_number, page_text in selected_chunks:
        try:
            page_result = extract_review_candidates(
                page_text,
                source_event_id="",
                source_evidence_id=str(evidence.id),
                workflow_id="document_candidate_extraction",
                audit_context={
                    "person_id": person_id,
                    "caregiver_id": caregiver_id,
                    "request_id": getattr(getattr(request, "state", None), "request_id", None),
                    "source_document_analysis_ids": [str(analysis.id)],
                },
            )
        except HTTPException:
            db.rollback()
            raise
        if isinstance(page_result, dict):
            page_items = page_result.get("observations")
            if isinstance(page_items, list):
                raw_observations.extend(page_items)
            page_questions = page_result.get("open_questions")
            if isinstance(page_questions, list):
                all_open_questions.extend(
                    value.strip()[:300]
                    for value in page_questions
                    if isinstance(value, str) and value.strip()
                )
    prior_observations = copy.deepcopy(resume_intelligence.get("observations") or [])
    grounded = prior_observations
    seen_quotes = {
        item.get("source_quote")
        for item in prior_observations
        if isinstance(item, dict) and isinstance(item.get("source_quote"), str)
    }
    for item in raw_observations:
        if not isinstance(item, dict):
            continue
        quote = item.get("source_quote")
        subject = item.get("subject")
        observation = item.get("observation")
        if not all(isinstance(value, str) and value.strip() for value in (quote, subject, observation)):
            continue
        if quote not in source_text or quote in seen_quotes:
            continue
        # The model may identify the quote, but it may not paraphrase or extend it.
        if observation.strip() not in quote or subject.strip().casefold() not in quote.casefold():
            continue
        seen_quotes.add(quote)
        canonical = canonical_candidate(
            item,
            document_id=str(evidence.id),
            source_text=source_text,
        )
        wellbeing_detail = normalize_source_grounded_wellbeing_detail(
            source_text=quote,
            observation_text=observation,
        )
        if wellbeing_detail is not None:
            canonical["wellbeing_details"] = {
                "attribute": wellbeing_detail["attribute"],
                "normalized_value": wellbeing_detail.get("normalized_value"),
                "units": wellbeing_detail.get("units"),
                "epistemic_status": wellbeing_detail["epistemic_status"],
                "negated": wellbeing_detail["negated"],
                "has_hedge": bool(wellbeing_detail.get("hedge_marker")),
            }
        extraction_method = str(metadata.get("extraction_method") or "")
        if duplicate_of_evidence_id:
            canonical["warnings"].append(DUPLICATE_COPY_WARNING)
        if "server_pdf_text" in extraction_method:
            canonical["warnings"].append("PDF text extraction may flatten multi-column or table reading order; compare this passage with the original page.")
        if "tesseract" in extraction_method:
            canonical["warnings"].append("OCR text may misread names, dates, decimal points, strengths or dosage instructions; verify against the original page.")
        grounded.append({
            "subject": subject.strip()[:120],
            "observation": observation.strip()[:500],
            "source_quote": quote,
            "source_evidence_id": str(evidence.id),
            "review_status": "pending_review",
            "extraction_method": str(item.get("extraction_method") or "qwen_verbatim_source_extraction"),
            "page_number": canonical["page_number"],
            "source_excerpt": canonical["source_excerpt"],
            "field_type": canonical["field_type"],
            "extracted_value": canonical["extracted_value"],
            "event_date": canonical["event_date"],
            "recorded_date": canonical["recorded_date"],
            "extracted_at": canonical["extracted_at"],
            "confidence": canonical["confidence"],
            "warnings": canonical["warnings"],
            "canonical_candidate": canonical,
        })
    apply_medication_conflict_warnings(grounded)
    for candidate in grounded:
        canonical = candidate["canonical_candidate"]
        canonical["warnings"] = list(candidate.get("warnings") or canonical.get("warnings") or [])

    # Compare source candidates against all person-scoped medication records
    # returned by the continuity projection, not only records labelled active.
    # A match creates a professional clarification, never a medication change
    # or an inferred administration instruction.
    medication_projection_available = True
    try:
        from app.api.care_continuity import current_medication_records
        medication_projection = current_medication_records(request, db, include_inactive=True)
        medication_records = medication_projection.get("medications", [])
    except Exception:
        logger.exception("Current medication projection unavailable during document reconciliation")
        medication_projection_available = False
        medication_records = []
        for candidate in grounded:
            if candidate.get("field_type") == "medication":
                candidate.setdefault("warnings", []).append(
                    "SolenOS could not compare this medication candidate with the current medication record. Do not treat it as a current instruction without professional confirmation."
                )
    for candidate in grounded:
        if candidate.get("field_type") != "medication":
            continue
        matching_medication, exact_match_count = _match_exact_medication_record(
            candidate.get("subject"), medication_records
        )
        if exact_match_count > 1:
            candidate.setdefault("warnings", []).append(
                "More than one medication record has this exact name. SolenOS did not choose one. Review the records and confirm which prescription the document refers to."
            )
        # An exact duplicate upload may arrive after the first copy already
        # created a conflict question and the medication projection stopped
        # presenting either side as a current choice. Reuse that question's
        # subject mapping rather than losing the medication relationship.
        existing_source_question = None
        for question in db.query(OpenQuestion).filter(
            OpenQuestion.person_id == person_id,
            OpenQuestion.subject_type.in_(("medication", "medication_report")),
            OpenQuestion.intended_answerer_role == "professional",
            OpenQuestion.status == "open",
        ).all():
            context_items = question.context if isinstance(question.context, list) else []
            if any(
                isinstance(item, dict)
                and item.get("source_sha256") == upload.sha256
                and str(item.get("candidate_subject") or "").casefold() == str(candidate.get("subject") or "").casefold()
                and item.get("source_quote") == candidate.get("source_quote")
                for item in context_items
            ):
                existing_source_question = question
                question_context = next(
                    item for item in context_items
                    if isinstance(item, dict)
                    and item.get("source_sha256") == upload.sha256
                    and str(item.get("candidate_subject") or "").casefold() == str(candidate.get("subject") or "").casefold()
                    and item.get("source_quote") == candidate.get("source_quote")
                )
                if question.subject_type == "medication":
                    candidate["matched_lcr_medication_id"] = str(question.subject_id)
                    candidate["matched_lcr_medication_name"] = question_context.get("existing_medication_name")
                    candidate["matched_lcr_medication_review_after_days"] = question_context.get("existing_medication_review_after_days")
                else:
                    candidate["unmatched_medication_report_question_id"] = str(question.id)
                    candidate["medication_match_status"] = question_context.get("matching_status", "unmatched")
                candidate["professional_confirmation_question_id"] = str(question.id)
                break
        if matching_medication is None and existing_source_question is None:
            if not medication_projection_available:
                continue
            matching_status = "multiple_exact_name_matches" if exact_match_count > 1 else "no_exact_name_match"
            question_id = _persist_unmatched_document_medication_question(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                evidence_id=evidence_id,
                analysis_id=analysis.id,
                upload=upload,
                candidate=candidate,
                matching_status=matching_status,
            )
            if question_id:
                candidate["unmatched_medication_report_question_id"] = question_id
                candidate["professional_confirmation_question_id"] = question_id
                candidate["medication_match_status"] = matching_status
            else:
                continue
        if matching_medication is not None:
            candidate["matched_lcr_medication_id"] = str(matching_medication.get("medication_id"))
            candidate["matched_lcr_medication_name"] = matching_medication.get("name")
            candidate["matched_lcr_medication_review_after_days"] = matching_medication.get("review_after_days")
            question_id = _persist_medication_document_conflict_question(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                evidence_id=evidence_id,
                analysis_id=analysis.id,
                upload=upload,
                candidate=candidate,
                medication_record=matching_medication,
            )
            if question_id:
                candidate["professional_confirmation_question_id"] = question_id
        if candidate.get("unmatched_medication_report_question_id"):
            candidate.setdefault("warnings", []).append(
                "This document reports a medication change that is not linked to one saved medicine record. Choose the correct record before professional confirmation; SolenOS has not changed any medication instructions."
            )
        elif candidate.get("professional_confirmation_question_id"):
            candidate.setdefault("warnings", []).append(
                "This document appears to conflict with the current medication record. The instruction is unconfirmed; a prescribing professional or pharmacist must confirm it before any medication decision."
            )
        if candidate.get("professional_confirmation_question_id"):
            candidate["canonical_candidate"]["warnings"] = list(candidate["warnings"])

    metadata = copy.deepcopy(metadata)
    try:
        configured_model = get_ollama_config()[1]
        configured_provider = "private_ollama"
    except HTTPException:
        configured_model = None
        configured_provider = "unavailable_or_test_stub"
    model_provenance = {
        "provider": configured_provider,
        "model_tag": configured_model,
        "model_digest": None,
        "model_digest_status": "not_exposed_by_ollama_chat_response",
        "processing_version": "document_intelligence_v1",
        "prompt_version": "source_grounded_review_candidates_v1",
        "extraction_source": "persisted_server_extraction",
        "source_evidence_id": str(evidence.id),
        "source_text_sha256": hashlib.sha256(source_text.encode("utf-8")).hexdigest(),
        "processed_at": datetime.now(timezone.utc).isoformat(),
        "model_authority": "review_only",
    }
    prior_processing_history = resume_intelligence.get("processing_history")
    processing_history = list(prior_processing_history) if isinstance(prior_processing_history, list) else []
    prior_provenance = resume_intelligence.get("model_provenance")
    if isinstance(prior_provenance, dict) and (not processing_history or processing_history[-1] != prior_provenance):
        processing_history.append(prior_provenance)
    processing_history.append(model_provenance)
    previous_visible_indexes = resume_intelligence.get("visible_candidate_indexes")
    prior_observations = resume_intelligence.get("observations")
    prior_observations = prior_observations if isinstance(prior_observations, list) else []
    prior_next_candidate_offset = resume_intelligence.get("next_candidate_offset")
    if not isinstance(prior_next_candidate_offset, int) or prior_next_candidate_offset < 0:
        prior_next_candidate_offset = min(MAX_DOCUMENT_CANDIDATE_BATCH, len(prior_observations))
    if isinstance(previous_visible_indexes, list):
        visible_candidate_indexes = [
            index for index in previous_visible_indexes
            if isinstance(index, int) and 0 <= index < len(grounded)
        ]
        # Page-window resume can append candidates after the initial review
        # batch was formed. If every previously extracted candidate was
        # already visible and that batch has capacity, include the new
        # candidates now instead of falsely marking them as hidden overflow.
        if (
            len(visible_candidate_indexes) < MAX_DOCUMENT_CANDIDATE_BATCH
            and prior_next_candidate_offset >= len(prior_observations)
        ):
            visible_start = min(visible_candidate_indexes, default=0)
            visible_end = min(
                visible_start + MAX_DOCUMENT_CANDIDATE_BATCH,
                len(grounded),
            )
            visible_candidate_indexes = list(range(visible_start, visible_end))
            next_candidate_offset = visible_end
        else:
            next_candidate_offset = prior_next_candidate_offset
    else:
        visible_candidate_indexes = list(range(min(MAX_DOCUMENT_CANDIDATE_BATCH, len(grounded))))
        next_candidate_offset = min(MAX_DOCUMENT_CANDIDATE_BATCH, len(grounded))
    candidate_overflow = next_candidate_offset < len(grounded)
    metadata["document_intelligence"] = {
        "version": 1,
        "model_provenance": model_provenance,
        "processing_history": processing_history[-20:],
        "observations": grounded,
        "open_questions": list(dict.fromkeys([
            *[
                value for value in (resume_intelligence.get("open_questions") or [])
                if isinstance(value, str)
                and value.strip()
                and not value.startswith("Only the first ")
                and not value.startswith("Qwen reached the ")
                and not value.startswith("Pages ")
                and not value.startswith("Document understanding has more readable pages")
            ],
            *[
                value.strip()[:300]
                for value in all_open_questions[:3]
                if isinstance(value, str) and value.strip()
            ],
            *(
                [f"Document understanding has more readable pages to process. Remaining pages {', '.join(map(str, unprocessed_pages))} will be processed on retry."]
                if unprocessed_pages else []
            ),
            *(
                [f"Pages {', '.join(map(str, unreadable_pages))} have no readable extracted text. Review the original pages manually; no facts were inferred from them."]
                if unreadable_pages else []
            ),
            *(
                ["More source-backed statements are available after this group is reviewed."]
                if candidate_overflow else []
            ),
        ])),
        "processed_page_count": len(set(resume_intelligence.get("processed_page_numbers") or []) | {number for number, _ in selected_chunks}),
        "total_readable_page_count": len(page_inputs),
        "total_page_count": len(all_page_numbers) or len(page_inputs),
        "processed_page_numbers": sorted(set(resume_intelligence.get("processed_page_numbers") or []) | {number for number, _ in selected_chunks}),
        "unprocessed_page_numbers": unprocessed_pages,
        "unreadable_page_numbers": unreadable_pages,
        "next_page_window_start": next_page_window_start,
        "next_chunk_offset": next_chunk_offset_to_store,
        "candidate_overflow": candidate_overflow,
        "visible_candidate_indexes": visible_candidate_indexes,
        "next_candidate_offset": next_candidate_offset,
        "status": "partial" if (unprocessed_pages or unreadable_pages or candidate_overflow) else "available",
        "model_authority": "review_only",
        "source_text_sha256": hashlib.sha256(source_text.encode("utf-8")).hexdigest(),
    }
    evidence, upload, current_analysis = _lock_document_source_and_analysis(
        db, evidence_id, person_id, str(analysis.id), upload.sha256, caregiver_id
    )
    if _metadata(current_analysis) != original_candidates:
        db.rollback()
        return _response(current_analysis, upload)
    analysis = current_analysis
    analysis.candidates = metadata
    db.add(analysis)
    persist_source_clarification_questions(
        db,
        person_id=person_id,
        caregiver_id=caregiver_id,
        source_kind="document_extraction",
        source_record_type="evidence",
        source_record_id=str(evidence.id),
        evidence_ids=[str(evidence.id)],
        questions=metadata["document_intelligence"]["open_questions"],
    )
    db.commit()
    db.refresh(analysis)
    return _response(analysis, upload)





@router.get("/intelligence/{analysis_id}/review-history")
def list_document_review_history(
    analysis_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_documents")
    analysis = db.query(CaptureAnalysis).filter(
        CaptureAnalysis.id == analysis_id,
        CaptureAnalysis.person_id == person_id,
    ).first()
    if analysis is None:
        raise HTTPException(status_code=404, detail="Document analysis not found")

    # A retry that preserves review history creates a new analysis row and
    # links it to its predecessor. Read the entire same-source chain so a
    # successful re-extraction cannot make earlier caregiver decisions vanish.
    source_evidence_id = str(analysis.source_evidence_id or "")
    pending_analysis_ids = [analysis_id]
    visited_analysis_ids = set()
    while pending_analysis_ids:
        current_id = pending_analysis_ids.pop()
        if current_id in visited_analysis_ids:
            continue
        current = db.query(CaptureAnalysis).filter(
            CaptureAnalysis.id == current_id,
            CaptureAnalysis.person_id == person_id,
            CaptureAnalysis.source_evidence_id == source_evidence_id,
        ).first()
        if current is None:
            continue
        visited_analysis_ids.add(current_id)
        current_metadata = current.candidates if isinstance(current.candidates, dict) else {}
        for linked_id in (
            current_metadata.get("retry_of_analysis_id"),
            current_metadata.get("superseded_by_analysis_id"),
        ):
            if isinstance(linked_id, str) and linked_id and linked_id not in visited_analysis_ids:
                pending_analysis_ids.append(linked_id)

    rows = db.query(DocumentReviewEvent).filter(
        DocumentReviewEvent.analysis_id.in_(visited_analysis_ids),
        DocumentReviewEvent.person_id == person_id,
        DocumentReviewEvent.source_evidence_id == source_evidence_id,
    ).order_by(
        DocumentReviewEvent.created_at.asc(),
        DocumentReviewEvent.decision_version.asc(),
    ).all()
    return {
        "analysis_id": analysis_id,
        "source_evidence_id": source_evidence_id,
        "source_analysis_ids": sorted(visited_analysis_ids),
        "items": [
            {
                "id": row.id,
                "source_analysis_id": row.analysis_id,
                "candidate_index": row.candidate_index,
                "decision_version": row.decision_version,
                "decision": row.decision,
                "rationale": row.rationale,
                "before": row.before_state,
                "after": row.after_state,
                "source_evidence_id": row.source_evidence_id,
                "resulting_assertion_id": row.resulting_assertion_id,
                "reviewed_by_caregiver_id": row.caregiver_id,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows
        ],
        "count": len(rows),
        "history_authority": "append_only_document_review_events",
        "history_scope": "current_and_prior_extraction_passes",
    }


def _persist_document_delta_run(
    db: Session,
    *,
    person_id: str,
    caregiver_id: str,
    evidence_id: str,
    source_text: str,
    candidate: dict,
) -> str:
    quote = candidate.get("source_quote")
    if not isinstance(quote, str) or not quote or quote not in source_text:
        raise ValueError("accepted_document_candidate_source_quote_missing")
    result = reconcile_document_delta(
        db,
        person_id=person_id,
        event_date=_explicit_document_event_datetime(candidate, quote),
        source="SolenOS Document Intelligence",
        # Only the caregiver-approved candidate may enter the Delta Engine.
        # Passing the entire document here would let unreviewed Qwen candidates
        # influence longitudinal change detection.
        content=quote,
        evidence_ids=[evidence_id],
        persist=True,
        created_by_caregiver_id=caregiver_id,
        model_enrichment=False,
    )
    run_id = (result.get("provenance") or {}).get("delta_run_id")
    if not run_id:
        raise RuntimeError("document_delta_run_not_persisted")
    return str(run_id)


@router.post("/intelligence/{analysis_id}/review")
def review_document_candidate(
    analysis_id: str,
    payload: CandidateReview,
    request: Request,
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_documents")
    require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
    analysis = db.query(CaptureAnalysis).filter(
        CaptureAnalysis.id == analysis_id,
        CaptureAnalysis.person_id == person_id,
    ).with_for_update().first()
    if analysis is None:
        raise HTTPException(status_code=404, detail="Document analysis not found")
    metadata = _metadata(analysis)
    intelligence = _intelligence(analysis)
    observations = intelligence.get("observations")
    if not isinstance(observations, list) or payload.candidate_index >= len(observations):
        raise HTTPException(status_code=404, detail="Document candidate not found")
    evidence_id = str(analysis.source_evidence_id or "")
    evidence, upload = _source(evidence_id, person_id, caregiver_id, db)
    if metadata.get("binary_sha256") != upload.sha256:
        raise HTTPException(status_code=409, detail="The original document no longer matches the extracted source")
    _verify_persisted_extraction(analysis, upload, db)
    _require_complete_extraction(analysis, upload)
    metadata = _metadata(analysis)
    intelligence = _intelligence(analysis)
    observations = intelligence.get("observations")
    if not isinstance(observations, list) or payload.candidate_index >= len(observations):
        raise HTTPException(status_code=404, detail="Document candidate not found")
    if hashlib.sha256((analysis.source_text or "").strip().encode("utf-8")).hexdigest() != intelligence.get("source_text_sha256"):
        raise HTTPException(status_code=409, detail="The persisted extraction text changed after candidate generation")

    updated = copy.deepcopy(metadata)
    intelligence = updated["document_intelligence"]
    candidate = intelligence["observations"][payload.candidate_index]
    if payload.decision in {"accept", "correct"} and payload.understanding_confirmed is not True:
        raise HTTPException(
            status_code=409,
            detail="Review and confirm the extracted wording and source quotation before approving or correcting this document detail.",
        )
    # Accepted or corrected details must have an exact source-page link.
    # A caregiver may still reject an untraceable suggestion so it cannot remain
    # in the review queue or be mistaken for accepted care information.
    try:
        resolved_source_page = _resolve_candidate_source_page(candidate, analysis.source_text or "")
    except HTTPException:
        if payload.decision not in {"reject", "clarify", "defer", "resume"}:
            raise
        resolved_source_page = None
    candidate["page_number"] = resolved_source_page
    if isinstance(candidate.get("canonical_candidate"), dict):
        candidate["canonical_candidate"]["page_number"] = resolved_source_page
    # Reject a decision based on a stale UI snapshot. Candidate indices are
    # positional; source wording and subject bind the action to what the
    # caregiver actually saw, while the existing row lock serializes review.
    if (
        candidate.get("source_quote") != payload.expected_source_quote
    ):
        raise HTTPException(
            status_code=409,
            detail="This document suggestion changed after it was displayed. Refresh the document review before deciding.",
        )
    if (
        candidate.get("subject") != payload.expected_subject
        or candidate.get("observation") != payload.expected_observation
    ):
        raise HTTPException(
            status_code=409,
            detail="This document suggestion changed after it was displayed. Refresh the document review before deciding.",
        )
    canonical_candidate = candidate.get("canonical_candidate")
    current_candidate_id = (
        canonical_candidate.get("candidate_id")
        if isinstance(canonical_candidate, dict) else None
    )
    if (
        payload.expected_candidate_id is not None
        and current_candidate_id != payload.expected_candidate_id
    ):
        raise HTTPException(
            status_code=409,
            detail="This document suggestion changed after it was displayed. Refresh the document review before deciding.",
        )
    status = candidate.get("review_status")
    if status in {"accepted_by_caregiver", "rejected_by_caregiver"}:
        prior = candidate.get("review_decision")
        if prior == payload.decision:
            accepted_assertion = None
            if prior == "accept":
                # The append-only review event is the durable idempotency
                # source of truth. Candidate JSON is a compatibility projection
                # and may lag after a partial write/retry.
                prior_event = db.query(DocumentReviewEvent).filter(
                    DocumentReviewEvent.analysis_id == analysis_id,
                    DocumentReviewEvent.candidate_index == payload.candidate_index,
                    DocumentReviewEvent.decision == "accept",
                ).order_by(DocumentReviewEvent.decision_version.desc()).first()
                accepted_assertion_id = (
                    prior_event.resulting_assertion_id if prior_event
                    else candidate.get("accepted_assertion_id")
                )
                if accepted_assertion_id:
                    accepted_assertion = db.query(CareAssertion).filter(
                        CareAssertion.id == accepted_assertion_id,
                        CareAssertion.person_id == person_id,
                    ).first()
            active_assertion = (
                accepted_assertion is not None
                and accepted_assertion.assertion_status not in {"rejected", "superseded", "retracted", "withdrawn"}
            )
            replay_changed = False
            if active_assertion:
                try:
                    # Idempotent acceptance can also repair a historical
                    # partial projection from before structured wellbeing
                    # observations were added. The persistence helper is
                    # exact-span and idempotent, and still applies person scope.
                    wellbeing_observation_id = persist_document_wellbeing_observation(
                        db,
                        person_id=person_id,
                        caregiver_id=caregiver_id,
                        evidence_id=evidence_id,
                        source_text=analysis.source_text or "",
                        candidate=candidate,
                        reported_at=datetime.now(timezone.utc),
                        occurred_at=_explicit_document_event_datetime(
                            candidate, str(candidate.get("source_quote") or "")
                        ),
                        duplicate_source=bool(_duplicate_of(evidence)),
                    )
                    if wellbeing_observation_id and candidate.get("accepted_wellbeing_observation_id") != wellbeing_observation_id:
                        candidate["accepted_wellbeing_observation_id"] = wellbeing_observation_id
                        replay_changed = True
                except Exception as exc:
                    db.rollback()
                    logger.exception("Idempotent document wellbeing projection repair failed for assertion %s", accepted_assertion.id)
                    raise HTTPException(
                        status_code=503,
                        detail="The accepted document could not be fully restored to the care record. Retry the review.",
                    ) from exc
                if (
                    candidate.get("delta_reconciliation_status") != "completed"
                    or not candidate.get("delta_run_id")
                ):
                    try:
                        candidate["delta_run_id"] = _persist_document_delta_run(
                            db,
                            person_id=person_id,
                            caregiver_id=caregiver_id,
                            evidence_id=evidence_id,
                            source_text=analysis.source_text or "",
                            candidate=candidate,
                        )
                        candidate["delta_reconciliation_status"] = "completed"
                    except Exception:
                        db.rollback()
                        logger.exception(
                            "Retry of document Delta reconciliation failed for assertion %s",
                            accepted_assertion.id,
                        )
                        candidate["delta_reconciliation_status"] = "failed"
                        candidate.pop("delta_run_id", None)
                    replay_changed = True
                if candidate.get("longitudinal_retrieval_status") != "verified":
                    try:
                        projection = build_lcr_context(
                            db,
                            person_id,
                            caregiver_id=caregiver_id,
                            limit_per_source=50,
                            can_view_documents=True,
                        )
                        assertion_items = (
                            projection.get("sources", {}).get("assertions", {}).get("items", [])
                            if isinstance(projection.get("sources"), dict)
                            else []
                        )
                        assertion_retrieved = any(
                            isinstance(item, dict)
                            and str(item.get("id")) == str(accepted_assertion.id)
                            and assertion_is_current_for_intelligence(item)
                            for item in assertion_items
                        )
                        candidate["longitudinal_retrieval_status"] = (
                            "verified"
                            if assertion_retrieved and not projection.get("missing_required_sources")
                            else "unavailable"
                        )
                    except Exception:
                        logger.exception(
                            "Retry of document LCR retrieval verification failed for assertion %s",
                            accepted_assertion.id,
                        )
                        candidate["longitudinal_retrieval_status"] = "unavailable"
                    replay_changed = True
            if replay_changed:
                replay_metadata = copy.deepcopy(metadata)
                replay_metadata["document_intelligence"]["observations"][payload.candidate_index] = candidate
                analysis.candidates = replay_metadata
                analysis.execution_status = {
                    **(analysis.execution_status or {}),
                    "delta_reconciliation": candidate.get("delta_reconciliation_status", "not_verified"),
                    "delta_run_id": candidate.get("delta_run_id"),
                    "longitudinal_retrieval": candidate.get("longitudinal_retrieval_status", "not_verified"),
                }
                db.add(analysis)
                db.commit()
                db.refresh(analysis)
            return {
                "analysis_id": analysis_id,
                "candidate": candidate,
                "review_decision": prior,
                "source_record_ref": (
                    {"record_type": "care_assertion", "record_id": accepted_assertion.id}
                    if active_assertion else None
                ),
                "written_to_lcr": bool(active_assertion),
                "longitudinal_retrieval_status": (
                    candidate.get("longitudinal_retrieval_status", "not_verified")
                    if active_assertion else "not_applicable"
                ),
                "delta_reconciliation_status": (
                    candidate.get("delta_reconciliation_status", "not_verified")
                    if active_assertion else "not_applicable"
                ),
                "delta_run_id": candidate.get("delta_run_id") if active_assertion else None,
                "review_required": False,
                "idempotent_replay": True,
            }
        raise HTTPException(status_code=409, detail="This candidate already has a final caregiver decision")
    if status == "corrected_pending_approval" and payload.decision == "correct":
        requested_subject = (
            payload.corrected_subject if payload.corrected_subject is not None
            else candidate.get("subject", "")
        ).strip()
        requested_observation = (
            payload.corrected_observation if payload.corrected_observation is not None
            else candidate.get("observation", "")
        ).strip()
        if (
            requested_subject == candidate.get("subject")
            and requested_observation == candidate.get("observation")
        ):
            prior_event = db.query(DocumentReviewEvent).filter(
                DocumentReviewEvent.analysis_id == analysis_id,
                DocumentReviewEvent.candidate_index == payload.candidate_index,
            ).order_by(DocumentReviewEvent.decision_version.desc()).first()
            return {
                "analysis_id": analysis_id,
                "candidate": candidate,
                "review_decision": "correct",
                "review_event_id": prior_event.id if prior_event else None,
                "source_record_ref": None,
                "written_to_lcr": False,
                "review_required": True,
                "idempotent_replay": True,
            }
    if candidate.get("review_status") != payload.expected_review_status:
        raise HTTPException(
            status_code=409,
            detail="This document suggestion changed after it was displayed. Refresh the document review before deciding.",
        )
    if payload.decision == "resume":
        if status != "deferred_by_caregiver":
            raise HTTPException(status_code=409, detail="Only a deferred document detail can be returned to review.")
    elif status not in {"pending_review", "corrected_pending_approval"}:
        raise HTTPException(status_code=409, detail="This candidate is not awaiting caregiver review")

    original = copy.deepcopy(candidate)
    if payload.decision == "clarify":
        prior_clarification = db.query(DocumentReviewEvent).filter(
            DocumentReviewEvent.analysis_id == analysis_id,
            DocumentReviewEvent.candidate_index == payload.candidate_index,
            DocumentReviewEvent.decision == "clarify",
        ).order_by(DocumentReviewEvent.decision_version.desc()).first()
        prior_question_id = candidate.get("clarification_question_id")
        if (
            prior_clarification is not None
            and prior_clarification.rationale == (payload.rationale or "").strip()
            and prior_question_id
        ):
            return {
                "analysis_id": analysis_id,
                "candidate": candidate,
                "review_decision": "clarify",
                "review_event_id": prior_clarification.id,
                "clarification_question_id": prior_question_id,
                "source_record_ref": None,
                "written_to_lcr": False,
                "review_required": True,
                "idempotent_replay": True,
            }
    if payload.decision in {"clarify", "defer", "resume"}:
        now = datetime.now(timezone.utc)
        if payload.decision == "clarify":
            question_text = (payload.rationale or "").strip()
            if len(question_text) < 3:
                raise HTTPException(status_code=422, detail="Write the clarification question before sending it.")
            question = OpenQuestion(
                person_id=person_id,
                question=question_text,
                subject_type="document_candidate",
                subject_id=f"{analysis_id}:{payload.candidate_index}",
                intended_answerer_role="caregiver_or_professional",
                intended_answerer_label="An authorised caregiver or relevant care professional",
                necessity="not_assessed",
                necessity_rationale="A caregiver requested clarification of an extracted document detail. This question does not accept the extracted statement.",
                status="open",
                priority=Priority.INFORMATIONAL,
                evidence_ids=[evidence_id],
                context=[{
                    "kind": "document_candidate_clarification",
                    "analysis_id": analysis_id,
                    "candidate_index": payload.candidate_index,
                    "source_quote": candidate.get("source_quote"),
                    "subject": candidate.get("subject"),
                    "document_page": resolved_source_page,
                }],
                created_by_caregiver_id=caregiver_id,
            )
            db.add(question)
            db.flush()
            candidate["clarification_question_id"] = str(question.id)
            candidate["clarification_requested_at"] = now.isoformat()
        elif payload.decision == "defer":
            defer_until = payload.defer_until
            if defer_until is None or defer_until.tzinfo is None or defer_until.utcoffset() is None:
                raise HTTPException(status_code=422, detail="A timezone-aware review date is required when deferring a document detail.")
            defer_until = defer_until.astimezone(timezone.utc)
            if defer_until <= now or defer_until > now.replace(microsecond=0) + timedelta(days=30):
                raise HTTPException(status_code=422, detail="Choose a review date within the next 30 days.")
            candidate["deferred_from_review_status"] = status
            candidate["review_status"] = "deferred_by_caregiver"
            candidate["deferred_until"] = defer_until.isoformat()
            candidate["defer_reason"] = (payload.rationale or "").strip() or None
        else:
            prior_review_status = candidate.get("deferred_from_review_status")
            candidate["review_status"] = (
                prior_review_status
                if prior_review_status in {"pending_review", "corrected_pending_approval"}
                else "pending_review"
            )
            candidate.pop("deferred_from_review_status", None)
            candidate.pop("deferred_until", None)
            candidate.pop("defer_reason", None)
        reviewed_at = now.isoformat()
        candidate["reviewed_at"] = reviewed_at
        candidate["reviewed_by_caregiver_id"] = caregiver_id
        candidate["review_decision"] = payload.decision
        history = list(analysis.review_history or [])
        history.append({
            "candidate_index": payload.candidate_index,
            "decision": payload.decision,
            "reviewed_at": reviewed_at,
            "reviewed_by_caregiver_id": caregiver_id,
            "before": original,
            "after": dict(candidate),
            "source_evidence_id": evidence_id,
        })
        decision_version = db.query(DocumentReviewEvent).filter(
            DocumentReviewEvent.analysis_id == analysis_id,
            DocumentReviewEvent.candidate_index == payload.candidate_index,
        ).count() + 1
        review_event = DocumentReviewEvent(
            analysis_id=analysis_id,
            person_id=person_id,
            caregiver_id=caregiver_id,
            source_evidence_id=evidence_id,
            candidate_index=payload.candidate_index,
            decision_version=decision_version,
            decision=payload.decision,
            rationale=payload.rationale,
            before_state=original,
            after_state=dict(candidate),
            resulting_assertion_id=None,
        )
        db.add(review_event)
        analysis.candidates = updated
        analysis.review_history = history
        db.add(analysis)
        db.commit()
        return {
            "analysis_id": analysis_id,
            "candidate": candidate,
            "review_decision": payload.decision,
            "review_event_id": review_event.id,
            "clarification_question_id": candidate.get("clarification_question_id"),
            "source_record_ref": None,
            "written_to_lcr": False,
            "review_required": payload.decision != "defer",
            "idempotent_replay": False,
        }
    assertion_id = None
    follow_up_id = None
    document_observed_at = None
    if payload.decision == "reject":
        candidate["review_status"] = "rejected_by_caregiver"
    elif payload.decision == "correct":
        subject = (payload.corrected_subject if payload.corrected_subject is not None else candidate.get("subject", "")).strip()
        observation = (payload.corrected_observation if payload.corrected_observation is not None else candidate.get("observation", "")).strip()
        if not subject or not observation:
            raise HTTPException(status_code=422, detail="A subject and corrected observation are required")
        quote = candidate.get("source_quote")
        if (
            not isinstance(quote, str)
            or not quote
            or quote not in (analysis.source_text or "")
            or observation != quote
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    "A document-derived correction must preserve the complete source quotation, including negation, "
                    "time qualifiers, conditions and attribution. Record new caregiver-provided information as a separate care update."
                ),
            )
        candidate["subject"] = subject[:120]
        candidate["observation"] = observation[:500]
        candidate["field_type"] = classify_field(subject, observation, str(candidate.get("source_quote") or ""))
        canonical = candidate.get("canonical_candidate")
        if isinstance(canonical, dict):
            canonical["field_type"] = candidate["field_type"]
            canonical["extracted_value"] = observation[:500]
            canonical["review_status"] = "Corrected"
            if candidate["field_type"] == "medication":
                details = medication_details_for_candidate(
                    str(candidate.get("subject") or ""),
                    observation,
                )
                canonical["medication_details"] = {
                    "strength": details["strength"],
                    "dosage_instructions": details["dosage_instructions"],
                }
            else:
                canonical["medication_details"] = None
            canonical["warnings"] = candidate_warnings(
                candidate["field_type"],
                observation,
                str(candidate.get("source_quote") or ""),
                str(candidate.get("subject") or ""),
            )
            # Corrections are accepted only when the caregiver's wording
            # exactly matches the preserved source quotation. The mandatory
            # review already occurred, so do not add a contradictory warning
            # that says this same wording still needs source verification.
            candidate["warnings"] = canonical["warnings"]
        candidate["review_status"] = "corrected_pending_approval"
    else:
        quote = candidate.get("source_quote")
        if not isinstance(quote, str) or not quote or quote not in (analysis.source_text or ""):
            raise HTTPException(status_code=409, detail="The candidate quotation is not present in the preserved extraction")
        canonical = candidate.get("canonical_candidate")
        canonical = canonical if isinstance(canonical, dict) else {}
        span_start = canonical.get("source_span_start")
        span_end = canonical.get("source_span_end")
        source_text = analysis.source_text or ""
        if (
            not isinstance(span_start, int)
            or not isinstance(span_end, int)
            or span_start < 0
            or span_end <= span_start
            or span_end > len(source_text)
            or source_text[span_start:span_end] != quote
            or canonical.get("source_excerpt") != quote
        ):
            raise HTTPException(
                status_code=409,
                detail="The candidate does not have a unique, verifiable source span; no LCR assertion was created",
            )
        subject = str(candidate.get("subject") or "").strip()
        observation = str(candidate.get("observation") or "").strip()
        if not subject or not observation:
            raise HTTPException(status_code=422, detail="The candidate is incomplete and cannot be accepted")
        if status != "corrected_pending_approval" and observation not in quote:
            raise HTTPException(
                status_code=409,
                detail="The extracted observation is not supported by its preserved source passage; no LCR assertion was created",
            )
        if not subject or not observation:
            raise HTTPException(status_code=422, detail="The candidate is incomplete and cannot be accepted")
        document_field = _document_assertion_field(candidate)
        asserted_value = _document_asserted_value(candidate, subject, observation)
        assertion_subject_type = "person"
        assertion_subject_id = person_id
        assertion_kind = "document_reviewed_observation"
        assertion_epistemic_state = "reported"
        review_after_days = 30
        document_observed_at = _explicit_document_event_datetime(candidate, quote)
        matched_medication_id = candidate.get("matched_lcr_medication_id")
        if candidate.get("field_type") == "medication" and matched_medication_id:
            source_instruction = quote.casefold()
            medication_status = None
            if re.search(r"\b(discontinued|discontinue)\b", source_instruction):
                medication_status = "discontinued"
            elif re.search(r"\b(stopped|stop)\b", source_instruction):
                medication_status = "stopped"
            elif re.search(r"\b(held|hold)\b", source_instruction):
                medication_status = "held"
            if medication_status:
                document_field = "medication_status"
                asserted_value = medication_status
                assertion_subject_type = "medication"
                assertion_subject_id = str(matched_medication_id)
                assertion_kind = "current_state"
                assertion_epistemic_state = "reported"
                candidate_review_days = candidate.get("matched_lcr_medication_review_after_days")
                review_after_days = candidate_review_days if isinstance(candidate_review_days, int) and candidate_review_days > 0 else None
        if candidate.get("field_type") != "medication" and document_observed_at is not None:
            # Only a source-quoted ISO event date earns a time-bound assertion.
            # Document dates and model-normalized dates remain historical text only.
            assertion_kind = "time_bound_observation"
        duplicate_of_evidence_id = _duplicate_of(evidence)
        duplicate_label = " · duplicate copy; not independent corroboration" if duplicate_of_evidence_id else ""
        page_label = str(candidate.get("page_number") or "unresolved")
        source_prefix = "Caregiver-reviewed document (not independently verified): "
        source_suffix = f" · page {page_label}{duplicate_label}"
        filename = str(metadata.get("filename") or "Uploaded document")
        source_label = source_prefix + filename[:max(0, 160 - len(source_prefix) - len(source_suffix))] + source_suffix
        # Keep only structured qualifiers and source coordinates here. The exact
        # quotation remains in CareAssertion.source_text; duplicating it in JSON
        # would complicate privacy erasure and create unnecessary copies of care data.
        source_context_candidate = {
            key: canonical.get(key)
            for key in (
                "candidate_id", "page_number", "source_span_start", "source_span_end",
                "source_span_unit", "field_type", "event_date", "recorded_date",
                "extracted_at", "source_attribution", "negation_status", "modality",
                "conditionality", "temporal_context", "statement_kind", "warnings",
            )
            if key in canonical
        }
        if document_observed_at is not None:
            source_context_candidate["event_date_precision"] = "day"
        # Recover an assertion if a prior request committed the assertion but
        # failed before the candidate review state was committed.
        assertion_row = _existing_assertion_for_exact_document_duplicate(
            db,
            person_id=person_id,
            caregiver_id=caregiver_id,
            evidence_id=evidence_id,
            upload=upload,
            field=document_field,
            source_quote=quote,
            asserted_value=asserted_value,
            subject_type=assertion_subject_type,
            subject_id=assertion_subject_id,
            assertion_kind=assertion_kind,
        )
        cuaf_document_payload = {
            "analysis_id": analysis_id,
            "subject_id": str(assertion_subject_id),
            "subject_type": str(assertion_subject_type),
            "field": document_field,
            "assertion_kind": assertion_kind,
            "asserted_value": asserted_value,
            "source_evidence_id": evidence_id,
            "candidate_index": payload.candidate_index,
            "candidate_id": payload.expected_candidate_id,
            "source_quote_sha256": hashlib.sha256(quote.encode("utf-8")).hexdigest(),
            "asserted_value_sha256": hashlib.sha256(asserted_value.encode("utf-8")).hexdigest(),
            "subject": subject,
        }
        cuaf_document_idempotency = (
            "document-candidate-accept:" + str(analysis_id) + ":"
            + str(payload.candidate_index) + ":"
            + hashlib.sha256(asserted_value.encode("utf-8")).hexdigest()[:16]
        )
        cuaf_document_governance = record_caregiver_authored_operation(
            db, person_id=person_id, caregiver_id=caregiver_id,
            channel="documents", intent="approve_document_candidate_for_lcr",
            operation="document.candidate.accept",
            source_text="Caregiver reviewed the extracted document passage and explicitly approved this proposed care-record detail.",
            payload=cuaf_document_payload,
            idempotency_key=cuaf_document_idempotency,
            context_status="retrieved_partial", execute_now=False,
        )
        # Use ORM writes on this path so the CareStateRevision listener and
        # the document review event share the same database transaction. The
        # generic care-continuity helper commits independently in other routes;
        # document review must not expose an assertion without its audit event.
        if assertion_row is None:
            assertion_row = create_assertion(
                db,
                CareAssertionCreate(
                    person_id=person_id,
                    subject_type=assertion_subject_type,
                    subject_id=assertion_subject_id,
                    field=document_field,
                    assertion_kind=assertion_kind,
                    asserted_value=asserted_value,
                    source_label=source_label,
                    source_text=quote,
                    evidence_ids=[evidence_id],
                    # A document candidate accepted by the caregiver remains
                    # a reported source, not a clinically verified instruction.
                    # For a matched medication status conflict, retain the
                    # existing medication's review window and subject identity.
                    review_after_days=review_after_days,
                    epistemic_state=assertion_epistemic_state,
                    event_time_text=candidate.get("event_date") or None,
                    observed_at=document_observed_at,
                    created_by_caregiver_id=caregiver_id,
                    updated_by_caregiver_id=caregiver_id,
                ),
                commit=False,
                source_context={
                    "kind": "caregiver_reviewed_document_candidate",
                    "authority": "caregiver_reviewed_report_not_independently_verified",
                    "review_status": "accepted_by_caregiver",
                    "document_candidate": source_context_candidate,
                },
                assertion_status="reported" if assertion_subject_type == "medication" and document_field == "medication_status" else "accepted",
            )
            db.flush()
        else:
            assertion_row = db.query(CareAssertion).filter(
                CareAssertion.id == assertion_row.id,
                CareAssertion.person_id == person_id,
            ).with_for_update().first()
            if assertion_row is None:
                raise HTTPException(status_code=404, detail="Source-linked assertion not found in this care record")

        assertion_id = str(assertion_row.id)
        # Flush the assertion and its state revision in the same transaction as
        # the append-only review event below. No intermediate commit is allowed.
        db.flush()
        expected_assertion_status = "reported" if assertion_subject_type == "medication" and document_field == "medication_status" else "accepted"
        if assertion_row.assertion_status != expected_assertion_status:
            raise HTTPException(status_code=503, detail="The caregiver review was not applied to the Living Care Record")
        try:
            wellbeing_observation_id = persist_document_wellbeing_observation(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                evidence_id=evidence_id,
                source_text=analysis.source_text or "",
                candidate=candidate,
                reported_at=datetime.now(timezone.utc),
                occurred_at=document_observed_at,
                duplicate_source=bool(_duplicate_of(evidence)),
            )
            if wellbeing_observation_id:
                candidate["accepted_wellbeing_observation_id"] = wellbeing_observation_id
            follow_up_id = _persist_document_follow_up(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                evidence_id=evidence_id,
                analysis_id=analysis_id,
                upload=upload,
                candidate=candidate,
                subject=subject,
                observation=observation,
                quote=quote,
            )
        except Exception as exc:
            db.rollback()
            logger.exception("Accepted document follow-up could not be persisted atomically")
            raise HTTPException(
                status_code=503,
                detail="The document review and its follow-up were not saved. Please retry the review.",
            ) from exc
        if follow_up_id:
            candidate["accepted_follow_up_id"] = follow_up_id
        candidate["review_status"] = "accepted_by_caregiver"
        candidate["accepted_assertion_id"] = assertion_id
        candidate["accepted_assertion_status"] = assertion_row.assertion_status
        candidate["accepted_at"] = datetime.now(timezone.utc).isoformat()

    canonical = candidate.get("canonical_candidate")
    if isinstance(canonical, dict):
        canonical["review_status"] = {
            "accept": "Accepted",
            "correct": "Corrected",
            "reject": "Rejected",
        }[payload.decision]
        canonical["extracted_value"] = candidate.get("observation") or None

    reviewed_at = datetime.now(timezone.utc).isoformat()
    candidate["reviewed_at"] = reviewed_at
    candidate["reviewed_by_caregiver_id"] = caregiver_id
    candidate["review_decision"] = payload.decision
    history = list(analysis.review_history or [])
    history.append({
        "candidate_index": payload.candidate_index,
        "decision": payload.decision,
        "reviewed_at": reviewed_at,
        "reviewed_by_caregiver_id": caregiver_id,
        "before": original,
        "after": dict(candidate),
        "source_evidence_id": evidence_id,
    })
    # The append-only event table is the audit source of truth. The JSON
    # history remains a compatibility projection for older clients only.
    decision_version = db.query(DocumentReviewEvent).filter(
        DocumentReviewEvent.analysis_id == analysis_id,
        DocumentReviewEvent.candidate_index == payload.candidate_index,
    ).count() + 1
    db.add(DocumentReviewEvent(
        analysis_id=analysis_id,
        person_id=person_id,
        caregiver_id=caregiver_id,
        source_evidence_id=evidence_id,
        candidate_index=payload.candidate_index,
        decision_version=decision_version,
        decision=payload.decision,
        rationale=payload.rationale,
        before_state=original,
        after_state=dict(candidate),
        resulting_assertion_id=assertion_id,
    ))
    analysis.candidates = updated
    analysis.review_history = history
    db.add(analysis)
    change_intelligence_status = "not_required"
    execution = None
    if payload.decision == "accept":
        try:
            # A byte-identical duplicate upload can be reviewed against an
            # assertion already anchored to the original evidence row. Keep
            # the duplicate's ID in DocumentReviewEvent provenance, but pass
            # only an evidence ID that is actually present in the canonical
            # assertion lineage to reconciliation.
            assertion_evidence_ids = [
                str(value) for value in (assertion_row.evidence_ids or [])
            ] if assertion_row is not None else []
            reconciliation_evidence_id = (
                evidence_id
                if evidence_id in assertion_evidence_ids
                else (assertion_evidence_ids[0] if assertion_evidence_ids else None)
            )
            execution = execute_care_continuity_reconciliation(
                db,
                person_id,
                workflow="document_candidate_review",
                # Preserve the original uploader as evidence author when a
                # different authorized caregiver reviews a shared document.
                # The route separately enforces the reviewer's permission.
                source_caregiver_id=(
                    str(evidence.uploaded_by_caregiver_id)
                    if evidence.uploaded_by_caregiver_id else None
                ),
                source_evidence_id=reconciliation_evidence_id,
                source_assertion_id=assertion_id,
            )
            change_intelligence_status = (
                "degraded" if execution.get("lifecycle_status") == "degraded_in_caller_transaction"
                else "available"
            )
        except Exception as exc:
            db.rollback()
            logger.exception(
                "Shared care-continuity execution failed after document assertion review %s",
                assertion_id,
            )
            raise HTTPException(
                status_code=503,
                detail="Care-continuity reconciliation failed; the review was not committed. Retry the review.",
            ) from exc

    # Persist the assertion, append-only review event, candidate state and
    # reconciliation in one transaction for accepted document candidates.
    if payload.decision == "accept" and assertion_id:
        db.flush()
        persisted_assertion = db.query(CareAssertion.id).filter(
            CareAssertion.id == assertion_id,
            CareAssertion.person_id == person_id,
        ).first()
        if persisted_assertion is None:
            logger.error(
                "Accepted document assertion missing after reconciliation: assertion_id=%s person_id=%s "
                "object_person_id=%s object_status=%s same_person_assertions=%s transaction_active=%s",
                assertion_id,
                person_id,
                getattr(assertion_row, "person_id", None),
                getattr(assertion_row, "assertion_status", None),
                [
                    {
                        "id": row.id,
                        "kind": row.assertion_kind,
                        "status": row.assertion_status,
                        "evidence_ids": row.evidence_ids,
                    }
                    for row in db.query(CareAssertion).filter(CareAssertion.person_id == person_id).all()
                ],
                db.in_transaction(),
            )
            db.rollback()
            raise HTTPException(
                status_code=503,
                detail="The accepted document assertion was not retained by reconciliation. Retry the review.",
            )
        governed_document_acceptance = record_caregiver_authored_operation(
            db, person_id=person_id, caregiver_id=caregiver_id,
            channel="documents", intent="approve_document_candidate_for_lcr",
            operation="document.candidate.accept",
            source_text="Caregiver reviewed the extracted document passage and explicitly approved this proposed care-record detail.",
            payload=cuaf_document_payload,
            idempotency_key=cuaf_document_idempotency,
            result={"assertion_id": assertion_id, "source_evidence_id": evidence_id},
            context_status="retrieved_partial", execute_now=True,
        )
        if not governed_document_acceptance.get("execution") or governed_document_acceptance["execution"].status != "verified":
            raise HTTPException(status_code=503, detail="CUAF could not verify the approved document assertion.")
    if payload.decision in {"accept", "correct"}:
        db.add(CuafAuditEvent(
            person_id=person_id, caregiver_id=caregiver_id,
            event_type="documents.candidate_understanding",
            outcome="confirmed",
            policy_version=CUAF_POLICY_VERSION,
            details={
                "analysis_id": analysis_id,
                "source_evidence_id": evidence_id,
                "candidate_index": payload.candidate_index,
                "candidate_id": payload.expected_candidate_id,
                "source_quote_sha256": hashlib.sha256(str(candidate.get("source_quote") or "").encode("utf-8")).hexdigest(),
            },
        ))
    db.add(CuafAuditEvent(
        person_id=person_id, caregiver_id=caregiver_id,
        event_type="documents.candidate_review",
        outcome="accepted" if payload.decision == "accept" else str(payload.decision),
        policy_version=CUAF_POLICY_VERSION,
        details={
            "analysis_id": analysis_id,
            "source_evidence_id": evidence_id,
            "candidate_index": payload.candidate_index,
            "assertion_id": assertion_id,
            "written_to_lcr": bool(assertion_id),
            "authorization_basis": "explicit_caregiver_candidate_review",
        },
    ))
    db.commit()
    longitudinal_retrieval_status = "not_applicable"
    delta_reconciliation_status = "not_applicable"
    delta_run_id = None
    if execution is not None and assertion_id:
        execution["stages"]["transaction"] = "committed"
        if execution.get("lifecycle_status") == "completed_in_caller_transaction":
            execution["stages"]["reconciliation"] = "committed"
        try:
            # The shared reconciliation above updates the source-backed Change
            # records. Persist the corresponding Delta Engine run as well so the
            # document change is available in the same longitudinal history used
            # by Daily Care. This is deterministic reconciliation, not another
            # model extraction pass.
            delta_run_id = _persist_document_delta_run(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                evidence_id=evidence_id,
                source_text=analysis.source_text or quote,
                candidate=candidate,
            )
            delta_reconciliation_status = "completed"
        except Exception:
            db.rollback()
            logger.exception(
                "Accepted document assertion could not be persisted in the Delta Engine: %s",
                assertion_id,
            )
            delta_reconciliation_status = "failed"
        execution["stages"]["delta_reconciliation"] = delta_reconciliation_status
        execution["delta_run_id"] = delta_run_id
        candidate["delta_reconciliation_status"] = delta_reconciliation_status
        candidate["delta_run_id"] = delta_run_id
        try:
            # Verify the accepted assertion through the same bounded retrieval
            # service consumed by the caregiver's Care Record and Companion.
            # A committed ORM row alone is not proof that it is retrievable.
            projection = build_lcr_context(
                db,
                person_id,
                caregiver_id=caregiver_id,
                limit_per_source=50,
                can_view_documents=True,
            )
            assertion_items = (
                projection.get("sources", {}).get("assertions", {}).get("items", [])
                if isinstance(projection.get("sources"), dict)
                else []
            )
            assertion_retrieved = any(
                isinstance(item, dict)
                and str(item.get("id")) == str(assertion_id)
                and assertion_is_current_for_intelligence(item)
                for item in assertion_items
            )
            longitudinal_retrieval_status = (
                "verified"
                if assertion_retrieved and not projection.get("missing_required_sources")
                else "unavailable"
            )
        except Exception:
            logger.exception(
                "Accepted document assertion could not be verified through LCR retrieval: %s",
                assertion_id,
            )
            longitudinal_retrieval_status = "unavailable"
        execution["stages"]["longitudinal_retrieval"] = longitudinal_retrieval_status
        candidate["longitudinal_retrieval_status"] = longitudinal_retrieval_status
        analysis.candidates = updated
        analysis.execution_status = {
            **(analysis.execution_status or {}),
            **execution["stages"],
            "delta_run_id": delta_run_id,
        }
        db.add(analysis)
        db.commit()
    db.refresh(analysis)
    return {
        "analysis_id": analysis_id,
        "candidate": candidate,
        "review_decision": payload.decision,
        "source_evidence_id": evidence_id,
        "source_record_ref": {"record_type": "care_assertion", "record_id": assertion_id} if assertion_id else None,
        "written_to_lcr": bool(assertion_id),
        "longitudinal_retrieval_status": longitudinal_retrieval_status,
        "delta_reconciliation_status": delta_reconciliation_status,
        "delta_run_id": delta_run_id,
        "assertion_status": assertion_row.assertion_status if assertion_id and assertion_row else None,
        "follow_up_record_ref": {"record_type": "open_loop", "record_id": follow_up_id} if follow_up_id else None,
        "review_required": payload.decision == "correct",
        "change_intelligence_status": change_intelligence_status,
        "care_continuity_execution": execution,
    }
