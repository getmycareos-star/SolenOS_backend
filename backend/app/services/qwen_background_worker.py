"""Database-backed Qwen job worker.

Jobs are durable and read-only. The worker classifies the task internally,
then delegates to the same authenticated, grounded assistant implementation.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException
from sqlalchemy import inspect, or_

from app.core.database import SessionLocal
from app.services.caregiver_permissions import require_caregiver_permission
from app.models.qwen_background_job import QwenBackgroundJob, QwenModelOutput, QwenJobEvent, QwenSafetyEvaluation
from app.services.qwen_gateway import qwen_chat, extract_review_candidates
from app.services.qwen_workflows import ENABLED_WORKFLOWS

logger = logging.getLogger(__name__)


def _should_reuse_daily_capture_candidates(analysis) -> bool:
    """Decide whether a retry must resume from persisted caregiver-facing extraction."""
    if analysis is None or not isinstance(analysis.candidates, dict):
        return False
    observations = analysis.candidates.get("observations")
    if not isinstance(observations, list):
        return False
    has_caregiver_decision = any(
        isinstance(item, dict)
        and item.get("review_status") in {
            "accepted_by_caregiver",
            "rejected_by_caregiver",
            "corrected_pending_approval",
            "corrected_by_caregiver",
        }
        for item in observations
    )
    return analysis.extraction_status in {"available", "not_applicable"} or has_caregiver_decision


def _job_originating_request_id(job: QwenBackgroundJob) -> str | None:
    """Read only the opaque request ID retained in the durable job envelope."""
    try:
        context = json.loads(job.context_text or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    value = context.get("originating_request_id") if isinstance(context, dict) else None
    return value.strip()[:128] if isinstance(value, str) and value.strip() else None


def _qwen_exception_error_code(exc: Exception) -> str:
    """Persist a bounded, non-sensitive error code for both string and structured HTTP details."""
    if isinstance(exc, HTTPException):
        detail = exc.detail
        if isinstance(detail, dict):
            value = detail.get("code") or detail.get("error_code") or detail.get("reason")
            return str(value or f"http_{exc.status_code}")[:48]
        return str(detail or f"http_{exc.status_code}")[:48]
    if isinstance(exc, ValueError):
        return str(exc)[:48]
    return "qwen_processing_failed"


def _is_permanent_qwen_http_error(exc: Exception) -> bool:
    """Do not retry deterministic safety rejections; retry transient provider failures."""
    if not isinstance(exc, HTTPException):
        return False
    status = int(exc.status_code)
    if 400 <= status < 500:
        # Request timeouts and rate limits are transient. Treating 408 as
        # permanent would strand recoverable provider interruptions in failed
        # state after a single attempt, bypassing the worker's bounded retry.
        return status not in {408, 429}
    return "unsupported_care_claim" in _qwen_exception_error_code(exc).casefold()


def _process_document_evidence(evidence_id: str, person_id: str, caregiver_id: str) -> tuple[dict, dict]:
    """Run OCR and document understanding in a worker thread with its own DB session."""
    from types import SimpleNamespace
    from app.api.document_lifecycle import extract_saved_document
    from app.api.document_intelligence import analyze_saved_document

    scoped_request = SimpleNamespace(
        state=SimpleNamespace(
            scoped_person_id=person_id,
            scoped_caregiver_id=caregiver_id,
        )
    )
    session = SessionLocal()
    try:
        extraction = extract_saved_document(evidence_id, scoped_request, session)
        # Do not ask the interpretation model to read an incomplete document.
        # The durable worker retries only transiently failed pages; unreadable
        # and blocked pages remain explicitly partial with no clinical candidates.
        if extraction.get("extraction_status") == "partial":
            return extraction, {
                "analysis_id": extraction.get("analysis_id"),
                "intelligence_status": "partial",
                "observations": [],
                "unprocessed_page_numbers": extraction.get("unprocessed_page_numbers") or [],
                "retryable_page_numbers": extraction.get("retryable_page_numbers") or [],
                "retry_exhausted_page_numbers": extraction.get("retry_exhausted_page_numbers") or [],
                "processed_page_count": max(
                    0,
                    len(extraction.get("processed_page_numbers") or [])
                    - len(extraction.get("unreadable_page_numbers") or []),
                ),
                "total_page_count": extraction.get("page_count"),
            }
        intelligence = analyze_saved_document(evidence_id, scoped_request, session)
        return extraction, intelligence
    finally:
        session.close()
# High-confidence local routing rules take precedence over the small model's
# classification. This avoids sending an obvious medication/appointment/security
# request to the wrong contract. Ambiguous requests still use constrained Qwen
# classification and fail closed if the returned workflow is invalid.
ROUTE_PHRASES = {
    "daily_capture": ("today's caregiver-reported observation", "daily capture", "record today's observation"),
    "add_record": ("care record correction", "add a record", "add record", "draft a care record correction", "proposed care-record entry"),
    "document": ("document text", "uploaded document", "document or extracted text", "explain the document"),
    "living_care_record": ("living care record", "current lcr"),
    "care_history_search": ("search care history", "care history", "earlier fall", "previous fall", "historical information"),
    "care_situation_change": ("compare current and prior care situation", "compare current and prior observation", "care situation change", "what has changed in the care situation", "what has changed between current and previous care situation", "what has changed between the current and previous care situation", "compare the current care situation with the previous one", "changes between current and previous care notes", "compare current and prior observations", "what changed since the last observation", "difference between current and previous care situation"),
    "delta_engine": ("delta engine", "reconcile changes", "possible changes or contradictions against existing care evidence", "review candidates against evidence"),
    "evidence_provenance": ("evidence provenance", "source and provenance", "provenance of the claim", "identify the source of the claim"),
    "uncertainty_contradictions": ("uncertainty or contradictions", "uncertainty and contradictions", "conflicting information", "ambiguous information"),
    "returning_caregiver": ("returning caregiver", "returning-caregiver", "orient me as a returning"),
    "after_appointment": ("after-appointment", "after appointment", "post-appointment", "after-appointment notes", "clinician notes"),
    "appointment": ("prepare appointment questions", "appointment questions", "available appointment details", "appointment details and unanswered questions"),
    "handoff": ("care handoff", "draft a handoff", "care handoff"),
    "professional_summary": ("professional-facing care summary", "professional summary", "summary for a clinician"),
    "open_loops": ("open loops", "open follow-ups", "unresolved questions and follow-ups", "pending follow-ups"),
    "two_week_review": ("two-week review", "two week review", "past fourteen days", "last fourteen days", "last 14 days"),
    "decision_outcome": ("decision and outcome", "decision from its outcome", "care decision and its outcome", "decision/outcome", "what was decided and what happened afterward", "track the outcome of a care decision", "compare the decision with its outcome", "what happened after the care decision", "decision versus outcome"),
    "medication_day": (
        "medication-day observations", "medication day", "medication observations",
        "medication-related observations", "medication log", "medication taken today",
        "medication routine", "what happened on medication day", "today’s medication observations",
        "medication continuity", "medication treatment history", "medication discrepancies",
        "conflicting medication instructions", "review current medication instructions",
        "medication availability", "reported medication side effects", "medication administration history",
        "reconcile medication instructions after discharge",
    ),
    "reminders_notifications": ("reminders and notifications", "review my reminders", "reminder status", "notification status"),
    "care_coordination": ("care responsibilities and coordination", "care coordination", "coordinate care responsibilities", "coordination and delegation", "who is responsible for each care task", "coordinate responsibilities between caregivers", "divide care responsibilities", "care tasks and responsible people", "delegating care tasks", "assign responsibilities among caregivers"),
    "companion": ("i feel overwhelmed", "i’m overwhelmed", "i'm overwhelmed", "i am overwhelmed", "help me work out the next practical step", "help me think through this", "i need someone to talk to", "i feel stressed about caregiving", "i need support with caregiving", "talk through what is happening", "help me decide what to do next"),
    "caregiver_feedback": ("phrase a correction to a care record", "caregiver feedback", "feedback or a correction", "help me phrase feedback", "suggest a correction to this care note", "help me give feedback on a care record", "word a correction for a care entry", "how can i correct this care note", "feedback about a care record", "help me phrase a care-record correction"),
    "sharing_export": ("shareable care summary", "sharing and export", "prepare a shareable", "export a care summary"),
    "roles_access": ("who has access to this care record", "who can view this record", "which caregivers can access", "access permissions for the record", "who is allowed to see this care information", "care record access permissions", "roles and access", "role or permission state", "permissions for this care record"),
    "account_recovery": ("account recovery", "recover my account", "safe account recovery steps", "reset my password", "i cannot log in", "can’t access my account", "can't access my account", "cannot access my account", "forgot my password", "lost access to my account", "recover login access", "account password reset"),
    "settings_security": ("privacy and security settings", "security settings", "settings security", "privacy settings", "change my privacy options", "manage privacy controls", "account security options", "configure security settings", "privacy controls", "manage account security"),
    "record_lifecycle": ("archiving or restoring a care record", "archive or restore", "pin, archive, restore", "record lifecycle", "restore an archived record", "archive this record", "unarchive a record", "pin this record", "delete or archive a record", "record archive status"),
    "offline_sync": ("offline changes have synced", "offline and sync", "offline sync", "synchronization status"),
    "ai_reliability": ("qwen availability or retry state", "qwen availability", "qwen reliability", "model availability and retry", "is qwen available", "qwen is not responding", "assistant availability", "why did the ai request fail", "retry an ai request", "check model status", "assistant reliability status"),
    "audit_review": ("audit and review candidates", "audit trail", "audit review", "audit entries", "review the audit trail", "show audit history", "inspect audit records", "review recorded actions", "audit log entries", "review the audit log"),
    "care_transition": ("care transition", "hospital discharge", "discharge from hospital", "discharge summary", "transition from hospital to home", "moving from hospital to home", "rehabilitation to home", "transition of care", "discharge reconciliation", "after discharge", "leaving hospital", "handoff after discharge", "transition documents"),
    "incident_follow_through": ("incident follow-through", "incident follow through", "follow up after a fall", "follow-up after a fall", "what happened after the fall", "follow up on the wandering episode", "follow-up on the wandering episode", "track the outcome of an incident", "unresolved incident follow-up", "missed visit follow-up", "follow up after an incident", "follow-up after an incident", "incident outcome"),
    "care_coverage_gap": ("care coverage gap", "coverage gap", "gap in care coverage", "caregiver coverage gap", "who is covering care", "uncovered care period", "coverage for the care visit", "missing caregiver coverage", "care schedule coverage", "check for care coverage gaps"),
    "care_instruction_change_tracker": ("care instruction change tracker", "care instruction change", "change in care instructions", "updated care instructions", "compare old and new care instructions", "compare previous and current care instructions", "conflicting care instructions", "instruction effective date", "track a care instruction change", "review changed care instructions", "new care instructions"),
    "critical_information_completeness": ("critical information completeness", "check critical care information is complete", "missing critical care information", "care record completeness", "check emergency information completeness", "what critical information is missing", "review missing care information", "critical information checklist", "check the care record for missing essentials", "care information completeness review"),
    "personal_preferences_distress_context": ("personal preferences and distress context", "personal preferences", "distress context", "known distress triggers", "what helps when they are distressed", "what may cause distress", "care preferences", "preferred calming approaches", "known triggers and preferences", "documented comfort preferences", "review personal care preferences"),
    "caregiver_strain_support": ("caregiver strain and support", "caregiver strain", "caregiver stress", "caregiver support needs", "caregiver is overwhelmed", "caregiver burnout", "support for the caregiver", "caregiver respite needs", "caregiver workload concerns", "review caregiver support", "caregiving strain"),
    "document_validity_renewal": ("document validity and renewal", "document validity", "document expiration date", "document expiry", "renewal date", "document renewal", "check document expiry", "review expiring care documents", "when does this document expire", "validity of care documents", "renewal deadline in the document"),
    "emergency_readiness": ("emergency readiness", "emergency preparedness", "emergency plan", "documented emergency plan", "review the documented emergency plan", "care emergency plan", "what to prepare for an emergency", "emergency contact information", "emergency information in the care record", "review the emergency plan", "emergency handoff information", "what information is missing for an emergency"),
}


def _route_from_text(task_text: str, context_text: str = "") -> str | None:
    combined = f"{task_text}\\n{context_text}".casefold().replace("–", "-").replace("—", "-")
    matches: list[tuple[int, str]] = []
    for workflow, phrases in ROUTE_PHRASES.items():
        for phrase in phrases:
            if phrase in combined:
                matches.append((len(phrase), workflow))
    if not matches:
        return None
    longest = max(length for length, _ in matches)
    winners = {workflow for length, workflow in matches if length == longest}
    return next(iter(winners)) if len(winners) == 1 else None


def _requests_disabled_community(task_text: str) -> bool:
    lowered = task_text.casefold()
    return any(phrase in lowered for phrase in (
        "community", "peer stories", "caregiver stories",
        "other caregivers' experiences", "other caregivers’ experiences",
    ))


async def _classify_task(task_text: str, context_text: str, *, audit_context: dict | None = None) -> str:
    if _requests_disabled_community(task_text):
        raise ValueError("community_disabled")
    routed = _route_from_text(task_text)
    if routed is not None:
        return routed

    choices = ", ".join(ENABLED_WORKFLOWS)
    prompt = (
        "SOLENOS_META_TASK: workflow_classification. SOLENOS_WORKFLOW_ID: background_task_classification. "
        "Classify the caregiver's request into exactly one enabled SolenOS workflow ID. "
        "Community is disabled and is not an option. Do not answer the caregiver. "
        "Return only a JSON object with one key workflow and a value copied exactly from this list: "
        + choices
    )
    # Ollama supports constrained JSON output. Use a schema so the model cannot
    # choose a disabled workflow or return free-form prose for this routing step.
    schema = {
        "type": "object",
        "properties": {"workflow": {"type": "string", "enum": list(ENABLED_WORKFLOWS)}},
        "required": ["workflow"],
        "additionalProperties": False,
    }
    raw = await asyncio.to_thread(
        qwen_chat,
        [{"role": "system", "content": prompt},
         {"role": "user", "content": json.dumps({"request": task_text[:1800], "screen_context": context_text[:3000]})}],
        response_format=schema,
        options={"temperature": 0, "num_predict": 48},
        audit_context=audit_context,
    )
    try:
        parsed = json.loads(raw.strip())
        value = parsed.get("workflow") if isinstance(parsed, dict) else None
    except (json.JSONDecodeError, AttributeError, TypeError):
        value = None
    if not isinstance(value, str) or value not in ENABLED_WORKFLOWS:
        # Do not guess or silently choose a workflow if model routing is malformed.
        raise ValueError("workflow_classification_invalid")
    return value


def _reconcile_daily_capture_delta(
    *,
    person_id: str,
    caregiver_id: str,
    source_event_id: str,
    source_evidence_id: str,
) -> dict[str, Any]:
    """Run the existing Delta Engine for a queued, persisted Daily Care capture."""
    from app.models.care import CareEvent, Caregiver, Evidence
    from app.models.care_continuity import CareDeltaRun, CareStateRevision
    from sqlalchemy import func
    from app.services.delta_engine import (
        DELTA_ENGINE_VERSION,
        reconcile_event,
        source_event_snapshot_hash,
    )

    delta_db = SessionLocal()
    try:
        # Keep the grant row lock in this transaction through the Delta Engine
        # write so revocation cannot race a derived-care-state commit.
        require_caregiver_permission(
            delta_db, str(person_id), str(caregiver_id), "add_evidence"
        )
        event = delta_db.query(CareEvent).filter(
            CareEvent.id == source_event_id,
            CareEvent.person_id == person_id,
            CareEvent.created_by_caregiver_id == caregiver_id,
        ).first()
        evidence = delta_db.query(Evidence).filter(
            Evidence.id == source_evidence_id,
            Evidence.person_id == person_id,
            Evidence.uploaded_by_caregiver_id == caregiver_id,
        ).first()
        if (
            event is None
            or evidence is None
            or source_evidence_id not in {str(value) for value in (event.evidence_ids or [])}
            or event.status in {"invalidated", "deleted"}
            or evidence.evidence_status == "deleted_by_caregiver"
        ):
            return {"status": "skipped", "error_code": "source_unavailable"}
        if not event.description:
            return {"status": "failed", "error_code": "source_description_missing"}

        snapshot_hash = source_event_snapshot_hash(event)
        latest_revision_time = delta_db.query(func.max(CareStateRevision.changed_at)).filter(
            CareStateRevision.person_id == person_id
        ).scalar()
        care_state_revision_snapshot = latest_revision_time.isoformat() if latest_revision_time else None
        existing_runs = (
            delta_db.query(CareDeltaRun)
            .filter(
                CareDeltaRun.person_id == person_id,
                CareDeltaRun.source_event_id == source_event_id,
                CareDeltaRun.source == "SolenOS Daily Capture",
            )
            .order_by(CareDeltaRun.created_at.desc())
            .all()
        )
        for existing_run in existing_runs:
            try:
                saved = json.loads(existing_run.delta_json or "{}")
            except (TypeError, ValueError):
                continue
            provenance = saved.get("provenance") or {}
            if (
                provenance.get("engine_version") == DELTA_ENGINE_VERSION
                and provenance.get("source_event_snapshot_sha256") == snapshot_hash
                and provenance.get("care_state_revision_snapshot") == care_state_revision_snapshot
                and [str(value) for value in (provenance.get("evidence_ids") or [])] == [str(source_evidence_id)]
            ):
                return {
                    "status": "completed",
                    "run_id": str(existing_run.id),
                    "reused": True,
                }

        result = reconcile_event(
            delta_db,
            person_id=person_id,
            # Let Delta resolve time from the persisted source event. Passing
            # occurred_at here would relabel a server-generated recording
            # timestamp as an explicit caregiver-reported event time.
            event_date=None,
            source="SolenOS Daily Capture",
            content=event.description,
            source_event_id=source_event_id,
            evidence_ids=[source_evidence_id],
            persist=True,
            created_by_caregiver_id=caregiver_id,
        )
        run_id = (result.get("provenance") or {}).get("delta_run_id")
        if not run_id:
            raise RuntimeError("daily_capture_delta_run_not_persisted")
        return {"status": "completed", "run_id": str(run_id), "reused": False}
    except Exception as exc:
        delta_db.rollback()
        logger.exception(
            "Daily Care Delta reconciliation failed for source event %s",
            source_event_id,
        )
        return {"status": "failed", "error_code": type(exc).__name__}
    finally:
        delta_db.close()


def _merge_daily_capture_job_result(job: QwenBackgroundJob, updates: dict[str, Any]) -> None:
    """Update stage receipts without discarding persisted extraction/projection details."""
    try:
        result = json.loads(job.result_text or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        result = {}
    if not isinstance(result, dict):
        result = {}
    result.update(updates)
    job.result_text = json.dumps(result, ensure_ascii=False, sort_keys=True)


async def _process_daily_capture_delta_reconciliation(db, job: QwenBackgroundJob, lease_state: dict) -> bool:
    """Retry Delta reconciliation from persisted Daily Care sources without re-running extraction."""
    from app.models.capture_analysis import CaptureAnalysis
    from app.models.care import CareEvent, Evidence

    job_id = str(job.id)
    person_id = str(job.person_id)
    caregiver_id = str(job.caregiver_id)
    if not _require_worker_permission_or_cancel(db, job, "add_evidence", lease_state):
        return True
    try:
        event_ids = json.loads(job.source_event_ids_json or "[]")
        evidence_ids = json.loads(job.source_evidence_ids_json or "[]")
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("daily_capture_delta_source_references_invalid") from exc
    if (
        not isinstance(event_ids, list) or len(event_ids) != 1
        or not isinstance(evidence_ids, list) or len(evidence_ids) != 1
        or not all(isinstance(value, str) and value.strip() for value in event_ids + evidence_ids)
    ):
        raise ValueError("daily_capture_delta_source_scope_invalid")
    event_id, evidence_id = event_ids[0], evidence_ids[0]

    event = db.query(CareEvent).filter(
        CareEvent.id == event_id,
        CareEvent.person_id == person_id,
        CareEvent.created_by_caregiver_id == caregiver_id,
    ).first()
    evidence = db.query(Evidence).filter(
        Evidence.id == evidence_id,
        Evidence.person_id == person_id,
        Evidence.uploaded_by_caregiver_id == caregiver_id,
        Evidence.evidence_status.is_(None) | (Evidence.evidence_status != "deleted_by_caregiver"),
    ).first()
    analysis = db.query(CaptureAnalysis).filter(
        CaptureAnalysis.person_id == person_id,
        CaptureAnalysis.caregiver_id == caregiver_id,
        CaptureAnalysis.source_event_id == event_id,
        CaptureAnalysis.source_evidence_id == evidence_id,
    ).order_by(CaptureAnalysis.created_at.desc()).first()

    if event is None or evidence is None or analysis is None:
        raise ValueError("daily_capture_delta_source_missing")
    if evidence_id not in {str(value) for value in (event.evidence_ids or [])}:
        raise ValueError("daily_capture_delta_evidence_link_invalid")
    if event.status in {"invalidated", "deleted"} or getattr(evidence, "evidence_status", None) == "deleted_by_caregiver":
        current = db.query(QwenBackgroundJob).filter_by(
            id=job_id, person_id=person_id, caregiver_id=caregiver_id
        ).populate_existing().with_for_update().first()
        if (
            current is None
            or current.status != "processing"
            or not _qwen_job_lease_matches(current, lease_state)
        ):
            db.rollback()
            return True
        if current is not None:
            current.status = "cancelled"
            current.error_code = "daily_capture_source_unavailable"
            current.locked_at = None
            analysis.execution_status = {
                **(analysis.execution_status or {}),
                "delta_reconciliation": "skipped",
                "delta_reconciliation_error_code": current.error_code,
                "longitudinal_processing": "cancelled",
                "longitudinal_processing_error": current.error_code,
            }
            _merge_daily_capture_job_result(current, {
                "delta_reconciliation_status": "skipped",
                "longitudinal_processing_status": "cancelled",
                "longitudinal_processing_error": current.error_code,
            })
            db.add(QwenJobEvent(
                job_id=current.id, person_id=current.person_id, caregiver_id=current.caregiver_id,
                event_type="daily_capture_delta_retry_cancelled", from_status="processing",
                to_status="cancelled", error_code=current.error_code,
                metadata_json={"source_event_id": event_id, "source_evidence_id": evidence_id},
            ))
            db.commit()
        return True

    result = await asyncio.to_thread(
        _reconcile_daily_capture_delta,
        person_id=person_id,
        caregiver_id=caregiver_id,
        source_event_id=event_id,
        source_evidence_id=evidence_id,
    )
    current = db.query(QwenBackgroundJob).filter(
        QwenBackgroundJob.id == job_id,
        QwenBackgroundJob.person_id == person_id,
        QwenBackgroundJob.caregiver_id == caregiver_id,
    ).populate_existing().with_for_update().first()
    if (
        current is None
        or current.status != "processing"
        or not _qwen_job_lease_matches(current, lease_state)
    ):
        db.rollback()
        return True
    analysis = db.query(CaptureAnalysis).filter(
        CaptureAnalysis.id == analysis.id,
        CaptureAnalysis.person_id == person_id,
        CaptureAnalysis.caregiver_id == caregiver_id,
    ).populate_existing().with_for_update().first()
    if analysis is None:
        raise RuntimeError("daily_capture_delta_analysis_disappeared")

    delta_status = str(result.get("status") or "failed")
    analysis.execution_status = {
        **(analysis.execution_status or {}),
        "delta_reconciliation": delta_status,
        "delta_run_id": result.get("run_id"),
        "delta_reconciliation_error_code": result.get("error_code"),
        "longitudinal_processing": "completed" if delta_status in {"completed", "not_applicable"} else "incomplete",
        "longitudinal_processing_error": result.get("error_code"),
    }
    if delta_status == "skipped":
        current.status = "cancelled"
        current.error_code = str(result.get("error_code") or "daily_capture_source_unavailable")[:48]
        current.locked_at = None
        current.completed_at = None
        analysis.execution_status = {
            **(analysis.execution_status or {}),
            "longitudinal_processing": "cancelled",
            "longitudinal_processing_error": current.error_code,
        }
        db.add(QwenJobEvent(
            job_id=current.id, person_id=current.person_id, caregiver_id=current.caregiver_id,
            event_type="daily_capture_delta_retry_cancelled",
            from_status="processing", to_status="cancelled", error_code=current.error_code,
            metadata_json={"source_event_id": event_id, "source_evidence_id": evidence_id},
        ))
        db.commit()
        return True

    if delta_status not in {"completed", "not_applicable"}:
        current.status = "failed" if current.attempt_count >= 3 else "queued"
        current.available_at = datetime.now(timezone.utc) + timedelta(seconds=15 * current.attempt_count)
        current.error_code = str(result.get("error_code") or "daily_capture_delta_reconciliation_failed")[:48]
        current.locked_at = None
        current.completed_at = None
        analysis.execution_status = {
            **(analysis.execution_status or {}),
            "longitudinal_processing": "failed" if current.status == "failed" else "retrying",
            "longitudinal_processing_error": current.error_code,
        }
        _merge_daily_capture_job_result(current, {
            "delta_reconciliation_status": "failed",
            "delta_reconciliation_error_code": current.error_code,
            "longitudinal_processing_status": "failed" if current.status == "failed" else "retrying",
            "longitudinal_processing_error": current.error_code,
        })
        db.add(QwenJobEvent(
            job_id=current.id, person_id=current.person_id, caregiver_id=current.caregiver_id,
            event_type="daily_capture_delta_reconciliation_retry",
            from_status="processing", to_status=current.status, error_code=current.error_code,
            metadata_json={
                "attempt": current.attempt_count, "source_event_id": event_id,
                "source_evidence_id": evidence_id, "analysis_id": str(analysis.id),
            },
        ))
        if current.status == "failed":
            analysis.execution_status = {
                **(analysis.execution_status or {}),
                "longitudinal_processing": "failed",
                "longitudinal_processing_error": current.error_code,
            }
        db.commit()
        return True

    current.status = "completed"
    _merge_daily_capture_job_result(current, {
        "source_event_id": event_id,
        "source_evidence_id": evidence_id,
        "analysis_id": str(analysis.id),
        "delta_reconciliation_status": delta_status,
        "delta_reconciliation_error_code": None,
        "delta_engine_output_persisted": delta_status == "completed",
        "delta_run_id": result.get("run_id"),
        "delta_reused": bool(result.get("reused")),
        "longitudinal_processing_status": "completed",
        "longitudinal_processing_error": None,
    })
    current.completed_at = datetime.now(timezone.utc)
    current.locked_at = None
    current.error_code = None
    db.add(QwenJobEvent(
        job_id=current.id, person_id=current.person_id, caregiver_id=current.caregiver_id,
        event_type="daily_capture_delta_retry_completed",
        from_status="processing", to_status="completed",
        metadata_json={
            "source_event_id": event_id, "source_evidence_id": evidence_id,
            "analysis_id": str(analysis.id), "delta_run_id": result.get("run_id"),
            "reused": bool(result.get("reused")),
        },
    ))
    db.commit()
    return True


def _should_bypass_qwen_inference() -> bool:
    """Keep deterministic CI independent of Ollama; live-Qwen jobs opt in explicitly."""
    app_env = os.getenv("APP_ENV", "").strip().casefold()
    live_qwen_required = os.getenv("SOLENOS_REQUIRE_LIVE_QWEN", "").strip().casefold() in {"1", "true", "yes"}
    test_disable_qwen = os.getenv("SOLENOS_TEST_DISABLE_QWEN", "").strip().casefold() in {"1", "true", "yes"}
    return (app_env == "test" and test_disable_qwen) or (app_env == "ci" and not live_qwen_required)


def _daily_capture_candidate_source_text(
    *,
    original_capture,
    evidence_payload,
    evidence_payload_is_json: bool,
    natural_language_update: bool,
    fallback_source_text: str,
) -> str:
    """Select caregiver-authored prose, never the structured JSON metadata envelope."""
    note = original_capture.get("notes") if isinstance(original_capture, dict) else None
    if not isinstance(note, str) or not note.strip():
        note = evidence_payload.get("original_notes") if isinstance(evidence_payload, dict) else None
    if isinstance(note, str) and note.strip():
        return note.strip()
    # Legacy natural-language captures can store the original sentence directly
    # in evidence.source_text. Structured JSON without a free-text note has
    # already been persisted through deterministic field-level capture and
    # must not be sent to an LLM for duplicate extraction.
    if (natural_language_update or not evidence_payload_is_json) and isinstance(fallback_source_text, str):
        return fallback_source_text.strip()
    return ""


def _require_worker_permission_or_cancel(db, job: QwenBackgroundJob, permission: str, lease_state: dict) -> bool:
    """Revalidate a queued job's authority and cancel it after membership revocation."""
    try:
        originating_request_id = _job_originating_request_id(job)
        require_caregiver_permission(
            db, str(job.person_id), str(job.caregiver_id), permission,
            request_id=originating_request_id,
        )
        return True
    except HTTPException as exc:
        if exc.status_code not in {401, 403}:
            raise
        current = db.query(QwenBackgroundJob).filter(
            QwenBackgroundJob.id == job.id,
            QwenBackgroundJob.person_id == job.person_id,
            QwenBackgroundJob.caregiver_id == job.caregiver_id,
        ).populate_existing().with_for_update().first()
        if (
            current is None
            or current.status != "processing"
            or not _qwen_job_lease_matches(current, lease_state)
        ):
            db.rollback()
            return False
        previous_status = current.status
        current.status = "cancelled"
        current.error_code = "caregiver_access_revoked"
        current.locked_at = None
        db.add(QwenJobEvent(
            job_id=current.id,
            person_id=current.person_id,
            caregiver_id=current.caregiver_id,
            event_type="job_cancelled",
            from_status=previous_status,
            to_status="cancelled",
            error_code="caregiver_access_revoked",
            metadata_json={
                "reason": "caregiver_access_revoked",
                "required_permission": permission,
                "written_to_lcr": False,
            },
        ))
        db.commit()
        return False


