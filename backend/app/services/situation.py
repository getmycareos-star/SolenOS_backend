from datetime import datetime, timezone
import hashlib
from typing import List, Optional
import json
import re
from sqlalchemy.orm import Session
from app.models.care import Caregiver, Person, Evidence, CareEvent
from app.models.care_continuity import EvidenceObservation
from app.models.change import Situation as CareSituationModel
from app.core.change_enums import SituationState
from app.schemas.situation import SituationInput, SituationResponse, SituationEvent, SituationDocument
from app.services.change_detection import detect_event_changes
from app.services.care_continuity_execution import execute_care_continuity_reconciliation
from app.services.situation_formation import detect_situations
from app.services.temporal import parse_occurred_at
from zoneinfo import ZoneInfo


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _explicit_speaker_statements(source_text: str) -> list[dict]:
    """Extract only source-labelled statements with exact offsets; never infer speakers."""
    header = re.compile(
        r"(?m)^(?:(?P<header_time>\[\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})?)?\])\s*)?(?P<label>[A-Za-z][A-Za-z .'-]{0,40}|\[(?P<bracket_label>[^\]\r\n]{1,40})\]):[ \t]*"
    )
    matches = list(header.finditer(source_text))
    if not matches:
        return []
    statements = []
    for index, match in enumerate(matches):
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(source_text)
        while start < end and source_text[start].isspace():
            start += 1
        while end > start and source_text[end - 1].isspace():
            end -= 1
        passage = source_text[start:end]
        if not passage:
            continue
        if len(passage) > 8000:
            raise ValueError("A speaker-labelled statement exceeds the supported 8,000-character observation limit")
        header_time_text = match.group("header_time")
        occurred_at = None
        header_context = None
        if header_time_text:
            raw_header_time = header_time_text[1:-1].strip()
            # Only timezone-qualified ISO timestamps become machine times.
            # Date-only or timezone-free source text is retained verbatim as
            # context rather than silently assigned a timezone or clock time.
            if "T" in raw_header_time or " " in raw_header_time:
                try:
                    parsed_time = datetime.fromisoformat(raw_header_time.replace("Z", "+00:00"))
                    if parsed_time.tzinfo is not None:
                        occurred_at = parsed_time
                    else:
                        header_context = f"Source header time text (timezone unspecified): {raw_header_time}"
                except ValueError:
                    header_context = f"Source header time text (not normalized): {raw_header_time}"
            else:
                header_context = f"Source header date text (time/timezone unspecified): {raw_header_time}"
        statements.append({
            "speaker_label": (match.group("bracket_label") or match.group("label") or "").strip(),
            "source_passage": passage,
            "source_span_start": start,
            "source_span_end": end,
            "occurred_at": occurred_at,
            "header_context": header_context,
        })
    return statements


