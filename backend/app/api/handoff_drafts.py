"""Read-only, session-scoped care handoff draft orchestration.

This endpoint only reads a fixed allowlist of persisted care-continuity tables.
It does not create a handoff, attach a summary, or mutate the Living Care Record.
"""
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal
import uuid
import hashlib
import json
import logging
from time import monotonic

from fastapi import APIRouter, Depends, HTTPException, Request, Query
from pydantic import BaseModel, Field
from sqlalchemy import MetaData, Table, inspect, select, func, or_, and_, false, text as sql_text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.care_delta import _scoped_identity
from app.api.document_intelligence import (
    _is_paginated_pdf,
    _persisted_unprocessed_pages,
    _unreadable_page_numbers,
    _verified_pdf_page_count,
)
from app.core.database import get_db
from app.services.caregiver_permissions import require_caregiver_permission
from app.services.document_binary_storage import read_document_binary
from app.models.privacy_delivery import AuditLogEvent, HandoffDraft, HandoffDraftRevision
from app.models.care import Evidence, CareEvent, Caregiver, Correction
from app.models.cuaf import CuafAuditEvent
from app.models.time_location import Appointment
from app.models.capture_analysis import CaptureAnalysis
from app.models.collaboration import EvidenceUpload
from app.models.caregiver_adaptation import CaregiverAdaptationProfile
from app.models.care_continuity import EvidenceSourceRelationship, CareAssertion, EvidenceObservation, CareRecordRelationship
from app.services.cuaf import CUAF_POLICY_VERSION, record_caregiver_authored_operation
from app.services.care_continuity_execution import (
    execute_care_continuity_reconciliation,
    record_care_dependency_reassessment_review,
    has_unresolved_care_dependency_reassessment,
    unresolved_care_dependency_ids,
    care_dependency_review_st
…[1 chars truncated — re-run with head/grep/tail for full output]…
()[:8],
            byteorder="big", signed=True,
        )
        db.execute(sql_text("SELECT pg_advisory_xact_lock(:lock_key)"), {"lock_key": lock_key})
    existing = db.query(HandoffDraft).filter(
        HandoffDraft.person_id == person_id,
        HandoffDraft.caregiver_id == caregiver_id,
        HandoffDraft.request_id == request_id,
    ).with_for_update().first()
    if existing is not None:
        if existing.request_fingerprint not in {request_fingerprint, legacy_request_fingerprint}:
            raise HTTPException(status_code=409, detail="Draft request ID was already used for different request parameters")
        return {
            **_draft_response(existing, db),
            "source_freshness": _draft_source_freshness(db, existing),
        }

    generated_document = build_deterministic_handoff(
        records=records,
        audience=payload.audience,
        purpose=payload.purpose,
        window_days=payload.window_days,
        window_mode=payload.window_mode,
        window_start=cutoff,
        window_end=window_to,
        source_statuses=statuses,
        retrieval_complete=retrieval_complete,
        partial_sources=partial_sources,
    )
    # Compare only against this caregiver's prior draft for the same person,
    # audience and purpose. This is a source-snapshot diff, not a clinical trend.
    previous_draft = db.query(HandoffDraft).filter(
        HandoffDraft.person_id == person_id,
        HandoffDraft.caregiver_id == caregiver_id,
        HandoffDraft.audience == payload.audience,
        HandoffDraft.purpose == payload.purpose,
    ).order_by(HandoffDraft.updated_at.desc(), HandoffDraft.created_at.desc()).first()
    if previous_draft is not None:
        previous_snapshot = previous_draft.source_snapshot if isinstance(previous_draft.source_snapshot, dict) else {}
        generated_document["previous_handoff_comparison"] = {
            **compare_handoff_sources(
                previous_snapshot.get("source_records", []) if isinstance(previous_snapshot.get("source_records"), list) else [],
                records,
            ),
            "previous_draft_id": str(previous_draft.id),
            "previous_revision_number": int(previous_draft.revision_number or 1),
            "previous_window": previous_snapshot.get("window"),
            "current_window": source_snapshot.get("window"),
        }
    else:
        generated_document["previous_handoff_comparison"] = {
            "status": "no_previous_handoff",
            "interpretation_limit": "No earlier draft exists for this person, caregiver, audience and purpose.",
        }

    # Defensive appointment coverage guard: the deterministic engine should
    # already include every authorized retrieved source. Keep this exact-source
    # safeguard for appointment briefings if a future protocol narrows categories.
    if payload.purpose == "professional_appointment":
        generated_sections = generated_document.get("sections")
        if not isinstance(generated_sections, list):
            generated_sections = []
        included_refs = {
            str(item.get("source_ref"))
            for item in generated_sections if isinstance(item, dict) and item.get("source_ref")
        }
        daily_source_items = sorted(
            (
                item for item in records
                if item.get("source_table") == "care_events"
                and item.get("source_type") == "daily_care_observation"
                and str(item.get("text") or "").strip()
            ),
            key=lambda item: str(item.get("event_at") or item.get("recorded_at") or ""),
            reverse=True,
        )
        for item in daily_source_items[:5]:
            source_ref = f"care_events:{item['source_id']}"
            if source_ref in included_refs:
                continue
            quote = str(item.get("text") or "").strip()[:1200]
            generated_sections.append({
                "section": "Recent observations",
                "source_ref": source_ref,
                "summary": quote,
                "supporting_quote": quote,
                "epistemic_status": item.get("epistemic_status") or "caregiver_reported",
                "record_status": item.get("record_status") or "recorded",
                "event_at": item.get("event_at"),
                "recorded_at": item.get("recorded_at"),
                "stale_warning": bool(item.get("stale_warning")),
                "information_status": item.get("information_status"),
                "correction_lineage_status": item.get("correction_lineage_status"),
                "interpretation_limit": item.get("interpretation_limit"),
                "corrections": item.get("corrections") or [],
                "pending_corrections": item.get("pending_corrections") or [],
                "semantic_entailment_status": "source_text_only_no_paraphrase",
            })
            included_refs.add(source_ref)
        generated_document["sections"] = generated_sections
        generated_document["sources_considered"] = len(included_refs)
    structured_content["generation"] = generated_document

    # Bind the model's actual evidence-selection boundary into the immutable,
    # integrity-protected snapshot. Editable presentation revisions cannot
    # erase evidence the model did not inspect.
    generated_sections_for_scope = (
        generated_document.get("sections")
        if isinstance(generated_document.get("sections"), list) else []
    )
    source_snapshot["generation_evidence_scope"] = {
        "engine_sources_available": int(generated_document.get("sources_available") or 0),
        "engine_sources_selected": int(generated_document.get("sources_considered") or 0),
        "engine_sources_omitted_count": int(generated_document.get("sources_omitted_from_context_count") or 0),
        "engine_sources_omitted_refs": list(generated_document.get("sources_omitted_from_context_refs") or []),
        # Retain zero-valued legacy keys so older persisted-draft readers remain compatible.
        "model_sources_available": 0,
        "model_sources_considered": 0,
        "model_sources_omitted_count": 0,
        "model_sources_omitted_refs": [],
        "selection_policy": generated_document.get("source_selection_policy"),
        "generation_authority": generated_document.get("authority"),
        "generation_policy_version": generated_document.get("policy_version"),
        "temporal_policy_version": generated_document.get("temporal_policy_version"),
        "window_mode": payload.window_mode,
        "window_start": cutoff.isoformat(),
        "window_end": window_to.isoformat(),
        "final_generated_source_refs": list(dict.fromkeys(
            str(item.get("source_ref")).strip()
            for item in generated_sections_for_scope
            if isinstance(item, dict) and isinstance(item.get("source_ref"), str) and item.get("source_ref").strip()
        )),
    }
    source_snapshot["integrity_version"] = 3
    source_snapshot["snapshot_sha256"] = _fingerprint({
        "authority": source_snapshot["authority"],
        "person_scope": source_snapshot["person_scope"],
        "source_statuses": source_snapshot["source_statuses"],
        "source_records": source_snapshot["source_records"],
        "evidence_lineage": source_snapshot["evidence_lineage"],
        "limitations": source_snapshot["limitations"],
        "retrieval_complete": source_snapshot["retrieval_complete"],
        "partial_sources": source_snapshot["partial_sources"],
        "window": source_snapshot["window"],
        "appointment_id": source_snapshot["appointment_id"],
        "selected_appointment": source_snapshot["selected_appointment"],
        "snapshot_id": source_snapshot["snapshot_id"],
        "snapshot_at": source_snapshot["snapshot_at"],
        "caregiver_scope": source_snapshot["caregiver_scope"],
        "generation_evidence_scope": source_snapshot["generation_evidence_scope"],
    })

    # One durable identity binds the response, persisted draft, revision, and audit event.
    draft_id = str(uuid.uuid4())
    content_canonical = json.dumps(structured_content, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    content_sha256 = hashlib.sha256(content_canonical.encode("utf-8")).hexdigest()
    generation_status = generated_document.get("status", "not_generated")
    validation_status = (
        "exact_quote_reference_validation_passed"
        if generation_status in {"generated", "source_only_fallback"}
        else "not_validated"
    )
    persisted_draft = HandoffDraft(
        id=draft_id,
        person_id=person_id,
        caregiver_id=caregiver_id,
        request_id=request_id,
        request_fingerprint=request_fingerprint,
        purpose=payload.purpose,
        audience=payload.audience,
        window_days=payload.window_days,
        structured_content=structured_content,
        source_snapshot=source_snapshot,
        generation_metadata={
            "provider": generated_document.get("provider"),
            "model": generated_document.get("model"),
            "authority": generated_document.get("authority"),
            "policy_version": generated_document.get("policy_version"),
            "temporal_policy_version": generated_document.get("temporal_policy_version"),
            "window_mode": payload.window_mode,
            "window_start": cutoff.isoformat(),
            "window_end": window_to.isoformat(),
            "status": generation_status,
            "validation_status": validation_status,
        },
        generation_status=generation_status,
        validation_status=validation_status,
        review_status="pending_review",
        revision_number=1,
    )
    initial_revision = HandoffDraftRevision(
        id=str(uuid.uuid4()),
        draft_id=draft_id,
        person_id=person_id,
        caregiver_id=caregiver_id,
        revision_number=1,
        content=structured_content,
        source_snapshot=source_snapshot,
        content_sha256=content_sha256,
        change_type="generated",
        created_by_caregiver_id=caregiver_id,
    )
    db.add_all([persisted_draft, initial_revision])

    # Persist explicit dependency edges from the handoff draft to the exact
    # source records used in generated sections. These are lineage edges, not
    # evidence verification and not permission to rewrite the source records.
    source_table_types = {
        "care_assertions": "care_assertion",
        "care_facts": "care_fact",
        "care_events": "care_event",
        "evidence": "evidence",
        "appointments": "appointment",
        "appointment_workspace_records": "appointment_workspace_record",
        "caregiver_handoffs": "caregiver_handoff",
        "care_decisions": "care_decision",
        "decision_outcomes": "decision_outcome",
        "significance_assessments": "significance_assessment",
        "open_loop_records": "open_loop_record",
        "open_loop_intelligence": "open_loop_intelligence",
        "registered_action": "actions",
        "insights": "insight",
        "changes": "change",
        "situations": "situation",
        "patterns": "pattern",
        "care_action_outcomes": "care_action_outcome",
    }
    generated_refs = set(
        source_snapshot.get("generation_evidence_scope", {}).get(
            "final_generated_source_refs", []
        )
    )
    linked_source_keys = set()
    for source in source_snapshot.get("source_records", []):
        if not isinstance(source, dict):
            continue
        table_name = str(source.get("source_table") or "")
        source_id = str(source.get("source_id") or "")
        # Retrieval snapshots store normalized source_table/source_id pairs;
        # the deterministic engine uses the canonical "table:id" reference.
        # Reconstruct that exact reference here rather than expecting a field
        # that is not part of the persisted retrieval record schema.
        source_ref = str(source.get("source_ref") or (
            f"{table_name}:{source_id}" if table_name and source_id else ""
        ))
        if source_ref not in generated_refs:
            continue
        target_type = source_table_types.get(table_name)
        if not target_type or not source_id or table_name not in set(inspect(db.get_bind()).get_table_names()):
            continue
        source_table = Table(table_name, MetaData(), autoload_with=db.get_bind())
        if "id" not in source_table.c or "person_id" not in source_table.c:
            continue
        source_exists = db.execute(
            select(source_table.c.id).where(
                source_table.c.id == source_id,
                source_table.c.person_id == person_id,
            )
        ).first()
        if source_exists is None:
            continue
        source_key = (target_type, source_id)
        if source_key in linked_source_keys:
            continue
        linked_source_keys.add(source_key)
        db.add(CareRecordRelationship(
            person_id=person_id,
            source_type="handoff_draft",
            source_id=draft_id,
            relationship_type="summarizes",
            target_type=target_type,
            target_id=source_id,
            provenance=(
                "Generated handoff section referenced this exact persisted source record. "
                "The edge records lineage only; it does not verify the source or approve the draft."
            ),
            created_by_caregiver_id=caregiver_id,
        ))

    # Durable, content-free audit event. Fail closed if audit persistence fails.
    try:
        db.add(AuditLogEvent(
            id=str(uuid.uuid4()),
            actor_id=caregiver_id,
            subject_id=person_id,
            person_id=person_id,
            caregiver_id=caregiver_id,
            action="handoff_draft.prepare",
            target_type="handoff_draft",
            target_id=draft_id,
            occurred_at=now,
            outcome="success",
            request_id=request_id,
            policy_version=POLICY_VERSION,
            record_metadata={
                "purpose": payload.purpose,
                "audience": payload.audience,
                "window_days": payload.window_days,
                "source_statuses": {key: value["status"] for key, value in statuses.items()},
                "source_record_count": len(records),
                "generation_status": generation_status,
                "validation_status": validation_status,
                "revision_number": 1,
            },
        ))
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        existing = db.query(HandoffDraft).filter(
            HandoffDraft.person_id == person_id,
            HandoffDraft.caregiver_id == caregiver_id,
            HandoffDraft.request_id == request_id,
        ).first()
        if existing is not None and existing.request_fingerprint in {request_fingerprint, legacy_request_fingerprint}:
            return {
                **_draft_response(existing),
                "source_freshness": _draft_source_freshness(db, existing),
            }
        raise HTTPException(status_code=409, detail="A concurrent draft request used this idempotency key") from exc
    except Exception as exc:
        logger.exception(
            "Handoff draft persistence or audit transaction failed",
            extra={"request_id": request_id, "person_scope_present": bool(person_id), "source_record_count": len(records)},
        )
        db.rollback()
        raise HTTPException(status_code=503, detail="Draft persistence or audit could not be completed; no draft was returned") from exc

    db.refresh(persisted_draft)
    return {
        "draft_id": draft_id,
        "draft_persisted": True,
        "generation_status": generation_status,
        "validation_status": validation_status,
        "review_status": "pending_review",
        "revision_number": 1,
        "purpose": payload.purpose,
        "audience": payload.audience,
        "appointment_id": payload.appointment_id,
        "selected_appointment": source_snapshot["selected_appointment"],
        "source_of_truth": "living_care_record",
        "source_snapshot_id": source_snapshot["snapshot_id"],
        "source_snapshot_sha256": source_snapshot["snapshot_sha256"],
        "source_freshness": _draft_source_freshness(db, persisted_draft),
        "snapshot_at": source_snapshot["snapshot_at"],
        "template_sections": _template_coverage(payload.audience, statuses),
        "prepared_at": now.isoformat(),
        "window": {"days": payload.window_days, "mode": payload.window_mode, "from": cutoff.isoformat(), "to": window_to.isoformat(), "generation_at": now.isoformat()},
        "read_only": True,
        "requires_caregiver_review": True,
        "creates_handoff": False,
        "updates_lcr": False,
        "source_statuses": statuses,
        "sections": sections,
        "generation": generated_document,
        "claim_provenance": _handoff_claim_provenance(structured_content, source_snapshot),
        "source_references": [
            {key: item.get(key) for key in (
                "source_type", "source_table", "source_id", "event_at", "recorded_at", "due_at",
                "details", "epistemic_status", "record_status", "stale_warning",
                "evidence_ids", "evidence_sources", "evidence_reference_status",
                "information_status", "correction_lineage_status", "interpretation_limit",
                "corrections", "pending_corrections",
            )}
            for item in records
        ],
        "evidence_lineage": evidence_lineage,
        "limitations": gaps,
        "retrieval_complete": retrieval_complete,
        "partial_sources": partial_sources,
        "warning": "This is a draft from the listed saved records only. Unavailable or partially retrieved sources were not fully read. Verify every item and resolve uncertainty before sharing."
    }