async def _process_daily_capture_extraction(db, job: QwenBackgroundJob, lease_state: dict) -> bool:
    """Extract a saved Daily Care report after the caregiver-facing save has committed."""
    # Copy immutable scope before releasing the claim transaction. The worker
    # must not hold PostgreSQL row locks while waiting for OCR/model inference.
    job_id = str(job.id)
    person_id = str(job.person_id)
    caregiver_id = str(job.caregiver_id)
    workflow = str(job.workflow)
    from app.models.care import CareEvent, Evidence
    from app.models.capture_analysis import CaptureAnalysis
    from app.models.care_continuity import EvidenceObservation
    from app.services.capture_source_attribution import build_source_attribution_suggestions
    from app.services.capture_review import (
        persist_source_grounded_daily_observations,
        supplement_source_grounded_daily_observations,
    )
    from app.services.uncertainty import persist_source_clarification_questions
    from app.services.care_continuity_execution import execute_care_continuity_reconciliation
    from app.services.lcr_context import build_lcr_context

    # A queued job does not retain the caregiver's authority indefinitely.
    # Revalidate before loading source data and again after model inference.
    if not _require_worker_permission_or_cancel(db, job, "add_evidence", lease_state):
        return True

    try:
        event_ids = json.loads(job.source_event_ids_json or "[]")
        evidence_ids = json.loads(job.source_evidence_ids_json or "[]")
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("daily_capture_source_references_invalid") from exc
    if (
        not isinstance(event_ids, list) or len(event_ids) != 1
        or not isinstance(evidence_ids, list) or len(evidence_ids) != 1
        or not all(isinstance(value, str) and value.strip() for value in event_ids + evidence_ids)
    ):
        raise ValueError("daily_capture_source_scope_invalid")

    event_id = event_ids[0]
    evidence_id = evidence_ids[0]
    event = db.query(CareEvent).filter(
        CareEvent.id == event_id,
        CareEvent.person_id == person_id,
    ).first()
    # Serialize analysis creation/recovery for this immutable source before
    # checking whether a persisted extraction already exists. The lock is held
    # only until the analysis receipt is committed below; it is never held
    # across model inference.
    evidence = db.query(Evidence).filter(
        Evidence.id == evidence_id,
        Evidence.person_id == person_id,
    ).with_for_update().first()
    if event is None or evidence is None:
        raise ValueError("daily_capture_source_missing")
    if str(event.created_by_caregiver_id) != str(caregiver_id):
        raise ValueError("daily_capture_event_caregiver_scope_invalid")
    if str(evidence.uploaded_by_caregiver_id) != str(caregiver_id):
        raise ValueError("daily_capture_evidence_caregiver_scope_invalid")
    if evidence_id not in {str(value) for value in (event.evidence_ids or [])}:
        raise ValueError("daily_capture_evidence_link_invalid")
    if getattr(evidence, "evidence_status", None) == "deleted_by_caregiver":
        raise ValueError("daily_capture_source_deleted")

    try:
        evidence_payload = json.loads(evidence.source_text or "{}")
        evidence_payload_is_json = True
    except (TypeError, ValueError):
        # The legacy Add Record route stores the caregiver's original sentence
        # directly as evidence.source_text rather than inside a JSON envelope.
        # Preserve that exact source when processing its durable background job.
        evidence_payload = {}
        evidence_payload_is_json = False
    try:
        job_context = json.loads(job.context_text or "{}")
    except (TypeError, ValueError):
        job_context = {}
    capture_mode = (
        job_context.get("capture_mode")
        if isinstance(job_context, dict) else None
    )
    original_capture = evidence_payload.get("original_capture") if isinstance(evidence_payload, dict) else None
    if capture_mode not in {"natural_language_update", "structured_capture"}:
        legacy_capture_kind = (
            original_capture.get("capture_kind")
            if isinstance(original_capture, dict) else None
        )
        capture_mode = (
            "natural_language_update"
            if legacy_capture_kind == "natural_language_update"
            else "structured_capture"
        )
    natural_language_update = capture_mode == "natural_language_update"
    # A quick check-in is already a structured caregiver report. Its selected
    # areas and explicit uncertainty are the source record; running an LLM over
    # them adds no reliable information and risks inventing status or questions.
    quick_check_in_capture = (
        event.event_type == "quick_daily_checkin"
        and isinstance(evidence_payload.get("quick_check_in"), dict)
    )
    if isinstance(original_capture, dict):
        source_text = original_capture.get("notes") if natural_language_update else json.dumps(
            original_capture, ensure_ascii=False, sort_keys=True, default=str
        )
    else:
        source_text = evidence_payload.get("original_notes") if isinstance(evidence_payload, dict) else None
        if not isinstance(source_text, str) or not source_text.strip():
            quick_check_in = evidence_payload.get("quick_check_in") if isinstance(evidence_payload, dict) else None
            source_text = json.dumps(quick_check_in, ensure_ascii=False, sort_keys=True, default=str) if isinstance(quick_check_in, dict) else None
    if (
        (not isinstance(source_text, str) or not source_text.strip())
        and not evidence_payload_is_json
        and isinstance(evidence.source_text, str)
        and evidence.source_text.strip()
    ):
        source_text = evidence.source_text
    if not isinstance(source_text, str) or not source_text.strip():
        try:
            event_detail = json.loads(event.description or "{}")
        except (TypeError, ValueError):
            event_detail = {}
        if isinstance(event_detail, dict):
            source_text = event_detail.get("notes") or json.dumps(
                event_detail, ensure_ascii=False, sort_keys=True, default=str
            )
    if not isinstance(source_text, str) or not source_text.strip():
        raise ValueError("daily_capture_source_text_missing")
    source_text = source_text[:12_000]
    candidate_source_text = _daily_capture_candidate_source_text(
        original_capture=original_capture,
        evidence_payload=evidence_payload,
        evidence_payload_is_json=evidence_payload_is_json,
        natural_language_update=natural_language_update,
        fallback_source_text=source_text,
    )[:12_000]
    candidate_extraction_not_required = not candidate_source_text

    analysis = db.query(CaptureAnalysis).filter(
        CaptureAnalysis.person_id == person_id,
        CaptureAnalysis.caregiver_id == caregiver_id,
        CaptureAnalysis.source_event_id == event_id,
        CaptureAnalysis.source_evidence_id == evidence_id,
    ).order_by(CaptureAnalysis.created_at.desc()).with_for_update().first()
    if analysis is None:
        analysis = CaptureAnalysis(
            person_id=person_id,
            caregiver_id=caregiver_id,
            source_event_id=event_id,
            source_evidence_id=evidence_id,
            source_text=source_text,
            extraction_status="processing",
            candidates={"observations": [], "open_questions": []},
            review_history=[],
            execution_status={
                "source_preservation": "verified",
                "evidence": "verified",
                "extraction": "processing",
                "assessment": "pending",
                "review": "not_required",
                "reconciliation": "pending",
                "longitudinal_retrieval": "not_verified",
            },
        )
        db.add(analysis)
        reuse_persisted_candidates = False
    else:
        if analysis.source_text != source_text:
            raise ValueError("daily_capture_analysis_source_mismatch")
        # Extraction is a one-time interpretation of an immutable source.
        # A retry must resume reconciliation from the saved interpretation;
        # re-running the model can replace a caregiver's correction/decision.
        reuse_persisted_candidates = _should_reuse_daily_capture_candidates(analysis)
        if not reuse_persisted_candidates:
            analysis.extraction_status = "processing"
            analysis.execution_status = {
                **(analysis.execution_status or {}),
                "source_preservation": "verified",
                "evidence": "verified",
                "extraction": "processing",
                "assessment": "pending",
                "review": "not_required",
                "reconciliation": "pending",
                "longitudinal_retrieval": "not_verified",
            }
    db.commit()
    db.refresh(analysis)
    analysis_id = str(analysis.id)
    # refresh() starts a new read transaction. Release it before the potentially
    # slow external inference call below; otherwise an idle transaction can keep
    # source/job locks alive and block subsequent Daily Care retries.
    db.rollback()

    test_inference_bypass = _should_bypass_qwen_inference()
    if reuse_persisted_candidates:
        # Keep the caregiver-reviewed extraction byte-for-byte at the candidate
        # level. Reconciliation retries must never reset accepted, rejected, or
        # corrected suggestions to pending review.
        candidates = dict(analysis.candidates)
    elif quick_check_in_capture or candidate_extraction_not_required or test_inference_bypass:
        # Structured fields already have deterministic source-grounded capture.
        # Only a caregiver-authored free-text note needs model candidate review;
        # never send the full JSON metadata envelope to the model. In deterministic
        # CI mode, skip model-only extraction without manufacturing model output.
        # Reconciliation of saved event/evidence continues independently.
        candidates = {"observations": [], "open_questions": []}
    else:
        candidates = await asyncio.to_thread(
            extract_review_candidates,
            candidate_source_text,
            source_event_id=event_id,
            source_evidence_id=evidence_id,
            workflow_id=workflow,
            audit_context={
                "person_id": person_id,
                "caregiver_id": caregiver_id,
                "job_id": job_id,
                "source_event_ids": [event_id],
                "source_evidence_ids": [evidence_id],
            },
        )
        if not isinstance(candidates, dict) or not isinstance(candidates.get("observations"), list):
            raise ValueError("daily_capture_extraction_invalid")
        candidates = dict(candidates)
        if candidate_source_text:
            candidates = supplement_source_grounded_daily_observations(candidate_source_text, candidates)
    caregiver_profile = db.query(Caregiver).filter(
        Caregiver.id == caregiver_id,
        Caregiver.person_id == person_id,
    ).first()
    if not isinstance(candidates.get("source_attribution"), dict):
        candidates["source_attribution"] = build_source_attribution_suggestions(
            candidate_source_text or source_text,
            reference_at=event.recorded_at,
            caregiver_timezone=caregiver_profile.timezone if caregiver_profile else None,
            timezone_configured=bool(caregiver_profile and caregiver_profile.timezone_configured),
        )
    if not reuse_persisted_candidates:
        candidates["observations"] = [
            {
                **item,
                "review_status": "pending_review",
            }
            for item in candidates["observations"]
            if isinstance(item, dict)
        ]
    if natural_language_update:
        # A free-form update preserves the caregiver's report as reported
        # evidence; model-generated questions must not create extra work.
        candidates["open_questions"] = []
    elif not isinstance(candidates.get("open_questions"), list):
        candidates["open_questions"] = []

    current_job = db.query(QwenBackgroundJob).filter(
        QwenBackgroundJob.id == job_id,
        QwenBackgroundJob.person_id == person_id,
        QwenBackgroundJob.caregiver_id == caregiver_id,
    ).populate_existing().with_for_update().first()
    if (
        current_job is None
        or current_job.status == "cancelled"
        or not _qwen_job_lease_matches(current_job, lease_state)
    ):
        db.rollback()
        return True

    event = db.query(CareEvent).filter(
        CareEvent.id == event_id,
        CareEvent.person_id == person_id,
        CareEvent.created_by_caregiver_id == caregiver_id,
    ).first()
    # Serialize projections for the same evidence row. A retry can be
    # delivered as a distinct job after a worker crash; locking the source
    # prevents two jobs from both passing the observation de-duplication check
    # and inserting duplicate source-span observations concurrently.
    evidence = db.query(Evidence).filter(
        Evidence.id == evidence_id,
        Evidence.person_id == person_id,
        Evidence.uploaded_by_caregiver_id == caregiver_id,
    ).populate_existing().with_for_update().first()
    if event is None or evidence is None or getattr(evidence, "evidence_status", None) == "deleted_by_caregiver":
        current_job.status = "cancelled"
        current_job.error_code = "daily_capture_source_deleted"
        current_job.locked_at = None
        db.add(QwenJobEvent(
            job_id=current_job.id,
            person_id=current_job.person_id,
            caregiver_id=current_job.caregiver_id,
            event_type="daily_capture_source_cancelled",
            from_status="processing",
            to_status="cancelled",
            error_code=current_job.error_code,
            metadata_json={"source_event_id": event_id, "source_evidence_id": evidence_id},
        ))
        db.commit()
        return True

    if not _require_worker_permission_or_cancel(db, job, "add_evidence", lease_state):
        return True

    candidate_count = len(candidates["observations"])
    if natural_language_update:
        # Preserve only source-grounded caregiver reports as observations. They
        # remain reported/uncertain evidence, not accepted care assertions. The
        # extracted candidate still requires explicit caregiver review before
        # it can become a reviewed assertion in the Care Record.
        observation_count = persist_source_grounded_daily_observations(
            db,
            person_id=person_id,
            caregiver_id=caregiver_id,
            evidence_id=evidence_id,
            source_event_id=event_id,
            source_text=source_text,
            candidates=candidates,
            reported_at=event.recorded_at,
            occurred_at=event.occurred_at,
            occurred_at_precision=event.occurred_at_precision,
            occurred_at_timezone=event.occurred_at_timezone,
        )
        db.flush()
        persisted_observation_count = db.query(EvidenceObservation.id).filter(
            EvidenceObservation.person_id == person_id,
            EvidenceObservation.evidence_id == evidence_id,
            EvidenceObservation.extraction_run_id == event_id,
        ).count()
        if persisted_observation_count < observation_count:
            raise RuntimeError("daily_capture_observation_persistence_not_verified")
        observation_count = persisted_observation_count
        db.commit()
        current_job = db.query(QwenBackgroundJob).filter(
            QwenBackgroundJob.id == job_id,
            QwenBackgroundJob.person_id == person_id,
            QwenBackgroundJob.caregiver_id == caregiver_id,
        ).populate_existing().with_for_update().first()
        if (
            current_job is None
            or current_job.status == "cancelled"
            or not _qwen_job_lease_matches(current_job, lease_state)
        ):
            db.rollback()
            return True
    else:
        observation_count = 0
        questions = candidates.get("open_questions") or []
        if questions:
            persist_source_clarification_questions(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                source_kind="daily_capture_extraction",
                source_record_type="care_event",
                source_record_id=event_id,
                evidence_ids=[evidence_id],
                questions=questions,
            )
    logger.info(
        "Daily Care extraction projected workflow=%s job_id=%s capture_mode=%s "
        "candidate_count=%s observation_count=%s source_text_length=%s",
        workflow,
        job_id,
        capture_mode,
        candidate_count,
        observation_count,
        len(source_text),
    )
    model_extraction_skipped = quick_check_in_capture or candidate_extraction_not_required or test_inference_bypass
    if reuse_persisted_candidates:
        prior_execution = analysis.execution_status if isinstance(analysis.execution_status, dict) else {}
        extraction_status = analysis.extraction_status
        assessment_status = prior_execution.get("assessment") or (
            "available" if candidate_count else "not_applicable"
        )
        review_status = prior_execution.get("review") or (
            "required" if any(
                isinstance(item, dict) and item.get("review_status", "pending_review")
                in {"pending_review", "corrected_pending_approval", "corrected_by_caregiver"}
                for item in candidates.get("observations", [])
            ) else "completed" if candidate_count else "not_required"
        )
    else:
        extraction_status = "not_applicable" if model_extraction_skipped else "available"
        assessment_status = "not_applicable" if model_extraction_skipped else (
            "available" if candidate_count else "not_applicable"
        )
        review_status = "required" if candidate_count and not model_extraction_skipped else "not_required"

    # Commit the extraction/assessment receipt before derived reconciliation.
    # If reconciliation or LCR projection later fails, the caregiver's original
    # report, extracted source-grounded observations, and successful extraction
    # must remain distinguishable from the failed downstream stage.
    analysis = db.query(CaptureAnalysis).filter(
        CaptureAnalysis.id == analysis_id,
        CaptureAnalysis.person_id == person_id,
        CaptureAnalysis.caregiver_id == caregiver_id,
        CaptureAnalysis.source_event_id == event_id,
        CaptureAnalysis.source_evidence_id == evidence_id,
    ).populate_existing().with_for_update().first()
    if analysis is None:
        raise RuntimeError("daily_capture_analysis_disappeared_before_reconciliation")
    analysis.candidates = candidates
    analysis.extraction_status = extraction_status
    analysis.execution_status = {
        "source_preservation": "verified",
        "evidence": "verified",
        "extraction": extraction_status,
        "assessment": assessment_status,
        "review": review_status,
        "reconciliation": "pending",
        "longitudinal_retrieval": "not_verified",
        "projection": "not_verified",
    }
    db.add(analysis)
    db.commit()

    if not _require_worker_permission_or_cancel(db, job, "add_evidence", lease_state):
        return True

    reconciliation = execute_care_continuity_reconciliation(
        db,
        person_id,
        workflow="daily_care_entry",
        source_caregiver_id=caregiver_id,
        source_event_id=event_id,
        source_evidence_id=evidence_id,
        reconcile_lcr=True,
        stage_statuses={
            "extraction": extraction_status,
            "assessment": assessment_status,
            "review": review_status,
        },
        request_id=(
            str(job_context.get("originating_request_id"))
            if isinstance(job_context, dict) and job_context.get("originating_request_id")
            else None
        ),
    )

    # Commit the canonical evidence/change reconciliation and release source
    # row locks before model-backed Delta inference. The Delta Engine opens its
    # own session and revalidates the source snapshot immediately before save.
    # Lease renewal is owned exclusively by _maintain_qwen_job_lease.
    # Committing the reconciliation releases row locks; changing locked_at here
    # would invalidate the heartbeat's compare-and-swap ownership token.
    db.commit()
    if quick_check_in_capture:
        delta_reconciliation = {"status": "not_applicable"}
    else:
        delta_reconciliation = await asyncio.to_thread(
            _reconcile_daily_capture_delta,
            person_id=person_id,
            caregiver_id=caregiver_id,
            source_event_id=event_id,
            source_evidence_id=evidence_id,
        )
    current_job = (
        db.query(QwenBackgroundJob)
        .filter(QwenBackgroundJob.id == job_id)
        .with_for_update()
        .first()
    )
    if (
        current_job is None
        or current_job.status != "processing"
        or not _qwen_job_lease_matches(current_job, lease_state)
    ):
        db.rollback()
        return True
    logger.info(
        "Daily Care Delta reconciliation finished job=%s person=%s event=%s status=%s run_id=%s",
        job_id,
        person_id,
        event_id,
        delta_reconciliation.get("status", "failed"),
        delta_reconciliation.get("run_id"),
    )

    projection_query_parts = [str(event.title or "")]
    if isinstance(original_capture, dict):
        preferred_capture_fields = ("notes", "summary", "description", "observations", "observation", "details", "care_notes")
        for field in preferred_capture_fields:
            value = original_capture.get(field)
            if isinstance(value, str) and value.strip():
                projection_query_parts.append(value.strip())
            elif isinstance(value, (dict, list)):
                projection_query_parts.append(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str))
        for field, value in original_capture.items():
            if field in preferred_capture_fields or field in {
                "capture_kind", "capture_idempotency_key", "capture_request_fingerprint",
                "request_fingerprint", "idempotency_key",
            }:
                continue
            if isinstance(value, str) and value.strip():
                projection_query_parts.append(value.strip())
            elif isinstance(value, (dict, list)):
                projection_query_parts.append(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str))
            elif isinstance(value, (int, float, bool)):
                projection_query_parts.append(str(value))
    else:
        projection_query_parts.append(source_text)
    # Search with caregiver-entered content, not the JSON metadata envelope.
    # The first terms drive the bounded lexical query; metadata keys such as
    # capture_kind/idempotency_key must not crowd out the actual care report.
    projection_query = " ".join(part for part in projection_query_parts if part)[:1000]
    lcr_context = build_lcr_context(
        db,
        person_id,
        caregiver_id=caregiver_id,
        query=projection_query,
        limit_per_source=50,
    )
    # build_lcr_context returns named source collections under "sources";
    # checking a nonexistent top-level "events" key would make every queued
    # Daily Care job fail its projection gate after the LCR write had succeeded.
    projected_sources = lcr_context.get("sources", {})
    projected_event_rows = (
        projected_sources.get("events", {}).get("items", [])
        if isinstance(projected_sources, dict) else []
    )
    projected_evidence_rows = (
        projected_sources.get("evidence", {}).get("items", [])
        if isinstance(projected_sources, dict) else []
    )
    projected_observation_rows = (
        projected_sources.get("evidence_observations", {}).get("items", [])
        if isinstance(projected_sources, dict) else []
    )
    projected_event = next(
        (row for row in projected_event_rows if str(row.get("id")) == str(event_id)),
        None,
    )
    projected_evidence = next(
        (row for row in projected_evidence_rows if str(row.get("id")) == str(evidence_id)),
        None,
    )
    event_links_evidence = bool(
        projected_event
        and str(evidence_id) in {str(value) for value in (projected_event.get("evidence_ids") or [])}
    )
    evidence_has_correct_author = bool(
        projected_evidence
        and str(projected_evidence.get("uploaded_by_caregiver_id")) == str(caregiver_id)
    )
    # Free-form Daily Care reports are projected as source-grounded observation
    # rows, not accepted clinical assertions. Verify those exact persisted
    # observation IDs through the same LCR retrieval source used by the UI and
    # Companion; event/evidence visibility alone is not enough.
    persisted_observation_ids = {
        str(row[0])
        for row in db.query(EvidenceObservation.id).filter(
            EvidenceObservation.person_id == person_id,
            EvidenceObservation.evidence_id == evidence_id,
            EvidenceObservation.extraction_run_id == event_id,
        ).all()
    } if natural_language_update else set()
    projected_observation_ids = {
        str(row.get("id"))
        for row in projected_observation_rows
        if isinstance(row, dict) and row.get("id") is not None
    }
    observations_retrieved = persisted_observation_ids.issubset(projected_observation_ids)
    projection_status = (
        "verified"
        if (
            projected_event and projected_evidence and event_links_evidence
            and evidence_has_correct_author and observations_retrieved
        )
        else "not_verified"
    )
    if projection_status != "verified":
        raise RuntimeError("daily_capture_lcr_projection_or_evidence_lineage_not_verified")

    analysis = db.query(CaptureAnalysis).filter(
        CaptureAnalysis.id == analysis_id,
        CaptureAnalysis.person_id == person_id,
        CaptureAnalysis.caregiver_id == caregiver_id,
    ).populate_existing().with_for_update().first()
    if analysis is None:
        raise RuntimeError("daily_capture_analysis_disappeared")
    analysis.candidates = candidates
    analysis.extraction_status = extraction_status
    delta_status = str(delta_reconciliation.get("status") or "failed")
    longitudinal_processing_status = (
        "not_applicable"
        if delta_status == "not_applicable"
        else "completed"
        if delta_status == "completed"
        else "incomplete"
    )
    analysis.execution_status = {
        "source_preservation": "verified",
        "evidence": "verified",
        "extraction": extraction_status,
        "assessment": assessment_status,
        "review": review_status,
        "reconciliation": "completed",
        "longitudinal_retrieval": "verified" if projection_status == "verified" else "unavailable",
        "projection": projection_status,
        "source_observations_expected": len(persisted_observation_ids),
        "source_observations_retrieved": len(persisted_observation_ids & projected_observation_ids),
        # This coordinator returns a transaction receipt, not a persisted run ID.
        # Persist its actual contract/stage evidence rather than a nullable fake ID.
        "reconciliation_receipt": {
            "contract_version": reconciliation.get("contract_version"),
            "workflow": reconciliation.get("workflow"),
            "transaction_owner": reconciliation.get("transaction_owner"),
            "stages": reconciliation.get("stages") if isinstance(reconciliation.get("stages"), dict) else {},
        },
        "delta_reconciliation": delta_status,
        "delta_run_id": delta_reconciliation.get("run_id"),
        "delta_reconciliation_error_code": delta_reconciliation.get("error_code"),
        "longitudinal_processing": longitudinal_processing_status,
        "longitudinal_processing_error": delta_reconciliation.get("error_code"),
    }
    current_job.result_text = json.dumps({
        "analysis_id": analysis.id,
        "source_event_id": event_id,
        "source_evidence_id": evidence_id,
        "extraction_status": extraction_status,
        "candidate_count": candidate_count,
        "observation_count": observation_count,
        "review_required": review_status == "required",
        "capture_mode": "structured_quick_check_in" if quick_check_in_capture else (capture_mode or "legacy_natural_language_update"),
        "assessment_status": assessment_status,
        "reconciliation_status": "completed",
        "projection_status": projection_status,
        "source_observations_expected": len(persisted_observation_ids),
        "source_observations_retrieved": len(persisted_observation_ids & projected_observation_ids),
        "delta_reconciliation_status": delta_status,
        "delta_run_id": delta_reconciliation.get("run_id"),
        "delta_reconciliation_error_code": delta_reconciliation.get("error_code"),
        "delta_engine_output_persisted": delta_status == "completed",
        "longitudinal_processing_status": longitudinal_processing_status,
        "longitudinal_processing_error": delta_reconciliation.get("error_code"),
        "model_output_written_to_lcr": False,
        "source_grounded_observations_projected": observation_count,
    }, ensure_ascii=False, sort_keys=True)
    if delta_status == "skipped":
        current_job.status = "cancelled"
        current_job.error_code = str(delta_reconciliation.get("error_code") or "daily_capture_source_unavailable")[:48]
        current_job.completed_at = None
        current_job.locked_at = None
        analysis.execution_status = {
            **(analysis.execution_status or {}),
            "longitudinal_processing": "cancelled",
            "longitudinal_processing_error": current_job.error_code,
        }
        _merge_daily_capture_job_result(current_job, {
            "delta_reconciliation_status": "skipped",
            "longitudinal_processing_status": "cancelled",
            "longitudinal_processing_error": current_job.error_code,
        })
        db.add(QwenJobEvent(
            job_id=current_job.id, person_id=current_job.person_id, caregiver_id=current_job.caregiver_id,
            event_type="daily_capture_delta_retry_cancelled",
            from_status="processing", to_status="cancelled",
            error_code=current_job.error_code,
            metadata_json={"source_event_id": event_id, "source_evidence_id": evidence_id},
        ))
        db.commit()
        return True

    if delta_status != "completed" and delta_status != "not_applicable":
        # Preserve extraction and source projections; retry only Delta using the
        # immutable event/evidence references already stored on this job.
        current_job.workflow = "daily_capture_delta_reconciliation"
        # Retry budget belongs to the Delta stage, not earlier extraction
        # attempts. The initial Delta attempt has already run once.
        current_job.attempt_count = 1
        current_job.status = "queued"
        current_job.available_at = datetime.now(timezone.utc) + timedelta(seconds=15)
        current_job.completed_at = None
        current_job.error_code = str(delta_reconciliation.get("error_code") or "daily_capture_delta_reconciliation_failed")[:48]
        current_job.locked_at = None
        analysis.execution_status = {
            **(analysis.execution_status or {}),
            "longitudinal_processing": "retrying" if current_job.status == "queued" else "failed",
        }
        _merge_daily_capture_job_result(current_job, {
            "delta_reconciliation_status": "failed",
            "delta_reconciliation_error_code": current_job.error_code,
            "longitudinal_processing_status": "retrying" if current_job.status == "queued" else "failed",
            "longitudinal_processing_error": current_job.error_code,
        })
        db.add(QwenJobEvent(
            job_id=current_job.id, person_id=current_job.person_id, caregiver_id=current_job.caregiver_id,
            event_type="daily_capture_delta_retry_queued",
            from_status="processing", to_status=current_job.status,
            error_code=current_job.error_code,
            metadata_json={
                "source_event_id": event_id, "source_evidence_id": evidence_id,
                "analysis_id": str(analysis.id), "attempt": current_job.attempt_count,
            },
        ))
        db.commit()
        return True

    current_job.status = "completed"
    current_job.completed_at = datetime.now(timezone.utc)
    current_job.locked_at = None
    current_job.error_code = None
    db.add(QwenJobEvent(
        job_id=current_job.id,
        person_id=current_job.person_id,
        caregiver_id=current_job.caregiver_id,
        event_type="daily_capture_extraction_completed",
        from_status="processing",
        to_status="completed",
        metadata_json={
            "source_event_id": event_id,
            "source_evidence_id": evidence_id,
            "analysis_id": analysis.id,
            "candidate_count": candidate_count,
            "observation_count": observation_count,
            "review_required": review_status == "required",
            "capture_mode": "structured_quick_check_in" if quick_check_in_capture else (capture_mode or "legacy_natural_language_update"),
            "projection_status": projection_status,
            "delta_reconciliation_status": delta_status,
            "delta_run_id": delta_reconciliation.get("run_id"),
            "delta_reconciliation_error_code": delta_reconciliation.get("error_code"),
            "delta_engine_output_persisted": delta_status == "completed",
            "longitudinal_processing_status": longitudinal_processing_status,
            "longitudinal_processing_error": delta_reconciliation.get("error_code"),
            "model_output_written_to_lcr": False,
            "source_grounded_observations_projected": observation_count,
        },
    ))
    db.commit()
    return True