def process_situation_input(db: Session, payload: SituationInput) -> SituationResponse:
    caregiver = db.query(Caregiver).filter(Caregiver.id == payload.caregiver_id).first()
    if not caregiver:
        raise ValueError("Caregiver not found")

    person = db.query(Person).filter(Person.id == payload.person_id).first()
    if not person:
        raise ValueError("Person not found")

    # Defense in depth: a caregiver must be linked to the target care recipient.
    # Request middleware also binds IDs to the bearer session, but the service
    # must remain safe when called from another route or internal workflow.
    if caregiver.person_id != person.id:
        raise ValueError("Caregiver is not linked to this person")

    ingestion_key = (payload.ingestion_key or "").strip()
    ingestion_fingerprint = None
    if ingestion_key:
        # Fingerprint the complete capture intent, not just its text. A retry
        # with the same key but changed documents, category, time, or target
        # thread is a conflict and must never silently return another write.
        document_fingerprints = [
            {
                "id": document.id,
                "evidence_id": document.evidence_id,
                "name": document.name,
                "mime_type": document.mime_type,
                "extracted_text_sha256": hashlib.sha256(
                    (document.extracted_text or "").encode("utf-8")
                ).hexdigest(),
                "ocr_confidence": document.ocr_confidence,
                "extraction_source": document.extraction_source,
            }
            for document in (payload.documents or [])
        ]
        fingerprint_payload = {
            "raw_input": (payload.raw_input or "").strip(),
            "documents": document_fingerprints,
            "capture_category": payload.capture_category,
            "timestamp": payload.timestamp,
            "target_situation_id": payload.target_situation_id,
            "provenance": (
                payload.provenance.model_dump(mode="json")
                if payload.provenance is not None
                else None
            ),
        }
        ingestion_fingerprint = hashlib.sha256(
            json.dumps(
                fingerprint_payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()

        # Serialize concurrent retries for this person/key before checking the
        # unique evidence key. The lock is transaction-scoped and only needed
        # on PostgreSQL; SQLite test/dev remains compatible.
        if db.get_bind().dialect.name == "postgresql":
            from sqlalchemy import text
            lock_key = int.from_bytes(
                hashlib.sha256(
                    f"situation-ingestion:{person.id}:{ingestion_key}".encode("utf-8")
                ).digest()[:8],
                byteorder="big",
                signed=True,
            )
            db.execute(
                text("SELECT pg_advisory_xact_lock(:lock_key)"),
                {"lock_key": lock_key},
            )

        prior_event = (
            db.query(CareEvent)
            .filter(
                CareEvent.person_id == person.id,
                CareEvent.ingestion_key == ingestion_key,
            )
            .first()
        )
        if prior_event is not None:
            if (
                prior_event.created_by_caregiver_id != caregiver.id
                or prior_event.ingestion_request_sha256 != ingestion_fingerprint
            ):
                raise ValueError(
                    "This care update retry key was already used for different content or ownership."
                )
            prior_evidence_ids = prior_event.evidence_ids or []
            return SituationResponse(
                ok=True,
                situation_id=prior_event.situation_id or prior_event.id,
                care_key=payload.client_care_key or caregiver.id,
                person_id=person.id,
                evidence_id=prior_evidence_ids[0] if prior_evidence_ids else None,
                care_event_id=prior_event.id,
                message="This care update was already saved. No duplicate was created.",
                events=[
                    SituationEvent(
                        id=prior_event.id,
                        event_type=prior_event.event_type,
                        title=prior_event.title,
                        description=prior_event.description,
                        occurred_at=prior_event.occurred_at,
                        occurred_at_precision=prior_event.occurred_at_precision,
                        time_provenance=prior_event.time_provenance,
                        evidence_ids=prior_evidence_ids,
                    )
                ],
                analysis_status="partial",
                analysis_warning=(
                    "The original save was found. Derived analysis was not rerun during this retry."
                ),
                idempotent_replay=True,
            )


    target_situation = None
    if payload.target_situation_id:
        # Explicit thread recovery is person-scoped and row-locked. Similarity
        # never chooses a target thread; a resolved thread cannot be reopened
        # by a capture request.
        target_situation = (
            db.query(CareSituationModel)
            .filter(
                CareSituationModel.id == payload.target_situation_id,
                CareSituationModel.person_id == payload.person_id,
                CareSituationModel.state == SituationState.ACTIVE,
            )
            .with_for_update()
            .first()
        )
        if target_situation is None:
            raise ValueError("The selected care situation is not an active thread in this care record")

    timestamp = payload.timestamp
    if payload.occurred_at_precision:
        occurred_at_precision = payload.occurred_at_precision
    elif timestamp and len(timestamp.strip()) == 10:
        occurred_at_precision = "date"
    elif timestamp:
        occurred_at_precision = "exact"
    else:
        occurred_at_precision = "unknown"
    if timestamp and len(timestamp.strip()) == 10 and occurred_at_precision != "date":
        raise ValueError("A date-only timestamp must use occurred_at_precision='date'.")
    if timestamp and occurred_at_precision in {"exact", "approximate"}:
        try:
            parsed_input = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            if parsed_input.tzinfo is None or parsed_input.utcoffset() is None:
                parsed_input = parsed_input.replace(tzinfo=ZoneInfo(caregiver.timezone or "UTC"))
            timestamp = parsed_input.isoformat()
        except (TypeError, ValueError, KeyError) as exc:
            raise ValueError("Invalid timestamp; provide a valid ISO-8601 timestamp.") from exc
    try:
        occurred_at = parse_occurred_at(timestamp, occurred_at_precision, caregiver.timezone or "UTC")
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    time_provenance = (
        "unknown" if occurred_at is None
        else "caregiver_reported_date" if occurred_at_precision == "date"
        else "caregiver_reported_approximate" if occurred_at_precision == "approximate"
        else "caregiver_reported_event_time"
    )

    evidence_ids: List[str] = []
    event_ids: List[str] = []

    def create_evidence(source_text: str, doc: Optional[SituationDocument] = None) -> Evidence:
        metadata = None
        if doc:
            # Preserve the extractor's actual provenance. Unknown confidence stays
            # unknown; upload time is not evidence of a document's effective date.
            metadata = {
                "document_id": doc.id,
                "document_name": doc.name,
                "mime_type": doc.mime_type,
                "extraction_source": doc.extraction_source,
                "ocr_confidence": doc.ocr_confidence,
                "document_time_status": "not_extracted",
                "captured_at": payload.provenance.captured_at if payload.provenance else None,
                "entry_method": payload.provenance.entry_method if payload.provenance else None,
            }
        evidence = Evidence(
            person_id=payload.person_id,
            type="note" if not doc else "document",
            source_text=source_text,
            original_file_path=doc.name if doc else None,
            extra_metadata=json.dumps(metadata) if metadata else None,
            time_provenance=time_provenance,
            occurred_at=occurred_at,
            occurred_at_precision=occurred_at_precision,
            occurred_at_timezone=caregiver.timezone,
            uploaded_by_caregiver_id=payload.caregiver_id,
            confidence=doc.ocr_confidence if doc else None,
            ingestion_key=ingestion_key or None,
            ingestion_request_sha256=ingestion_fingerprint if ingestion_key else None,
            evidence_status="reported",
            source_type=(
                "caregiver_observation"
                if not doc
                else "document_ocr"
                if doc.extraction_source == "ocr"
                else "document_text_extraction"
                if doc.extraction_source in ("text", "tika")
                else "document_extraction_method_unknown"
            ),
        )
        db.add(evidence)
        db.flush()
        evidence_ids.append(evidence.id)
        return evidence

    if payload.raw_input and payload.raw_input.strip():
        source_text = payload.raw_input.strip()
        source_evidence = create_evidence(source_text)
        # Preserve every explicitly labelled speaker statement as a separate
        # source-span-bound observation. The authenticated caregiver remains
        # the reporter; the text header remains the speaker label. Never map a
        # free-text label to a verified professional/caregiver identity.
        for statement in _explicit_speaker_statements(source_text):
            db.add(EvidenceObservation(
                person_id=payload.person_id,
                evidence_id=source_evidence.id,
                observation_kind="imported_information",
                epistemic_status="reported",
                subject_label=(person.name or "care recipient")[:160],
                attribute="reported_statement",
                value_text=statement["source_passage"],
                context=(
                    "Statement extracted from an explicitly speaker-labelled source thread. "
                    "Speaker label is source text, not verified identity."
                    + (f" {statement['header_context']}" if statement.get("header_context") else "")
                ),
                occurred_at=statement.get("occurred_at"),
                occurred_at_precision="exact" if statement.get("occurred_at") is not None else "unknown",
                occurred_at_timezone=(
                    str(statement.get("occurred_at").tzinfo)
                    if statement.get("occurred_at") is not None else caregiver.timezone
                ),
                reported_at=_utc_now(),
                observer_label=statement["speaker_label"],
                observer_caregiver_id=None,
                source_passage=statement["source_passage"],
                source_span_start=statement["source_span_start"],
                source_span_end=statement["source_span_end"],
                extraction_method="explicit_speaker_header_parser",
                extraction_version="speaker-header-v1",
                created_by_caregiver_id=payload.caregiver_id,
            ))

    if payload.documents:
        for doc in payload.documents:
            if doc.evidence_id:
                # Reuse the already-persisted original evidence instead of
                # duplicating it. Scope both person and uploader to the
                # authenticated care record; a client-supplied ID is not proof
                # of ownership.
                existing = (
                    db.query(Evidence)
                    .filter(
                        Evidence.id == doc.evidence_id,
                        Evidence.person_id == payload.person_id,
                        Evidence.uploaded_by_caregiver_id == payload.caregiver_id,
                    )
                    .first()
                )
                if existing is None:
                    raise ValueError("Attached evidence does not belong to this care record")
                if existing.id not in evidence_ids:
                    evidence_ids.append(existing.id)
                continue
            if doc.extracted_text and doc.extracted_text.strip():
                create_evidence(doc.extracted_text.strip(), doc)

    if not evidence_ids:
        raise ValueError("No valid evidence provided")

    care_event = CareEvent(
        person_id=payload.person_id,
        event_type="observation",
        status="recorded",
        occurred_at=occurred_at,
        occurred_at_precision=occurred_at_precision,
        occurred_at_timezone=caregiver.timezone,
        time_provenance=time_provenance,
        title=payload.raw_input.strip()[:200] if payload.raw_input and payload.raw_input.strip() else "Document observation",
        description=payload.raw_input.strip() if payload.raw_input and payload.raw_input.strip() else None,
        evidence_ids=evidence_ids,
        tags=[f"capture_category:{payload.capture_category}"] if payload.capture_category else [],
        created_by_caregiver_id=payload.caregiver_id,
        ingestion_key=ingestion_key or None,
        ingestion_request_sha256=ingestion_fingerprint if ingestion_key else None,
        situation_id=target_situation.id if target_situation is not None else None,
    )
    db.add(care_event)
    db.flush()
    event_ids.append(care_event.id)
    if target_situation is not None:
        # Append only this capture's evidence to the explicitly selected thread.
        # Do not merge another active situation or rewrite its prior signals.
        target_situation.signal_ids = list(dict.fromkeys([
            *(target_situation.signal_ids or []),
            *evidence_ids,
        ]))
        existing_start = target_situation.temporal_start
        existing_end = target_situation.temporal_end
        # SQLite and legacy rows may return naive datetimes even though new
        # captures are UTC-aware. Normalize the stored side before comparison.
        if existing_start is not None and existing_start.tzinfo is None:
            existing_start = existing_start.replace(tzinfo=timezone.utc)
        if existing_end is not None and existing_end.tzinfo is None:
            existing_end = existing_end.replace(tzinfo=timezone.utc)
        if occurred_at is not None:
            known_event_times = [value for value in (existing_start, existing_end, occurred_at) if value is not None]
            target_situation.temporal_start = min(known_event_times)
            target_situation.temporal_end = max(known_event_times)
    db.commit()

    changes: List = []
    situations: List = []
    attention_candidate = False
    follow_up_candidate = False
    what_changed = None
    sig_changes: List = []
    analysis_status = "complete"
    analysis_warning = None

    try:
        # Commit a durable pending marker after the source event/evidence have
        # been saved, but before derived reassessment starts. If this process
        # crashes or reconciliation fails, the explicit reassessment endpoint
        # can find and retry this exact source without asking the caregiver to
        # submit the same observation again.
        execute_care_continuity_reconciliation(
            db,
            payload.person_id,
            workflow="situation_capture_pending",
            source_caregiver_id=payload.caregiver_id,
            source_event_id=care_event.id,
            source_evidence_ids=evidence_ids,
            reference_time=occurred_at,
            stage_statuses={"reconciliation": "pending"},
        )
        db.commit()

        # Route the source write through the same lineage-checked execution
        # boundary used by Daily Care, document review, corrections, and action
        # updates. The completed receipt is committed with the derived pass.
        execute_care_continuity_reconciliation(
            db,
            payload.person_id,
            workflow="situation_capture",
            source_caregiver_id=payload.caregiver_id,
            source_event_id=care_event.id,
            source_evidence_ids=evidence_ids,
            reference_time=occurred_at,
        )
        changes = detect_event_changes(db, payload.person_id, care_event.event_type, None, occurred_at)
        if changes:
            sig_changes = [c for c in changes if c.significance_verdict and c.significance_verdict.value != "insufficient_evidence"]
            if sig_changes:
                attention_candidate = any(c.attention_candidate for c in sig_changes)
                follow_up_candidate = any(c.follow_up_candidate for c in sig_changes)
                parts = []
                for c in sig_changes:
                    if c.change_type:
                        parts.append(f"{c.change_type.value}: {c.subject_type}")
                if parts:
                    what_changed = "; ".join(parts)

        detected = (
            [] if target_situation is not None
            else detect_situations(db, payload.person_id, occurred_at)
        )
        if target_situation is not None:
            situations = [target_situation]
        elif detected:
            situations = detected
            active_situations = [s for s in detected if s.state.value == "active"]
            if active_situations:
                attention_candidate = attention_candidate or any(s.attention_candidate for s in active_situations)
                follow_up_candidate = follow_up_candidate or any(s.follow_up_candidate for s in active_situations)

        care_event.significance_verdict = sig_changes[0].significance_verdict.value if sig_changes else None
        care_event.attention_candidate = attention_candidate
        care_event.follow_up_candidate = follow_up_candidate
        care_event.confidence = sig_changes[0].confidence if sig_changes else None
        if situations and target_situation is None:
            care_event.situation_id = situations[0].id
        db.commit()
        db.refresh(care_event)
    except Exception:
        # The evidence and event were committed before optional derived analysis.
        # Do not pretend the analysis succeeded, and do not re-add/recommit the
        # already-persisted event as if this were a fresh capture.
        db.rollback()
        analysis_status = "partial"
        analysis_warning = (
            "Care input was saved, but change and situation analysis could not "
            "be completed. The recorded evidence remains available."
        )
        changes = []
        sig_changes = []
        situations = []
        attention_candidate = False
        follow_up_candidate = False
        what_changed = None

    events = [
        SituationEvent(
            id=e.id,
            event_type=e.event_type,
            title=e.title,
            description=e.description,
            occurred_at=e.occurred_at,
            occurred_at_precision=e.occurred_at_precision,
            time_provenance=e.time_provenance,
            evidence_ids=e.evidence_ids or [],
        )
        for e in db.query(CareEvent).filter(CareEvent.id.in_(event_ids)).all()
    ]

    situation_responses = []
    for s in situations:
        situation_responses.append({
            "id": s.id,
            "title": s.title,
            "description": s.description,
            "situation_type": s.situation_type.value if s.situation_type else None,
            "state": s.state.value if s.state else None,
            "confidence": s.confidence,
            "attention_candidate": s.attention_candidate,
            "follow_up_candidate": s.follow_up_candidate,
        })

    return SituationResponse(
        ok=True,
        situation_id=care_event.situation_id or care_event.id,
        care_key=payload.client_care_key or payload.caregiver_id,
        person_id=payload.person_id,
        evidence_id=evidence_ids[0],
        care_event_id=care_event.id,
        message=(
            "Care input recorded successfully."
            if analysis_status == "complete"
            else "Care input recorded; analysis is incomplete."
        ),
        events=events,
        situations=situation_responses or None,
        attention_candidate=attention_candidate,
        follow_up_candidate=follow_up_candidate,
        what_changed=what_changed,
        analysis_status=analysis_status,
        analysis_warning=analysis_warning,
    )