def _qwen_job_lease_matches(job, lease_state: dict) -> bool:
    """Read lease ownership consistently with the heartbeat thread."""
    if job is None:
        return False
    lock = lease_state.get("_lock")
    if lock is None:
        return not lease_state.get("lost") and job.locked_at == lease_state.get("locked_at")
    with lock:
        return not lease_state.get("lost") and job.locked_at == lease_state.get("locked_at")

def _qwen_job_lease_lost(lease_state: dict) -> bool:
    lock = lease_state.get("_lock")
    if lock is None:
        return bool(lease_state.get("lost"))
    with lock:
        return bool(lease_state.get("lost"))


def _refresh_qwen_job_lease_once(
    job_id: str,
    person_id: str,
    caregiver_id: str,
    *,
    expected_locked_at: datetime,
    lease_state: dict,
    now: datetime | None = None,
) -> bool:
    """Renew the exact lease instance and publish its timestamp atomically."""
    lease_db = SessionLocal()
    lock = lease_state["_lock"]
    try:
        with lock:
            if lease_state.get("lost") or lease_state.get("locked_at") != expected_locked_at:
                return False
        refreshed_at = now or datetime.now(timezone.utc)
        updated = lease_db.query(QwenBackgroundJob).filter(
            QwenBackgroundJob.id == job_id,
            QwenBackgroundJob.person_id == person_id,
            QwenBackgroundJob.caregiver_id == caregiver_id,
            QwenBackgroundJob.status == "processing",
            QwenBackgroundJob.locked_at == expected_locked_at,
        ).update(
            {QwenBackgroundJob.locked_at: refreshed_at},
            synchronize_session=False,
        )
        lease_db.commit()
        with lock:
            if updated == 1 and not lease_state.get("lost") and lease_state.get("locked_at") == expected_locked_at:
                # Publish after commit. Do not hold the state lock while waiting
                # on PostgreSQL: processing transactions may lock this same row.
                lease_state["locked_at"] = refreshed_at
                return True
            lease_state["lost"] = True
            return False
    except Exception:
        lease_db.rollback()
        with lock:
            lease_state["lost"] = True
        logger.exception("Could not refresh durable worker lease for job %s", job_id)
        return False
    finally:
        lease_db.close()


async def _maintain_qwen_job_lease(
    job_id: str,
    person_id: str,
    caregiver_id: str,
    lease_state: dict,
    *,
    interval_seconds: float = 60,
) -> None:
    """Renew this worker's lease; stop permanently if another worker reclaims it."""
    while True:
        await asyncio.sleep(interval_seconds)
        with lease_state["_lock"]:
            if lease_state.get("lost"):
                return
            expected_locked_at = lease_state.get("locked_at")
        if not isinstance(expected_locked_at, datetime):
            with lease_state["_lock"]:
                lease_state["lost"] = True
            return
        lease_alive = await asyncio.to_thread(
            _refresh_qwen_job_lease_once,
            job_id,
            person_id,
            caregiver_id,
            expected_locked_at=expected_locked_at,
            lease_state=lease_state,
        )
        if not lease_alive:
            return


def _run_qwen_support_assist(payload, request):
    """Await the async assistant in an isolated worker thread and DB session."""
    from app.api.collaboration import qwen_support_assist

    inference_db = SessionLocal()
    try:
        # This function is invoked through asyncio.to_thread, so the worker
        # thread has no running event loop. Await the FastAPI coroutine instead
        # of persisting an un-awaited coroutine object as the model result.
        return asyncio.run(qwen_support_assist(payload, request, inference_db))
    finally:
        inference_db.close()




def _mark_document_intake_failure(
    db,
    job: QwenBackgroundJob,
    error_code: str,
) -> int:
    """Persist a truthful failed extraction state for unfinished document sources."""
    try:
        evidence_ids = json.loads(job.evidence_ids_json or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        evidence_ids = []
    evidence_ids = list(dict.fromkeys(
        value for value in evidence_ids
        if isinstance(value, str) and value.strip()
    )) if isinstance(evidence_ids, list) else []
    if not evidence_ids:
        return 0
    from app.models.capture_analysis import CaptureAnalysis

    analyses = db.query(CaptureAnalysis).filter(
        CaptureAnalysis.person_id == job.person_id,
        CaptureAnalysis.caregiver_id == job.caregiver_id,
        CaptureAnalysis.source_evidence_id.in_(evidence_ids),
    ).with_for_update().all()
    updated = 0
    for analysis in analyses:
        execution = dict(analysis.execution_status or {})
        if analysis.extraction_status != "available":
            analysis.extraction_status = "failed"
            execution["extraction"] = "failed"
        # Extraction and document understanding are separate stages. Preserve
        # verified text when downstream interpretation failed, while exposing
        # the terminal job failure independently.
        execution.update({
            "document_intake": "failed",
            "document_intake_error_code": str(error_code or "document_intake_failed")[:48],
        })
        analysis.execution_status = execution
        db.add(analysis)
        updated += 1
    return updated

async def process_one_qwen_job(job_id: str | None = None) -> bool:
    db = SessionLocal()
    job = None
    lease_state: dict | None = None
    lease_task: asyncio.Task | None = None
    try:
        # The API container can start while the deployment migration command is
        # still creating the queue table. Avoid querying it before its DDL commits;
        # the poll loop retries after its normal idle wait.
        schema = inspect(db.get_bind())
        if not schema.has_table("qwen_background_jobs") or not schema.has_table("qwen_job_events"):
            return False

        now = datetime.now(timezone.utc)
        # Recover a job left processing by a crashed worker after a 10-minute lease.
        stale_before = now - timedelta(minutes=10)
        job = (
            db.query(QwenBackgroundJob)
            .filter(
                or_(
                    QwenBackgroundJob.status == "queued",
                    (
                        (QwenBackgroundJob.status == "processing")
                        & or_(
                            QwenBackgroundJob.locked_at.is_(None),
                            QwenBackgroundJob.locked_at < stale_before,
                        )
                    ),
                ),
                QwenBackgroundJob.available_at <= now,
                *([QwenBackgroundJob.id == job_id] if job_id else []),
            )
            .order_by(QwenBackgroundJob.available_at.asc(), QwenBackgroundJob.created_at.asc())
            .with_for_update(skip_locked=True)
            .first()
        )
        if job is None:
            return False
        previous_status = job.status
        # A process can die after acquiring a lease but before its exception
        # handler records a retry. Reclaiming that stale lease consumes the
        # same bounded retry budget as an ordinary processing failure; without
        # this guard, repeated worker crashes can recycle one job forever.
        if previous_status == "processing" and int(job.attempt_count or 0) >= 3:
            job.status = "failed"
            job.locked_at = None
            job.error_code = "worker_crash_retry_exhausted"
            db.add(QwenJobEvent(
                job_id=job.id,
                person_id=job.person_id,
                caregiver_id=job.caregiver_id,
                event_type="job_failed_or_requeued",
                from_status="processing",
                to_status="failed",
                error_code=job.error_code,
                metadata_json={
                    "attempt": int(job.attempt_count or 0),
                    "reason": "worker_crash_retry_exhausted",
                    "written_to_lcr": False,
                    "originating_request_id": _job_originating_request_id(job),
                },
            ))
            if job.workflow == "document_intake":
                _mark_document_intake_failure(
                    db, job, "worker_crash_retry_exhausted"
                )
            if job.workflow in {"daily_capture_extraction", "daily_capture_delta_reconciliation"}:
                from app.models.capture_analysis import CaptureAnalysis
                try:
                    source_event_ids = json.loads(job.source_event_ids_json or "[]")
                except (TypeError, ValueError, json.JSONDecodeError):
                    source_event_ids = []
                if isinstance(source_event_ids, list) and source_event_ids:
                    analysis = db.query(CaptureAnalysis).filter(
                        CaptureAnalysis.person_id == job.person_id,
                        CaptureAnalysis.caregiver_id == job.caregiver_id,
                        CaptureAnalysis.source_event_id.in_([
                            value for value in source_event_ids if isinstance(value, str)
                        ] or ["__none__"]),
                    ).order_by(CaptureAnalysis.created_at.desc(), CaptureAnalysis.id.desc()).with_for_update().first()
                    if analysis is not None:
                        prior = dict(analysis.execution_status or {})
                        if job.workflow == "daily_capture_extraction":
                            extraction_state = prior.get("extraction", "processing")
                            assessment_state = prior.get("assessment", "pending")
                            extraction_complete = extraction_state in {"available", "not_applicable"}
                            assessment_complete = assessment_state in {"available", "not_applicable"}
                            analysis.extraction_status = (
                                analysis.extraction_status if extraction_complete else "failed"
                            )
                            analysis.execution_status = {
                                **prior,
                                "extraction": extraction_state if extraction_complete else "failed",
                                "assessment": assessment_state if assessment_complete else "failed",
                                "reconciliation": "not_completed",
                                "longitudinal_retrieval": "not_verified",
                                "projection": "not_verified",
                            }
                        else:
                            analysis.execution_status = {
                                **prior,
                                "delta_reconciliation": "failed",
                                "delta_reconciliation_error_code": job.error_code,
                                "longitudinal_processing": "failed",
                                "longitudinal_processing_error": job.error_code,
                            }
            db.commit()
            return True
        job.status = "processing"
        job.locked_at = now
        job.attempt_count = int(job.attempt_count or 0) + 1
        job.error_code = None
        db.add(QwenJobEvent(job_id=job.id, person_id=job.person_id, caregiver_id=job.caregiver_id, event_type="job_claimed", from_status=previous_status, to_status="processing", metadata_json={"attempt": job.attempt_count}))
        db.commit()
        db.refresh(job)
        lease_state = {"locked_at": job.locked_at, "lost": False, "_lock": threading.Lock()}
        lease_task = asyncio.create_task(
            _maintain_qwen_job_lease(
                str(job.id),
                str(job.person_id),
                str(job.caregiver_id),
                lease_state,
            )
        )

        if job.workflow == "daily_capture_extraction":
            completed = await _process_daily_capture_extraction(db, job, lease_state)
            if lease_state and _qwen_job_lease_lost(lease_state):
                db.rollback()
                return True
            return completed
        if job.workflow == "daily_capture_delta_reconciliation":
            completed = await _process_daily_capture_delta_reconciliation(db, job, lease_state)
            if lease_state and _qwen_job_lease_lost(lease_state):
                db.rollback()
                return True
            return completed

        # Document intake reuses this durable PostgreSQL queue so extraction and
        # review continue even if the caregiver closes the app after upload.
        # It creates source-bound CaptureAnalysis candidates only; it never
        # creates LCR assertions or a QwenModelOutput.
        if job.workflow == "document_intake":
            if not _require_worker_permission_or_cancel(
                db, job, "view_documents", lease_state
            ):
                return True
            evidence_ids = json.loads(job.evidence_ids_json or "[]")
            if not isinstance(evidence_ids, list) or not evidence_ids or len(evidence_ids) > 10:
                raise ValueError("document_intake_evidence_scope_invalid")
            completed = []
            job_id = str(job.id)
            person_id = str(job.person_id)
            caregiver_id = str(job.caregiver_id)
            for evidence_id in evidence_ids:
                if not isinstance(evidence_id, str) or not evidence_id.strip():
                    raise ValueError("document_intake_evidence_id_invalid")
                # Check ownership without holding a row lock across OCR/model
                # work. The lease heartbeat keeps the job alive; a caregiver
                # cancellation or a new lease holder must remain able to update it.
                current_job = db.query(QwenBackgroundJob).filter(
                    QwenBackgroundJob.id == job_id
                ).populate_existing().first()
                if (
                    current_job is None
                    or current_job.status == "cancelled"
                    or not _qwen_job_lease_matches(current_job, lease_state)
                ):
                    db.rollback()
                    return True
                db.rollback()
                if not _require_worker_permission_or_cancel(
                    db, current_job, "view_documents", lease_state
                ):
                    return True
                extraction, intelligence = await asyncio.to_thread(
                    _process_document_evidence,
                    evidence_id,
                    person_id,
                    caregiver_id,
                )
                if _qwen_job_lease_lost(lease_state):
                    db.rollback()
                    return True
                # Reacquire the job row only after OCR/model work. A caregiver
                # may have deleted the source or cancelled the job in flight.
                current_job = db.query(QwenBackgroundJob).filter(
                    QwenBackgroundJob.id == job_id
                ).populate_existing().with_for_update().first()
                if (
                    current_job is None
                    or current_job.status == "cancelled"
                    or not _qwen_job_lease_matches(current_job, lease_state)
                ):
                    db.rollback()
                    return True
                if not _require_worker_permission_or_cancel(
                    db, current_job, "view_documents", lease_state
                ):
                    return True
                job = current_job
                completed.append({
                    "evidence_id": evidence_id,
                    "analysis_id": extraction.get("analysis_id"),
                    "intelligence_status": intelligence.get("intelligence_status"),
                    "candidate_count": len(intelligence.get("observations") or []),
                    "processed_page_count": intelligence.get("processed_page_count"),
                    "total_page_count": intelligence.get("total_page_count"),
                    "unprocessed_page_numbers": intelligence.get("unprocessed_page_numbers") or [],
                })
                pending_pages = intelligence.get("unprocessed_page_numbers") or []
                retryable_pages = extraction.get("retryable_page_numbers") or []
                retry_exhausted_pages = extraction.get("retry_exhausted_page_numbers") or []
                if retryable_pages:
                    # Retry only transient OCR failures, with increasing delay.
                    # Page attempts are persisted with the extraction, so a
                    # worker restart cannot reset the retry budget.
                    page_attempts = extraction.get("page_retry_attempts") or {}
                    latest_page_attempt = max(
                        [int(page_attempts.get(str(page)) or 1) for page in retryable_pages],
                        default=1,
                    )
                    retry_delays = [3, 30, 300, 1800, 7200, 28800, 86400]
                    delay_seconds = retry_delays[min(max(latest_page_attempt - 1, 0), len(retry_delays) - 1)]
                    job.status = "queued"
                    job.attempt_count = 0
                    job.available_at = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
                    job.locked_at = None
                    job.error_code = None
                    job.result_text = json.dumps(completed)
                    db.add(QwenJobEvent(
                        job_id=job.id,
                        person_id=job.person_id,
                        caregiver_id=job.caregiver_id,
                        event_type="document_intake_page_retry_scheduled",
                        from_status="processing",
                        to_status="queued",
                        metadata_json={
                            "source_evidence_id": evidence_id,
                            "retryable_page_numbers": retryable_pages,
                            "retry_exhausted_page_numbers": retry_exhausted_pages,
                            "page_retry_attempts": page_attempts,
                            "retry_delay_seconds": delay_seconds,
                            "unprocessed_page_numbers": pending_pages,
                            "written_to_lcr": False,
                            "originating_request_id": _job_originating_request_id(job),
                        },
                    ))
                    db.commit()
                    return True
                exhausted_page_keys = {str(page) for page in retry_exhausted_pages}
                remaining_window_pages = [
                    page for page in pending_pages
                    if str(page) not in exhausted_page_keys
                ]
                if pending_pages and not retryable_pages and remaining_window_pages:
                    # A bounded page window is unfinished work, not a completed
                    # document and not an OCR failure. Keep processing later
                    # windows even when an earlier page has exhausted its retry
                    # budget; the document remains incomplete until every
                    # other page has been processed.
                    job.status = "queued"
                    job.attempt_count = 0
                    job.available_at = datetime.now(timezone.utc)
                    job.locked_at = None
                    job.error_code = None
                    job.result_text = json.dumps(completed)
                    db.add(QwenJobEvent(
                        job_id=job.id,
                        person_id=job.person_id,
                        caregiver_id=job.caregiver_id,
                        event_type="document_intake_page_window_completed",
                        from_status="processing",
                        to_status="queued",
                        metadata_json={
                            "source_evidence_id": evidence_id,
                            "processed_page_count": intelligence.get("processed_page_count"),
                            "total_page_count": intelligence.get("total_page_count"),
                            "unprocessed_page_numbers": pending_pages,
                            "retry_exhausted_page_numbers": retry_exhausted_pages,
                            "remaining_window_page_numbers": remaining_window_pages,
                            "written_to_lcr": False,
                            "originating_request_id": _job_originating_request_id(job),
                        },
                    ))
                    db.commit()
                    return True
                if retry_exhausted_pages:
                    job.status = "failed"
                    job.error_code = "document_page_retry_exhausted"
                    job.locked_at = None
                    job.result_text = json.dumps(completed)
                    db.add(QwenJobEvent(
                        job_id=job.id,
                        person_id=job.person_id,
                        caregiver_id=job.caregiver_id,
                        event_type="document_intake_page_retry_exhausted",
                        from_status="processing",
                        to_status="failed",
                        error_code=job.error_code,
                        metadata_json={
                            "source_evidence_id": evidence_id,
                            "retry_exhausted_page_numbers": retry_exhausted_pages,
                            "unprocessed_page_numbers": pending_pages,
                            "written_to_lcr": False,
                            "originating_request_id": _job_originating_request_id(job),
                        },
                    ))
                    db.commit()
                    return True
                # Release the post-OCR row lock before beginning the next
                # document's potentially long-running extraction.
                db.rollback()
            current_job = db.query(QwenBackgroundJob).filter(
                QwenBackgroundJob.id == job_id
            ).populate_existing().with_for_update().first()
            if (
                current_job is None
                or current_job.status == "cancelled"
                or not _qwen_job_lease_matches(current_job, lease_state)
            ):
                db.rollback()
                return True
            job = current_job
            job.status = "completed"
            job.workflow = "document_intake"
            job.result_text = json.dumps(completed)
            job.completed_at = datetime.now(timezone.utc)
            job.locked_at = None
            job.error_code = None
            db.add(QwenJobEvent(
                job_id=job.id,
                person_id=job.person_id,
                caregiver_id=job.caregiver_id,
                event_type="document_intake_completed",
                from_status="processing",
                to_status="completed",
                metadata_json={
                    "source_evidence_ids": evidence_ids,
                    "analysis_count": len(completed),
                    "review_required": True,
                    "written_to_lcr": False,
                    "originating_request_id": _job_originating_request_id(job),
                },
            ))
            db.commit()
            return True

        if not _require_worker_permission_or_cancel(db, job, "view_lcr", lease_state):
            return True
        workflow = await _classify_task(
            job.task_text,
            job.context_text or "",
            audit_context={
                "request_id": _job_originating_request_id(job),
                "person_id": str(job.person_id),
                "caregiver_id": str(job.caregiver_id),
                "job_id": str(job.id),
            },
        )
        # Classification is model output too. A reclaimed worker must not
        # overwrite the workflow selected by the current lease holder.
        current_job = db.query(QwenBackgroundJob).filter(
            QwenBackgroundJob.id == job.id,
            QwenBackgroundJob.person_id == job.person_id,
            QwenBackgroundJob.caregiver_id == job.caregiver_id,
        ).populate_existing().with_for_update().first()
        if lease_state is None:
            db.rollback()
            return True
        with lease_state["_lock"]:
            expected_locked_at = lease_state.get("locked_at")
            lease_lost = lease_state.get("lost")
        if (
            current_job is None
            or current_job.status != "processing"
            or current_job.locked_at != expected_locked_at
            or lease_lost
        ):
            db.rollback()
            return True
        current_job.workflow = workflow
        db.commit()
        job = current_job

        # Import only after app initialization to avoid a router/worker import cycle.
        from app.api.collaboration import QwenAssistRequest

        text = job.task_text.strip()
        if (job.context_text or "").strip():
            text += "\n\nContext supplied with this request (may be an unsaved draft; do not claim it is saved):\n" + job.context_text.strip()[:3000]
        payload = QwenAssistRequest(
            workflow=workflow,
            text=text[:7900],
            evidence_ids=json.loads(job.evidence_ids_json or "[]"),
            appointment_id=job.appointment_id,
        )
        fake_request = SimpleNamespace(
            state=SimpleNamespace(scoped_person_id=job.person_id, scoped_caregiver_id=job.caregiver_id)
        )
        # qwen_support_assist is an async FastAPI handler. Await it in an
        # isolated worker thread and session so live inference cannot block
        # lease renewal or share a SQLAlchemy Session across threads.
        result = await asyncio.to_thread(_run_qwen_support_assist, payload, fake_request)
        # Do not persist an answer from a worker whose exact lease was reclaimed.
        if lease_state and _qwen_job_lease_lost(lease_state):
            db.rollback()
            return True
        # The source may have been deleted while inference was running. A
        # cancelled job must never persist a derived answer after that deletion.
        current_job = db.query(QwenBackgroundJob).filter(
            QwenBackgroundJob.id == job.id
        ).populate_existing().with_for_update().first()
        if (
            current_job is None
            or current_job.status == "cancelled"
            or not _qwen_job_lease_matches(current_job, lease_state)
        ):
            db.rollback()
            return True
        try:
            require_caregiver_permission(
                db,
                str(current_job.person_id),
                str(current_job.caregiver_id),
                "view_lcr",
            )
        except HTTPException as exc:
            if exc.status_code not in {401, 403}:
                raise
            previous_status = current_job.status
            current_job.status = "cancelled"
            current_job.error_code = "caregiver_access_revoked"
            current_job.locked_at = None
            db.add(QwenJobEvent(
                job_id=current_job.id,
                person_id=current_job.person_id,
                caregiver_id=current_job.caregiver_id,
                event_type="job_cancelled",
                from_status=previous_status,
                to_status="cancelled",
                error_code="caregiver_access_revoked",
                metadata_json={"reason": "caregiver_access_revoked", "written_to_lcr": False},
            ))
            db.commit()
            return True
        job = current_job
        if result.get("ai_generated") is not True or result.get("provider_status") != "available":
            raise RuntimeError("Qwen background worker received a response without confirmed live inference")
        if result.get("grounding_status") != "backend_validation_passed":
            raise RuntimeError("Qwen background worker received a response without passed claim-grounding validation")
        model_name = str(result.get("model") or os.getenv("OLLAMA_MODEL") or "").strip()
        if not model_name:
            raise RuntimeError("Qwen background worker cannot persist an output without model identity")
        output = QwenModelOutput(
            job_id=job.id, person_id=job.person_id, caregiver_id=job.caregiver_id,
            workflow=result["workflow"], model_name=model_name, output_text=result["reply"],
            output_metadata={
                "inference_provider": "ollama",
                "model_name": model_name,
                "live_inference_confirmed": True,
                "persistence": "read_only_assistance",
                "written_to_lcr": False,
                "source_provenance_version": "qwen-source-records-v1",
                "source_document_analysis_ids": result.get("source_document_analysis_ids", []),
                "source_assertion_ids": result.get("source_assertion_ids", []),
                "source_lcr_context_ids": result.get("source_lcr_context_ids", []),
                "lcr_context_coverage": result.get("lcr_context_coverage"),
                "grounding_status": result.get("grounding_status"),
                "response_origin": result.get("response_origin"),
                "response_mode": result.get("response_mode"),
                "source_appointment_ids": result.get("source_appointment_ids", []),
                "source_handoff_ids": result.get("source_handoff_ids", []),
                "source_notification_ids": result.get("source_notification_ids", []),
                "source_freshness_assessment_ids": result.get("source_freshness_assessment_ids", []),
                "source_freshness_status": result.get("source_freshness_status", "not_applicable"),
                "claim_provenance": result.get("claim_provenance", {}),
            },
            source_event_ids_json=json.dumps(result.get("source_event_ids", [])),
            source_evidence_ids_json=json.dumps(result.get("source_evidence_ids", [])),
            review_status="pending_review", review_required=True, written_to_lcr=False,
        )
        db.add(output)
        db.flush()
        db.add(QwenSafetyEvaluation(
            output_id=output.id, job_id=job.id, person_id=job.person_id,
            caregiver_id=job.caregiver_id, risk_class="unassessed",
            decision="review_required", human_review_required=True,
            violations_json=[], policy_references_json=[],
        ))
        job.result_text = None
        job.workflow = result["workflow"]
        job.source_event_ids_json = json.dumps(result.get("source_event_ids", []))
        job.source_evidence_ids_json = json.dumps(result.get("source_evidence_ids", []))
        job.status = "completed"
        job.completed_at = datetime.now(timezone.utc)
        job.locked_at = None
        job.error_code = None
        db.add(QwenJobEvent(job_id=job.id, person_id=job.person_id, caregiver_id=job.caregiver_id, event_type="job_completed", from_status="processing", to_status="completed", metadata_json={"output_id": output.id, "review_required": True, "written_to_lcr": False}))
        db.commit()
        return True
    except Exception as exc:
        logger.exception(
            "Qwen background job failed workflow=%s error_type=%s",
            getattr(job, "workflow", None),
            type(exc).__name__,
        )
        if job is not None:
            try:
                db.rollback()
                current = db.query(QwenBackgroundJob).filter(
                    QwenBackgroundJob.id == job.id
                ).populate_existing().with_for_update().first()
                if current is not None and current.status == "cancelled":
                    # Cancellation is terminal regardless of why the caregiver
                    # or source lifecycle stopped the job. Never requeue it.
                    db.rollback()
                    return True
                if current is not None and lease_state and (
                    not _qwen_job_lease_matches(current, lease_state)
                ):
                    # A reclaimed worker must not requeue, fail, or otherwise
                    # overwrite the state owned by the newer lease holder.
                    db.rollback()
                    return True
                if current is not None:
                    previous_status = current.status
                    current.locked_at = None
                    access_revoked = getattr(exc, "status_code", None) in {401, 403}
                    if access_revoked:
                        current.status = "cancelled"
                        current.error_code = "caregiver_access_revoked"
                    else:
                        current.error_code = _qwen_exception_error_code(exc)
                        permanent_http_error = _is_permanent_qwen_http_error(exc)
                        if (
                            isinstance(exc, ValueError) and str(exc) == "community_disabled"
                        ) or permanent_http_error:
                            current.status = "failed"
                        elif current.attempt_count < 3:
                            current.status = "queued"
                            current.available_at = datetime.now(timezone.utc) + timedelta(seconds=15 * current.attempt_count)
                        else:
                            current.status = "failed"
                    if current.workflow == "document_intake":
                        _mark_document_intake_failure(
                            db, current, current.error_code or "document_intake_failed"
                        )
                    if current.workflow == "daily_capture_extraction":
                        from app.models.capture_analysis import CaptureAnalysis
                        try:
                            source_event_ids = json.loads(current.source_event_ids_json or "[]")
                        except (TypeError, ValueError, json.JSONDecodeError):
                            source_event_ids = []
                        analysis = db.query(CaptureAnalysis).filter(
                            CaptureAnalysis.person_id == current.person_id,
                            CaptureAnalysis.caregiver_id == current.caregiver_id,
                            CaptureAnalysis.source_event_id.in_(source_event_ids or ["__none__"]),
                        ).order_by(CaptureAnalysis.created_at.desc()).first()
                        if analysis is not None:
                            terminal_failure = current.status in {"failed", "cancelled"}
                            prior_status = dict(analysis.execution_status or {})
                            prior_extraction = prior_status.get("extraction", "processing")
                            prior_assessment = prior_status.get("assessment", "pending")
                            extraction_complete = prior_extraction in {"available", "not_applicable"}
                            assessment_complete = prior_assessment in {"available", "not_applicable"}
                            # A failure after extraction must not rewrite a
                            # successfully saved extraction as an extraction
                            # failure. Keep the stage receipt and mark only
                            # unfinished downstream work as incomplete.
                            analysis.extraction_status = (
                                analysis.extraction_status
                                if extraction_complete
                                else "failed" if terminal_failure else "queued"
                            )
                            analysis.execution_status = {
                                **prior_status,
                                "extraction": prior_extraction if extraction_complete else (
                                    "failed" if terminal_failure else "queued"
                                ),
                                "assessment": prior_assessment if assessment_complete else (
                                    "failed" if terminal_failure else "pending"
                                ),
                                "reconciliation": (
                                    "not_completed" if terminal_failure else "pending"
                                ),
                                "longitudinal_retrieval": "not_verified",
                                "projection": "not_verified",
                            }
                    elif current.workflow == "daily_capture_delta_reconciliation":
                        from app.models.capture_analysis import CaptureAnalysis
                        try:
                            source_event_ids = json.loads(current.source_event_ids_json or "[]")
                        except (TypeError, ValueError, json.JSONDecodeError):
                            source_event_ids = []
                        analysis = db.query(CaptureAnalysis).filter(
                            CaptureAnalysis.person_id == current.person_id,
                            CaptureAnalysis.caregiver_id == current.caregiver_id,
                            CaptureAnalysis.source_event_id.in_(source_event_ids or ["__none__"]),
                        ).order_by(CaptureAnalysis.created_at.desc()).first()
                        if analysis is not None:
                            terminal_failure = current.status in {"failed", "cancelled"}
                            analysis.execution_status = {
                                **(analysis.execution_status or {}),
                                "delta_reconciliation": "failed" if terminal_failure else "retrying",
                                "delta_reconciliation_error_code": current.error_code,
                                "longitudinal_processing": "failed" if terminal_failure else "retrying",
                                "longitudinal_processing_error": current.error_code,
                            }
                            _merge_daily_capture_job_result(current, {
                                "delta_reconciliation_status": "failed",
                                "delta_reconciliation_error_code": current.error_code,
                                "longitudinal_processing_status": "failed" if terminal_failure else "retrying",
                                "longitudinal_processing_error": current.error_code,
                            })
                    db.add(QwenJobEvent(
                        job_id=current.id,
                        person_id=current.person_id,
                        caregiver_id=current.caregiver_id,
                        event_type="job_cancelled" if current.status == "cancelled" else "job_failed_or_requeued",
                        from_status=previous_status,
                        to_status=current.status,
                        error_code=current.error_code,
                        metadata_json={
                            "attempt": current.attempt_count,
                            "error_type": type(exc).__name__,
                            "reason": "caregiver_access_revoked" if current.status == "cancelled" else None,
                        },
                    ))
                    db.commit()
            except Exception:
                db.rollback()
        # A failed poll before claiming a job is idle, so the outer loop
        # backs off. A claimed job that was safely requeued/failed is work handled.
        return job is not None
    finally:
        if lease_task is not None:
            lease_task.cancel()
            try:
                await lease_task
            except asyncio.CancelledError:
                pass
        db.close()


async def qwen_worker_loop() -> None:
    """Single in-process poller; DB row locking protects against duplicate claims."""
    while True:
        try:
            worked = await process_one_qwen_job()
            if not worked:
                await asyncio.sleep(2)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Qwen worker loop error")
            await asyncio.sleep(5)
