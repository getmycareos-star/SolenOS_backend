"""Read-only, deterministic historical understanding over canonical LCR projections."""
from __future__ import annotations
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any
from app.services.epistemic_contract import assertion_is_current_for_intelligence
from app.services.individual_care_understanding import (
    classify_baseline_candidate,
    reviewed_baseline_observation_ids,
)

RETIRED = {"historical_event", "historical_observation", "historical_evidence", "historical_fact", "unprocessed_capture", "event_correction_pending", "event_currentness_unknown", "observation_currentness_unknown"}
WITHDRAWN = {"withdrawn", "retracted", "superseded", "deleted", "deleted_by_caregiver", "rejected"}
UNACCEPTED_REVIEW_STATES = {"pending", "pending_review", "proposed", "draft", "unreviewed", "awaiting_review", "declined"}
DECISION_CLOSED_STATES = {"completed", "closed", "resolved", "cancelled", "canceled"}
HISTORICAL_UNDERSTANDING_ALGORITHM_VERSION = "historical-understanding.v18-longitudinal-attribute-comparison"


def _canonical_json(value: Any) -> str:
    """Serialize JSON-shaped source projections deterministically for hashing."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _build_source_snapshot_manifest(context: dict[str, Any]) -> dict[str, Any]:
    """Fingerprint the exact retrieved source projection without copying care text.

    This is an integrity manifest for the inputs actually supplied to this
    projection. It is not a claim that the database retained an immutable
    historical snapshot or that omitted/unretrieved rows are represented.
    """
    sources = context.get("sources") if isinstance(context.get("sources"), dict) else {}
    source_manifest: dict[str, Any] = {}
    for source_name in sorted(sources):
        source = sources.get(source_name)
        if not isinstance(source, dict):
            source = {"value": source}
        items = source.get("items") if isinstance(source.get("items"), list) else []
        hashed_items = []
        for item in items:
            row = item if isinstance(item, dict) else {"value": item}
            row_digest = hashlib.sha256(_canonical_json(row).encode("utf-8")).hexdigest()
            hashed_items.append({"record_id": str(row.get("id") or "") if isinstance(row, dict) else "", "sha256": row_digest})
        hashed_items.sort(key=lambda entry: (entry["record_id"], entry["sha256"]))
        metadata = {key: value for key, value in source.items() if key != "items"}
        source_payload = {"metadata": metadata, "records": hashed_items}
        source_manifest[str(source_name)] = {
            "status": source.get("status"),
            "record_count": len(items),
            "sha256": hashlib.sha256(_canonical_json(source_payload).encode("utf-8")).hexdigest(),
            "records": hashed_items,
        }
    snapshot_basis = {
        "history_coverage": context.get("history_coverage"),
        "retrieval_scan_complete": context.get("retrieval_scan_complete") is True,
        "retrieval_projection_complete": context.get("retrieval_projection_complete") is True,
        "missing_required_sources": context.get("missing_required_sources", []),
        "missing_optional_sources": context.get("missing_optional_sources", []),
        "sources": source_manifest,
    }
    return {
        "algorithm_version": HISTORICAL_UNDERSTANDING_ALGORITHM_VERSION,
        "hash_algorithm": "sha256-canonical-json-v1",
        "snapshot_status": "complete_retrieved_projection" if snapshot_basis["retrieval_scan_complete"] and snapshot_basis["retrieval_projection_complete"] else "partial_retrieved_projection",
        "source_snapshot_sha256": hashlib.sha256(_canonical_json(snapshot_basis).encode("utf-8")).hexdigest(),
        "source_manifest": source_manifest,
        "interpretation_limit": "The digest fingerprints only the source rows and retrieval metadata supplied to this run. It does not preserve source contents, prove database immutability, or represent records that retrieval did not return.",
    }


def _iso(v: Any) -> str | None:
    if v is None: return None
    if isinstance(v, (datetime, date)): return v.isoformat()
    return str(v).strip() or None


def _event_day(value: str | None, timezone_name: Any = None) -> str | None:
    """Return the event's local calendar day without changing its stored instant."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is not None and timezone_name:
            try:
                parsed = parsed.astimezone(ZoneInfo(str(timezone_name)))
            except (ZoneInfoNotFoundError, ValueError, TypeError):
                pass
        return parsed.date().isoformat()
    except (TypeError, ValueError):
        return str(value)[:10] or None


def _event_instant(value: str | None, timezone_name: Any = None) -> datetime | None:
    """Return a comparable UTC instant only when the source supplies a zone.

    ISO strings with offsets are absolute instants. Naive timestamps are only
    comparable when their source timezone is explicitly recorded; never use the
    server's local timezone to manufacture an ordering.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            if not timezone_name:
                return None
            try:
                parsed = parsed.replace(tzinfo=ZoneInfo(str(timezone_name)))
            except (ZoneInfoNotFoundError, ValueError, TypeError):
                return None
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _person_voice_attribution_from_row(row: dict[str, Any]) -> dict[str, Any] | None:
    source_context = row.get("source_context") if isinstance(row.get("source_context"), dict) else {}
    field_name = str(row.get("field") or row.get("attribute") or row.get("observation_type") or "")
    category = str(
        source_context.get("category")
        or (field_name.split(".", 1)[1] if field_name.startswith("persons_voice.") else "")
    ).strip()
    source_kind = str(source_context.get("source_kind") or "").strip()
    if source_context.get("kind") != "persons_voice" and not field_name.startswith("persons_voice."):
        return None
    return {
        "category": category or None,
        "source_kind": source_kind or "unknown",
        "contributor_label": str(source_context.get("contributor_label") or "")[:160] or None,
        "communication_method": source_context.get("communication_method"),
        "communication_certainty": source_context.get("communication_certainty"),
        "support_used": source_context.get("support_used") or source_context.get("support_provided"),
        "record_kind": source_context.get("record_kind"),
        "decision_under_consideration": source_context.get("decision_under_consideration"),
        "decision_context": source_context.get("decision_context"),
        "participation": source_context.get("participation"),
        "person_expression": (
            source_context.get("person_expression")
            if source_kind in {"direct_expression", "historical_person_statement"} else None
        ),
        "outcome": source_context.get("outcome"),
        "relationship_to_wishes": source_context.get("relationship_to_wishes"),
        "rationale": source_context.get("rationale"),
        "unresolved_questions": source_context.get("unresolved_questions"),
        "assent_inferred": source_context.get("assent_inferred") is True,
        "currentness": "not_established",
        "wording_status": (
            "historical_person_words_not_independently_verified"
            if source_kind == "historical_person_statement"
            else "ai_generated_inference_not_person_expression"
            if source_kind == "ai_interpretation"
            else "not_verified_verbatim"
        ),
        "interpretation_limit": (
            "This is a historical statement attributed to the person at an earlier time. It is not automatically a current wish or preference, and its exact wording is not independently verified."
            if source_kind == "historical_person_statement"
            else "This is an AI-generated inference awaiting caregiver review. It is not the person's expression, an established wish, or a verified care fact."
            if source_kind == "ai_interpretation"
            else "This is source-attributed Person's Voice information. It is not proof of current wishes, decision-making capacity, consent, or agreement."
        ),
    }


def _content(source: str, row: dict[str, Any]) -> str | None:
    fields = {
        "events": ("title", "description"), "evidence_observations": ("source_passage", "value_text", "context"),
        "assertions": ("source_text", "asserted_value"), "facts": ("fact_value", "review_notes"),
        "evidence": ("source_text",), "caregiver_observations": ("observation_content", "observation_text", "description", "value"),
        "caregiver_perspectives": ("claim_content", "content", "description", "perspective"), "caregiver_contexts": ("description", "context"),
        "document_extractions": ("source_text",), "decisions": ("decision_text", "title"),
        "change_analyses": ("delta_json",), "care_state_revisions": ("before_state", "after_state"),
        "timeline": ("title", "summary"),
        "corrections": ("original_text", "corrected_text", "reason"),
    }.get(source, ("description", "summary", "content"))
    vals = [str(row[k]).strip() for k in fields if row.get(k) not in (None, "")]
    return " — ".join(vals)[:2400] if vals else None


def _active(source: str, row: dict[str, Any]) -> bool:
    status = str(row.get("status") or row.get("assertion_status") or row.get("evidence_status") or "").casefold()
    epistemic = str(row.get("epistemic_status") or row.get("epistemic_state") or "").casefold()
    information_status = str(row.get("information_status") or "").casefold()
    review_states = {str(row.get(field) or "").casefold() for field in ("acceptance_status", "review_status", "proposal_status", "decision_status")}
    if (
        status in WITHDRAWN
        or epistemic in WITHDRAWN
        or information_status in RETIRED
        or any(token in information_status for token in (
            "blocked", "unknown", "stale", "incomplete", "uncertain", "missing",
            "conflicting", "unavailable", "not_current",
        ))
        or bool(review_states & (WITHDRAWN | UNACCEPTED_REVIEW_STATES))
    ):
        return False
    if row.get("dependency_currentness") and row.get("dependency_currentness") != "current":
        return False
    if source == "assertions" and not assertion_is_current_for_intelligence(row):
        return False
    if row.get("superseded_by_observation_ids"):
        return False
    linked_corrections = row.get("superseded_by_corrections")
    if isinstance(linked_corrections, list):
        # A relationship to a correction is not itself proof that the
        # correction replaced the accepted event. Pending/failed corrections
        # must leave the original report available as the current account.
        has_completed_link = any(
            isinstance(correction, dict)
            and str(correction.get("processing_status") or "").casefold() == "completed"
            and bool(correction.get("id"))
            for correction in linked_corrections
        )
        if has_completed_link and row.get("correction_lineage_status") == "checked":
            return False
    if row.get("pending_corrections") and str(row.get("information_status") or "").casefold() != "event_correction_pending":
        return False
    return not (source == "events" and status in {"invalidated", "superseded", "retracted", "withdrawn", "deleted", "unparsed_raw"})


def _build_personal_baseline_understanding(sources: dict[str, Any]) -> dict[str, Any]:
    """Join caregiver-designated baseline claims with coverage-qualified history.

    Model-extracted observations are review candidates, never established
    baselines. Algorithmic historical baselines are established only when the
    exact subject window is covered and the source history is complete.
    """
    assertion_source = sources.get("assertions") if isinstance(sources.get("assertions"), dict) else {}
    assertion_rows = [
        row for row in (assertion_source.get("items") or []) if isinstance(row, dict)
    ]
    reviewed_observation_ids = reviewed_baseline_observation_ids(assertion_rows)

    established: list[dict[str, Any]] = []
    pending_review: list[dict[str, Any]] = []
    candidate_sources = (
        "assertions", "evidence_observations", "facts", "events",
        "caregiver_observations", "caregiver_contexts", "caregiver_perspectives",
    )
    source_statuses: dict[str, str] = {}
    for source_name in candidate_sources:
        source = sources.get(source_name) if isinstance(sources.get(source_name), dict) else {}
        source_statuses[source_name] = str(source.get("status") or "unavailable")
        rows = source.get("items") if isinstance(source.get("items"), list) else []
        for row in rows:
            if not isinstance(row, dict):
                continue
            status = (
                row.get("assertion_status")
                or row.get("information_status")
                or row.get("status")
                or ""
            )
            classification = classify_baseline_candidate(
                source_name, row, str(status), reviewed_observation_ids
            )
            if classification is None:
                continue
            record = {
                "record_id": str(row.get("id") or ""),
                "source_type": source_name,
                "candidate_status": classification,
                "subject_type": row.get("subject_type"),
                "subject_id": row.get("subject_id"),
                "field": row.get("field") or row.get("attribute") or row.get("observation_type") or row.get("event_type") or row.get("claim_type"),
                "content": _content(source_name, row),
                "epistemic_state": row.get("epistemic_state") or row.get("epistemic_status"),
                "recorded_by": (
                    row.get("updated_by_caregiver_id")
                    or row.get("reviewed_by_caregiver_id")
                    or row.get("created_by_caregiver_id")
                    or row.get("reported_by_caregiver_id")
                    or row.get("caregiver_id")
                ),
                "event_time": _iso(
                    row.get("occurred_at") or row.get("event_time")
                    or row.get("observed_at") or row.get("timestamp")
                ),
                "recorded_at": _iso(
                    row.get("recorded_at") or row.get("created_at")
                    or row.get("report_time") or row.get("timestamp")
                ),
                "evidence_ids": list(row.get("evidence_ids") or []),
                "source_observation_id": (
                    row.get("source_observation_id")
                    or (row.get("source_context") or {}).get("source_observation_id")
                    if isinstance(row.get("source_context"), dict)
                    else row.get("source_observation_id")
                ),
                "interpretation_limit": (
                    "Caregiver-approved baseline candidate. This records the caregiver's account; it is not independent clinical verification."
                    if classification == "established"
                    else "Baseline candidate requires caregiver review. Model-extracted or unreviewed information cannot establish what is usual."
                ),
            }
            (established if classification == "established" else pending_review).append(record)

    baseline_source = sources.get("baselines") if isinstance(sources.get("baselines"), dict) else {}
    baseline_rows = baseline_source.get("items") if isinstance(baseline_source.get("items"), list) else []
    historical_baselines: list[dict[str, Any]] = []
    limitations: list[str] = []
    for row in baseline_rows:
        if not isinstance(row, dict):
            continue
        coverage_status = str(row.get("coverage_status") or "unknown").casefold()
        history_completeness = str(row.get("history_completeness") or "unknown").casefold()
        active = row.get("is_active") is True
        stable = bool(
            active
            and row.get("is_stable") is True
            and coverage_status == "covered"
            and history_completeness == "complete"
            and row.get("documentation_bias_flag") is not True
        )
        baseline_state = "established" if stable else "provisional" if active else "historical"
        reason = None
        if active and coverage_status != "covered":
            reason = "The baseline does not have complete observation coverage for this exact subject and comparison window."
        elif active and history_completeness != "complete":
            reason = "The available source history is incomplete; this baseline cannot establish a complete personal pattern."
        elif active and row.get("documentation_bias_flag") is True:
            reason = "The source history may be affected by reporting or documentation gaps."
        historical_baselines.append({
            "baseline_id": str(row.get("id") or ""),
            "subject_type": row.get("subject_type"),
            "subject_id": row.get("subject_id"),
            "baseline_state": baseline_state,
            "state_value": row.get("state_value"),
            "window_start": _iso(row.get("window_start")),
            "window_end": _iso(row.get("window_end")),
            "event_count": row.get("event_count"),
            "frequency_per_period": row.get("frequency_per_period") if stable else None,
            "confidence": _safe_source_confidence(row.get("confidence")),
            "coverage_status": coverage_status,
            "history_completeness": history_completeness,
            "observation_density": row.get("observation_density"),
            "analysis_version": row.get("analysis_version"),
            "is_active": active,
            "source_record_ids": list(row.get("evidence_ids") or []),
            "superseded_by_baseline_id": row.get("superseded_by_baseline_id"),
            "interpretation_limit": reason or (
                "This is a coverage-qualified, subject-specific historical baseline."
                if stable else
                "This is retained history and is not the active comparison baseline."
                if not active else
                "This active baseline is provisional and must not be presented as established normal."
            ),
        })

    active_baselines = [row for row in historical_baselines if row["is_active"]]
    if pending_review:
        limitations.append("Some baseline candidates require caregiver review before they can describe what is usual.")
    if any(row["baseline_state"] == "provisional" for row in active_baselines):
        limitations.append("One or more active historical baselines are provisional because coverage or source-history requirements are incomplete.")
    if baseline_source.get("status") not in {"available", "complete"}:
        limitations.append("Historical baseline records were not fully available in this retrieval.")

    has_records = bool(established or pending_review or historical_baselines)
    partial = (
        baseline_source.get("status") in {"partial", "unavailable", "failed"}
        or any(status in {"partial", "unavailable", "failed"} for status in source_statuses.values())
    )
    return {
        "algorithm_version": "personal-baseline-understanding.v1",
        "status": "partial" if partial else "available" if has_records else "unknown",
        "caregiver_designated": {
            "established": established[:40],
            "pending_review": pending_review[:40],
            "established_count": len(established),
            "pending_review_count": len(pending_review),
        },
        "historical_baselines": historical_baselines[:40],
        "active_baseline_count": len(active_baselines),
        "established_historical_baseline_count": sum(1 for row in active_baselines if row["baseline_state"] == "established"),
        "provisional_historical_baseline_count": sum(1 for row in active_baselines if row["baseline_state"] == "provisional"),
        "source_coverage": {
            "baseline_records": str(baseline_source.get("status") or "unavailable"),
            "candidate_sources": source_statuses,
            "reviewed_observation_ids": len(reviewed_observation_ids),
        },
        "limitations": limitations,
        "interpretation_boundary": "A caregiver-designated baseline is a source-attributed account, not independent clinical verification. A historical frequency baseline is established only when its own subject-specific observation coverage is complete and its source history is complete. Missing reports are not evidence of stability.",
    }


def _build_relationship_understanding(sources: dict[str, Any]) -> dict[str, Any]:
    """Project versioned typed links without treating association as causation."""
    source = sources.get("relationships") if isinstance(sources.get("relationships"), dict) else {}
    rows = [row for row in (source.get("items") or []) if isinstance(row, dict)]
    symmetric_types = {"related_to", "unrelated_to", "not_related_to"}
    grouped: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)

    def endpoint_key(row: dict[str, Any], side: str) -> tuple[str, str]:
        return (
            str(row.get(f"{side}_type") or "").casefold(),
            str(row.get(f"{side}_id") or ""),
        )

    for row in rows:
        left, right = endpoint_key(row, "source"), endpoint_key(row, "target")
        relation_type = str(row.get("relationship_type") or "").casefold()
        if relation_type in symmetric_types:
            left, right = sorted((left, right))
        grouped[(left[0], left[1], right[0], right[1])].append(row)

    latest_ids: set[str] = set()
    for versions in grouped.values():
        latest = max(
            versions,
            key=lambda row: (
                int(row.get("relationship_version") or 0),
                _iso(row.get("created_at")) or "",
                str(row.get("id") or ""),
            ),
        )
        latest_ids.add(str(latest.get("id") or ""))

    history: list[dict[str, Any]] = []
    active: list[dict[str, Any]] = []
    retracted_count = 0
    endpoint_unverified_count = 0
    for row in rows:
        record_id = str(row.get("id") or "")
        relation_type = str(row.get("relationship_type") or "unknown").casefold()
        is_latest = record_id in latest_ids
        source_state = str(row.get("source_endpoint_status") or "endpoint_validation_unavailable")
        target_state = str(row.get("target_endpoint_status") or "endpoint_validation_unavailable")
        endpoints_verified = (
            source_state == "verified_same_person"
            and target_state == "verified_same_person"
        )
        if not is_latest:
            lifecycle = "superseded_version"
        elif relation_type in {"unrelated_to", "not_related_to", "retracted", "unlinked"}:
            lifecycle = "retracted"
            retracted_count += 1
        elif not endpoints_verified:
            lifecycle = "endpoint_unverified"
            endpoint_unverified_count += 1
        else:
            lifecycle = "active"
        item = {
            "relationship_id": record_id,
            "source_type": row.get("source_type"),
            "source_id": row.get("source_id"),
            "relationship_type": relation_type,
            "relationship_version": row.get("relationship_version"),
            "target_type": row.get("target_type"),
            "target_id": row.get("target_id"),
            "created_at": _iso(row.get("created_at")),
            "created_by_caregiver_id": row.get("created_by_caregiver_id"),
            "provenance": str(row.get("provenance") or "")[:1000] or None,
            "source_endpoint_status": source_state,
            "target_endpoint_status": target_state,
            "source_endpoint": row.get("source_endpoint") if isinstance(row.get("source_endpoint"), dict) else None,
            "target_endpoint": row.get("target_endpoint") if isinstance(row.get("target_endpoint"), dict) else None,
            "lifecycle_status": lifecycle,
            "causal_interpretation": "not_established",
            "interpretation_limit": (
                "This is an explicit record relationship, not proof that one event caused another. "
                "Both endpoints must belong to the same care record; the relationship does not "
                "independently establish either endpoint's clinical truth."
            ),
        }
        history.append(item)
        if lifecycle == "active":
            active.append(item)

    history.sort(key=lambda item: (
        item.get("created_at") or "",
        item.get("relationship_id") or "",
    ), reverse=True)
    active.sort(key=lambda item: (
        item.get("source_type") or "",
        item.get("source_id") or "",
        item.get("relationship_type") or "",
        item.get("target_type") or "",
        item.get("target_id") or "",
    ))
    source_status = str(source.get("status") or "unavailable")
    history_truncated = len(history) > 80
    active_truncated = len(active) > 40
    complete = (
        source_status in {"available", "empty"}
        and source.get("returned_history_complete") is True
        and not source.get("has_more")
        and not history_truncated
        and not active_truncated
    )
    return {
        "status": "available" if complete else "partial" if rows or source_status != "empty" else "unknown",
        "history_complete": complete,
        "history_truncated": history_truncated,
        "active_relationships_truncated": active_truncated,
        "candidate_count": source.get("candidate_count"),
        "returned_count": len(rows),
        "active_relationship_count": len(active),
        "retracted_relationship_count": retracted_count,
        "endpoint_unverified_count": endpoint_unverified_count,
        "active_relationships": active[:40],
        "history": history[:80],
        "has_more": bool(source.get("has_more") or history_truncated or active_truncated),
        "interpretation_limit": (
            "Only the latest non-retracted relationship version with two endpoints verified "
            "inside this care record is included as active. Associations do not establish cause, "
            "and missing or unverified links do not prove that records are unrelated."
        ),
    }


def _build_decision_outcome_understanding(sources: dict[str, Any]) -> dict[str, Any]:
    """Keep decisions, intended outcomes and reported outcomes distinct."""
    decision_source = sources.get("decisions") if isinstance(sources.get("decisions"), dict) else {}
    outcome_source = sources.get("decision_outcomes") if isinstance(sources.get("decision_outcomes"), dict) else {}
    decision_rows = [
        row for row in (decision_source.get("items") or [])
        if isinstance(row, dict)
    ]
    outcome_rows = [
        row for row in (outcome_source.get("items") or [])
        if isinstance(row, dict)
    ]

    decisions_by_id: dict[str, dict[str, Any]] = {}
    for row in decision_rows:
        decision_id = str(row.get("id") or "").strip()
        if not decision_id:
            continue
        status = str(row.get("decision_status") or "unknown").casefold()
        if status in WITHDRAWN:
            lifecycle = "withdrawn"
        elif status in UNACCEPTED_REVIEW_STATES:
            lifecycle = "proposed_or_unreviewed"
        elif status in DECISION_CLOSED_STATES:
            lifecycle = "closed"
        else:
            lifecycle = "recorded"
        decisions_by_id[decision_id] = {
            "decision_id": decision_id,
            "title": str(row.get("title") or "")[:240] or None,
            "decision_text": str(row.get("decision_text") or "")[:2000] or None,
            "decision_status": status,
            "lifecycle_status": lifecycle,
            "decided_at": _iso(row.get("decided_at")),
            "recorded_at": _iso(row.get("recorded_at") or row.get("created_at")),
            "recorded_by": row.get("created_by_caregiver_id"),
            "evidence_ids": list(row.get("evidence_ids") or []) if isinstance(row.get("evidence_ids"), list) else [],
            "evidence_reference_status": row.get("evidence_reference_status") or "not_checked",
            "unresolved_evidence_ids": list(row.get("unresolved_evidence_ids") or []),
            "context": str(row.get("context") or "")[:1000] or None,
            "outcome_status": "outcome_not_returned_or_history_incomplete",
            "outcome_ids": [],
            "interpretation_limit": (
                "A recorded decision shows what was recorded as decided. It does not prove "
                "that the planned action happened or that a later event was caused by it."
            ),
        }

    outcomes: list[dict[str, Any]] = []
    unlinked_outcome_count = 0
    for row in outcome_rows:
        decision_id = str(row.get("decision_id") or "").strip()
        link_status = str(row.get("decision_link_status") or "decision_link_unverified")
        linked = bool(decision_id and link_status == "verified_same_person")
        if not linked:
            unlinked_outcome_count += 1
        outcome_id = str(row.get("id") or "")
        evidence_ids = list(row.get("evidence_ids") or []) if isinstance(row.get("evidence_ids"), list) else []
        event_ids = list(row.get("source_event_ids") or []) if isinstance(row.get("source_event_ids"), list) else []
        outcome = {
            "outcome_id": outcome_id,
            "decision_id": decision_id or None,
            "decision_link_status": link_status,
            "outcome_status": str(row.get("outcome_status") or "unknown"),
            "description": str(row.get("description") or "")[:1600] or None,
            "observed_at": _iso(row.get("observed_at")),
            "recorded_at": _iso(row.get("created_at") or row.get("recorded_at")),
            "is_intended_outcome": row.get("is_intended_outcome"),
            "evidence_ids": evidence_ids[:20],
            "evidence_reference_status": row.get("evidence_reference_status") or "not_checked",
            "unresolved_evidence_ids": list(row.get("unresolved_evidence_ids") or []),
            "source_event_ids": event_ids[:20],
            "source_event_reference_status": row.get("source_event_reference_status") or "not_checked",
            "unresolved_source_event_ids": list(row.get("unresolved_source_event_ids") or []),
            "interpretation_limit": (
                "This is a recorded report of an outcome. It does not by itself prove that "
                "the decision caused the result, that the intended result was achieved, or "
                "that the result is clinically verified."
            ),
        }
        outcomes.append(outcome)
        if linked and decision_id in decisions_by_id:
            decisions_by_id[decision_id]["outcome_ids"].append(outcome_id)

    decision_history_complete = (
        str(decision_source.get("status") or "") in {"available", "empty"}
        and decision_source.get("returned_history_complete") is True
        and not decision_source.get("has_more")
    )
    outcome_history_complete = (
        str(outcome_source.get("status") or "") in {"available", "empty"}
        and outcome_source.get("returned_history_complete") is True
        and not outcome_source.get("has_more")
    )
    decision_and_outcome_history_complete = (
        decision_history_complete and outcome_history_complete
    )
    linked_outcomes_by_decision: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for outcome in outcomes:
        decision_id = outcome.get("decision_id")
        if outcome.get("decision_link_status") == "verified_same_person" and decision_id:
            linked_outcomes_by_decision[str(decision_id)].append(outcome)

    follow_up_candidates: list[dict[str, Any]] = []
    for decision_id, decision in decisions_by_id.items():
        linked = linked_outcomes_by_decision.get(decision_id, [])
        if linked:
            decision["outcome_status"] = "outcome_recorded"
        elif decision_and_outcome_history_complete:
            decision["outcome_status"] = "no_outcome_recorded_in_complete_retrieval"
            if decision["lifecycle_status"] == "recorded":
                follow_up_candidates.append({
                    "decision_id": decision_id,
                    "title": decision["title"],
                    "reason": "No outcome was found in the complete retrieved outcome history.",
                    "caregiver_action": "Check whether an outcome needs to be recorded.",
                })
        else:
            decision["outcome_status"] = "outcome_not_returned_or_history_incomplete"

    decisions = sorted(
        decisions_by_id.values(),
        key=lambda item: (item.get("decided_at") or item.get("recorded_at") or "", item["decision_id"]),
        reverse=True,
    )
    outcomes.sort(
        key=lambda item: (item.get("observed_at") or item.get("recorded_at") or "", item["outcome_id"]),
        reverse=True,
    )
    decision_source_status = str(decision_source.get("status") or "unavailable")
    outcome_source_status = str(outcome_source.get("status") or "unavailable")
    local_truncation = len(decisions) > 40 or len(outcomes) > 80
    complete = (
        decision_source_status in {"available", "empty"}
        and outcome_source_status in {"available", "empty"}
        and decision_source.get("returned_history_complete") is True
        and outcome_history_complete
        and not local_truncation
    )
    partial = (
        decision_source_status in {"partial", "unavailable", "failed", "unavailable_schema"}
        or outcome_source_status in {"partial", "unavailable", "failed", "unavailable_schema"}
        or local_truncation
    )
    return {
        "status": "available" if complete else "partial" if partial or decisions or outcomes else "unknown",
        "history_complete": complete,
        "decision_count": len(decisions),
        "outcome_count": len(outcomes),
        "unlinked_outcome_count": unlinked_outcome_count,
        "follow_up_candidate_count": len(follow_up_candidates),
        "decisions": decisions[:40],
        "outcomes": outcomes[:80],
        "follow_up_candidates": follow_up_candidates[:20],
        "source_coverage": {
            "decisions": decision_source_status,
            "decision_outcomes": outcome_source_status,
            "outcome_history_complete": outcome_history_complete,
        },
        "interpretation_limit": (
            "A decision, an intended result, an action and an observed outcome are separate. "
            "Only outcomes linked to a decision inside the same care record are attached. "
            "Missing or incomplete outcome history is not evidence that an action failed or "
            "that no outcome occurred. Timing does not establish causation."
        ),
    }



def _build_caregiver_perspective_understanding(sources: dict[str, Any]) -> dict[str, Any]:
    """Preserve shared caregiver viewpoints without manufacturing consensus.

    Only perspectives explicitly promoted to shared care information are
    included in the comparison. Private perspectives remain outside this
    cross-caregiver projection. Different wording is not treated as a factual
    contradiction; groups are review signals, not adjudications.
    """
    source = sources.get("caregiver_perspectives") if isinstance(sources.get("caregiver_perspectives"), dict) else {}
    rows = source.get("items") if isinstance(source.get("items"), list) else []
    statements: list[dict[str, Any]] = []
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    private_count = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("is_promoted_to_shared") is not True:
            private_count += 1
            continue
        content = str(row.get("claim_content") or "").strip()
        claim_type = str(row.get("claim_type") or "").strip()
        if not content or not claim_type:
            continue
        caregiver_id = str(row.get("caregiver_id") or "").strip() or None
        item = {
            "record_id": str(row.get("id") or ""),
            "claim_type": claim_type[:120],
            "content": content[:1600],
            "caregiver_id": caregiver_id,
            "recorded_at": _iso(row.get("timestamp") or row.get("created_at")),
            "context": str(row.get("context") or "")[:800] or None,
            "evidence_ref": str(row.get("evidence_ref") or "")[:240] or None,
            "promoted_at": _iso(row.get("promoted_at")),
            "promoted_by_caregiver_id": row.get("promoted_by_caregiver_id"),
            "interpretation_limit": (
                "This is one caregiver's shared perspective. Sharing does not make it "
                "verified, and it does not replace another caregiver's account."
            ),
        }
        statements.append(item)
        # Claim type alone is too broad: two caregivers may discuss different
        # episodes or settings. Compare only when both statements carry the
        # same explicit, non-empty context scope.
        context_scope = str(row.get("context") or "").strip().casefold()
        if context_scope:
            groups[(claim_type.casefold(), context_scope)].append(item)

    differences: list[dict[str, Any]] = []
    for (claim_type, context_scope), entries in groups.items():
        reporters = {entry.get("caregiver_id") for entry in entries if entry.get("caregiver_id")}
        distinct_content = {entry.get("content", "").strip().casefold() for entry in entries}
        if len(reporters) < 2 or len(distinct_content) < 2:
            continue
        differences.append({
            "claim_type": claim_type,
            "context_scope": context_scope,
            "status": "different_shared_perspectives",
            "caregiver_count": len(reporters),
            "statement_count": len(entries),
            "statements": entries[:20],
            "interpretation_limit": (
                "Caregivers have shared different perspectives on this topic. The system "
                "does not decide which account is correct, combine them into a consensus, "
                "or treat different wording as proof that either account is false."
            ),
        })

    source_status = str(source.get("status") or "unavailable")
    history_complete = (
        source_status in {"available", "empty"}
        and source.get("returned_history_complete") is True
        and not source.get("has_more")
        and len(statements) <= 50
    )
    statements.sort(key=lambda item: (item.get("recorded_at") or "", item.get("record_id") or ""), reverse=True)
    return {
        "status": "available" if history_complete else "partial" if statements or source_status != "empty" else "unknown",
        "history_complete": history_complete,
        "statement_count": len(statements),
        "private_perspective_count_not_included": private_count,
        "different_perspective_count": len(differences),
        "statements": statements[:50],
        "differences": differences[:20],
        "has_more": bool(source.get("has_more") or len(statements) > 50 or len(differences) > 20),
        "interpretation_limit": (
            "Only perspectives explicitly shared by their authors are compared. "
            "Different perspectives remain attributed to their authors and are not "
            "automatically resolved into a single account."
        ),
    }

def _build_temporal_cooccurrence_candidates(
    evidence: list[dict[str, Any]],
    *,
    subject_scope: tuple[str, str] | None = None,
    max_gap_days: int = 7,
    max_candidates: int = 8,
) -> list[dict[str, Any]]:
    """Find same-subject observations recorded within a bounded event-time window.

    These are deliberately labelled temporal co-occurrences, not semantic
    relationships. Different domains appearing close together may be unrelated;
    this projection only gives Companion enough dated evidence to ask or explain
    without inventing a causal connection.
    """
    if max_gap_days < 0 or max_candidates < 1:
        raise ValueError("Temporal co-occurrence bounds must be non-negative and positive")

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in evidence:
        if not isinstance(row, dict):
            continue
        subject_type = str(row.get("subject_type") or "").strip().casefold()
        subject_id = str(row.get("subject_id") or "").strip()
        if subject_scope is not None and (subject_type, subject_id) != subject_scope:
            continue
        record_id = str(row.get("record_id") or "").strip()
        event_day = str(row.get("event_day") or "").strip()
        attribute = str(
            row.get("field") or row.get("attribute") or row.get("claim_type")
            or row.get("event_type") or row.get("observation_type") or ""
        ).strip().casefold()
        if not all((subject_type, subject_id, record_id, event_day, attribute)):
            continue
        try:
            parsed_day = date.fromisoformat(event_day[:10])
        except ValueError:
            continue
        grouped[(subject_type, subject_id)].append({
            "parsed_day": parsed_day,
            "record_id": record_id,
            "source_type": row.get("source_type"),
            "attribute": attribute,
            "content": str(row.get("content") or "")[:240],
            "event_day": parsed_day.isoformat(),
            "event_time": row.get("event_time"),
            "event_time_precision": row.get("event_time_precision") or "unknown",
            "event_timezone": row.get("event_timezone"),
            "recorded_at": row.get("recorded_at"),
            "chronology_order": row.get("chronology_order"),
            "epistemic_status": row.get("epistemic_status") or "unspecified",
            "information_status": row.get("information_status") or "source_record",
            "reported_by": row.get("reported_by"),
            "interpretation_limit": row.get("interpretation_limit"),
        })

    candidates: dict[tuple[str, str, tuple[str, ...]], dict[str, Any]] = {}
    for (subject_type, subject_id), rows in grouped.items():
        rows.sort(key=lambda item: (
            item["parsed_day"], item["recorded_at"] or "", item["record_id"],
        ))
        for anchor_index, anchor in enumerate(rows):
            end_day = anchor["parsed_day"].toordinal() + max_gap_days
            window = [
                item for item in rows[anchor_index:]
                if item["parsed_day"].toordinal() <= end_day
            ]
            distinct_days = sorted({item["event_day"] for item in window})
            distinct_attributes = sorted({item["attribute"] for item in window})
            if len(distinct_days) < 2 or len(distinct_attributes) < 2:
                continue
            unique_records: dict[str, dict[str, Any]] = {}
            for item in window:
                unique_records[item["record_id"]] = item
            record_ids = tuple(sorted(unique_records))
            if len(record_ids) < 2:
                continue
            key = (subject_type, subject_id, record_ids)
            candidates[key] = {
                "subject_type": subject_type,
                "subject_id": subject_id,
                "start_event_day": distinct_days[0],
                "end_event_day": distinct_days[-1],
                "event_day_span": (
                    date.fromisoformat(distinct_days[-1])
                    - date.fromisoformat(distinct_days[0])
                ).days,
                "distinct_event_days": len(distinct_days),
                "distinct_attributes": distinct_attributes,
                "supporting_record_ids": list(record_ids),
                "supporting_records": [
                    {
                        key: item.get(key)
                        for key in (
                            "record_id", "source_type", "attribute", "content",
                            "event_day", "event_time", "event_time_precision",
                            "recorded_at", "epistemic_status", "information_status",
                            "reported_by",
                        )
                    }
                    for item in sorted(
                        unique_records.values(),
                        key=lambda value: (
                            value["parsed_day"], value["recorded_at"] or "",
                            value["record_id"],
                        ),
                    )[:12]
                ],
                "status": "temporal_cooccurrence_candidate",
                "relationship_established": False,
                "causation_established": False,
                "interpretation_limit": (
                    "These observations concern the same explicitly identified subject "
                    "and fall within the same bounded event-time window. This establishes "
                    "timing proximity only. It does not establish that the observations "
                    "are related, that one caused another, or that a clinical pattern exists."
                ),
            }

    ordered = sorted(
        candidates.values(),
        key=lambda item: (
            item["start_event_day"], item["end_event_day"],
            item["subject_type"], item["subject_id"],
            tuple(item["supporting_record_ids"]),
        ),
    )
    return ordered[:max_candidates]




_EXPLICIT_IMPROVEMENT_LANGUAGE = re.compile(
    r"\b(?:improving|improved|improvement|recovering|recovery|getting better|"
    r"becoming better|(?:a little|a bit|slightly|somewhat) better|"
    r"back to (?:usual|normal)|recovered|resolved)\b",
    re.I,
)
_EXPLICIT_WORSENING_LANGUAGE = re.compile(
    r"\b(?:worsening|getting worse|becoming worse|deteriorating|declining|more severe)\b",
    re.I,
)
_NEGATED_DIRECTION_LANGUAGE = re.compile(
    r"\b(?:not|never|hasn't|haven't|isn't|aren't|doesn't|don't)\s+"
    r"(?:(?:yet|fully|completely|been)\s+){0,2}"
    r"(?:improving|improved|getting better|becoming better|back to (?:usual|normal)|"
    r"getting worse|becoming worse|worsening|deteriorating|declining|recovered|resolved)\b"
    r"|\bno longer\s+(?:improving|improved|getting better|becoming better|"
    r"getting worse|becoming worse|worsening|deteriorating|declining|recovered|resolved)\b"
    r"|\bwithout\s+(?:clear\s+)?(?:improvement|improving|recovery)\b"
    r"|\bno\s+(?:clear\s+)?(?:sign|evidence|indication)\s+of\s+"
    r"(?:improvement|improving|worsening|deterioration|recovery)\b"
    r"|\b(?:no|little)\s+(?:meaningful\s+)?improvement\b"
    r"|\bnot\s+(?:much|enough|any)\s+improvement\b"
    r"|\bnot\s+(?:a little|a bit|slightly|somewhat)\s+better\b"
    r"|\bno\s+(?:meaningful\s+)?recovery\b",
    re.I,
)


def _explicit_direction_for_report(content: str) -> str | None:
    """Return only an explicit, non-negated direction phrase from source wording."""
    text = str(content or "")
    if _NEGATED_DIRECTION_LANGUAGE.search(text):
        return None
    improvement = bool(_EXPLICIT_IMPROVEMENT_LANGUAGE.search(text))
    worsening = bool(_EXPLICIT_WORSENING_LANGUAGE.search(text))
    if improvement and worsening:
        return "mixed"
    if improvement:
        return "improvement"
    if worsening:
        return "worsening"
    return None


def _safe_source_confidence(value: Any) -> int | float | str | None:
    """Preserve bounded source confidence metadata without emitting non-finite numbers.

    This value is never a clinical probability or a calibrated risk score.
    Unknown structured objects are omitted rather than stringified into prompts.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return value if math.isfinite(float(value)) else None
        except (TypeError, ValueError, OverflowError):
            return None
    if isinstance(value, str):
        return value.strip()[:40] or None
    return None


def _build_trajectory_candidates(
    evidence: list[dict[str, Any]],
    *,
    subject_scope: tuple[str, str] | None = None,
    max_gap_days: int = 14,
    max_window_days: int = 90,
    max_candidates: int | None = 12,
) -> list[dict[str, Any]]:
    """Build dated, same-subject multi-domain care-journey windows.

    A trajectory candidate is an evidence-navigation aid, not a clinical
    trajectory, causal graph, severity score, or prediction. It requires an
    explicit subject identity and event-day dates. Different attributes are
    displayed together only because they were documented in the same bounded
    time window; their relationship and direction remain unestablished.
    """
    if max_gap_days < 0 or max_window_days < 1 or (max_candidates is not None and max_candidates < 1):
        raise ValueError("trajectory bounds must be non-negative and positive")

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in evidence:
        if not isinstance(row, dict):
            continue
        subject_type = str(row.get("subject_type") or "").strip().casefold()
        subject_id = str(row.get("subject_id") or "").strip()
        if subject_scope is not None and (subject_type, subject_id) != subject_scope:
            continue
        record_id = str(row.get("record_id") or "").strip()
        event_day = str(row.get("event_day") or "").strip()
        attribute = str(
            row.get("field") or row.get("attribute") or row.get("claim_type") or ""
        ).strip().casefold()
        if not all((subject_type, subject_id, record_id, event_day, attribute)):
            continue
        try:
            parsed_day = date.fromisoformat(event_day[:10])
        except ValueError:
            continue
        grouped[(subject_type, subject_id)].append({
            "parsed_day": parsed_day,
            "record_id": record_id,
            "source_type": row.get("source_type"),
            "attribute": attribute,
            "content": str(row.get("content") or "")[:240],
            "event_day": parsed_day.isoformat(),
            "event_time": row.get("event_time"),
            "event_time_precision": row.get("event_time_precision") or "unknown",
            "event_timezone": row.get("event_timezone"),
            "recorded_at": row.get("recorded_at"),
            "epistemic_status": row.get("epistemic_status") or "unspecified",
            "information_status": row.get("information_status") or "source_record",
            "source_status": row.get("source_status"),
            "confidence": row.get("confidence"),
            "interpretation_limit": str(row.get("interpretation_limit") or "")[:240],
            "reporter_key": str(
                row.get("reported_by") or row.get("reported_by_caregiver_id")
                or row.get("observer_caregiver_id") or row.get("reported_by_label")
                or row.get("observer_label") or ""
            ).strip() or None,
            "reporter_attributed": bool(
                row.get("reported_by") or row.get("reported_by_caregiver_id")
                or row.get("observer_caregiver_id") or row.get("reported_by_label")
                or row.get("observer_label")
            ),
            "reporter_label_source_present": bool(
                row.get("reported_by_label") or row.get("observer_label")
            ),
            "recorded_by_attributed": bool(row.get("recorded_by")),
        })

    candidates: list[dict[str, Any]] = []
    for (subject_type, subject_id), rows in grouped.items():
        rows.sort(key=lambda item: (
            item["parsed_day"], str(item.get("recorded_at") or ""), item["record_id"]
        ))
        # A trajectory remains continuous when adjacent documented event days
        # are no more than max_gap_days apart. The total window is independently
        # bounded so a dense multi-year record cannot collapse into one episode.
        # Comparing against the previous event (rather than the first event)
        # preserves a three-week progression with daily/weekly updates.
        windows: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        window_start: date | None = None
        previous_day: date | None = None
        for item in rows:
            gap_exceeded = (
                previous_day is not None
                and (item["parsed_day"] - previous_day).days > max_gap_days
            )
            total_window_exceeded = (
                window_start is not None
                and (item["parsed_day"] - window_start).days > max_window_days
            )
            if current and (gap_exceeded or total_window_exceeded):
                windows.append(current)
                current = []
                window_start = None
                previous_day = None
            if not current:
                window_start = item["parsed_day"]
            current.append(item)
            previous_day = item["parsed_day"]
        if current:
            windows.append(current)

        for window in windows:
            days = sorted({item["event_day"] for item in window})
            attributes = sorted({item["attribute"] for item in window})
            if len(days) < 2 or len(attributes) < 2:
                continue
            unique = {item["record_id"]: item for item in window}
            if len(unique) < 2:
                continue
            # Preserve event-time order within a day only when every record
            # has an exact timestamp with an explicit timezone. Otherwise use
            # recording time solely as a stable display order and label that
            # limitation; never let report order masquerade as event chronology.
            ordered: list[dict[str, Any]] = []
            for event_day in days:
                day_rows = [
                    item for item in unique.values()
                    if item["event_day"] == event_day
                ]
                day_instants = {
                    item["record_id"]: _event_instant(
                        item.get("event_time"), item.get("event_timezone")
                    )
                    for item in day_rows
                }
                all_exact_and_zoned = all(
                    item.get("event_time_precision") == "exact"
                    and day_instants.get(item["record_id"]) is not None
                    for item in day_rows
                )
                all_exact = all(
                    item.get("event_time_precision") == "exact"
                    for item in day_rows
                )
                if all_exact_and_zoned:
                    day_rows.sort(key=lambda item: (
                        day_instants[item["record_id"]],
                        str(item.get("recorded_at") or ""),
                        item["record_id"],
                    ))
                    chronology_order = "exact_timestamp"
                else:
                    day_rows.sort(key=lambda item: (
                        str(item.get("recorded_at") or ""), item["record_id"]
                    ))
                    chronology_order = (
                        "exact_clock_timezone_unknown" if all_exact
                        else "date_group_only"
                    )
                for item in day_rows:
                    item["chronology_order"] = chronology_order
                ordered.extend(day_rows)
            direction_by_day: dict[str, set[str]] = defaultdict(set)
            direction_record_ids: list[str] = []
            for item in ordered:
                direction = _explicit_direction_for_report(item.get("content") or "")
                if direction:
                    direction_by_day[item["event_day"]].add(direction)
                    direction_record_ids.append(item["record_id"])
            observed_directions = {
                direction for directions in direction_by_day.values() for direction in directions
            }
            directional_days = sum(bool(directions) for directions in direction_by_day.values())
            full_direction_sequence = [
                {
                    "event_day": event_day,
                    "reported_directions": sorted(directions),
                }
                for event_day, directions in sorted(direction_by_day.items())
            ]
            direction_sequence_count = len(full_direction_sequence)
            direction_sequence_truncated = direction_sequence_count > 12
            direction_sequence = (
                full_direction_sequence
                if not direction_sequence_truncated
                else full_direction_sequence[:6] + full_direction_sequence[-6:]
            )
            same_day_direction_conflict = any(
                len(directions) > 1 or "mixed" in directions
                for directions in direction_by_day.values()
            )
            ordered_single_directions = [
                (event_day, next(iter(directions)))
                for event_day, directions in sorted(direction_by_day.items())
                if len(directions) == 1 and "mixed" not in directions
            ]
            direction_changed_over_time = (
                any(direction == "improvement" for _, direction in ordered_single_directions)
                and any(direction == "worsening" for _, direction in ordered_single_directions)
            )
            if same_day_direction_conflict:
                direction_label = "mixed_or_uncertain"
                direction_basis = "conflicting_explicit_direction_wording_on_same_event_day"
            elif direction_changed_over_time:
                direction_label = "mixed_or_uncertain"
                direction_basis = "explicit_direction_changed_over_time"
            elif directional_days >= 2 and observed_directions == {"improvement"}:
                direction_label = "explicitly_reported_improvement"
                direction_basis = "same_explicit_direction_on_multiple_event_days"
            elif directional_days >= 2 and observed_directions == {"worsening"}:
                direction_label = "explicitly_reported_worsening"
                direction_basis = "same_explicit_direction_on_multiple_event_days"
            else:
                direction_label = "not_established"
                direction_basis = "insufficient_explicit_direction_evidence"
            reporter_labels: dict[str, str] = {}
            supporting_records = []
            for item in ordered[:12]:
                reporter_key = item.get("reporter_key")
                if reporter_key:
                    if reporter_key not in reporter_labels:
                        reporter_labels[reporter_key] = f"Caregiver {len(reporter_labels) + 1}"
                    reporter_label = reporter_labels[reporter_key]
                elif item.get("reporter_label_source_present"):
                    reporter_label = "Reporter identified"
                else:
                    reporter_label = "Reporter not identified"
                supporting_record = {
                    field: item.get(field)
                    for field in (
                        "record_id", "source_type", "attribute", "content",
                        "event_day", "event_time", "event_time_precision",
                        "event_timezone", "recorded_at", "chronology_order",
                        "epistemic_status", "information_status", "source_status",
                        "confidence", "interpretation_limit",
                        "reporter_attributed", "recorded_by_attributed",
                    )
                }
                supporting_record["reporter_label"] = reporter_label
                supporting_records.append(supporting_record)
            candidates.append({
                "subject_type": subject_type,
                "subject_id": subject_id,
                "start_event_day": days[0],
                "end_event_day": days[-1],
                "event_day_span": (
                    date.fromisoformat(days[-1]) - date.fromisoformat(days[0])
                ).days,
                "maximum_adjacent_gap_days": max_gap_days,
                "maximum_window_span_days": max_window_days,
                "distinct_event_days": len(days),
                "distinct_attributes": attributes,
                "supporting_record_ids": sorted(unique),
                "supporting_records": supporting_records,
                "supporting_records_truncated": len(ordered) > 12,
                "supporting_record_count": len(ordered),
                "status": "multi_domain_change_window_candidate",
                "direction": direction_label,
                "direction_basis": direction_basis,
                "direction_sequence": direction_sequence,
                "direction_sequence_count": direction_sequence_count,
                "direction_sequence_truncated": direction_sequence_truncated,
                "directional_event_day_count": directional_days,
                "direction_evidence_record_count": len(direction_record_ids),
                "relationship_established": False,
                "causation_established": False,
                "interpretation_limit": (
                    "These notes are about the same person. Each adjacent event day is "
                    "within the configured gap and the complete window is bounded to "
                    "90 days. They are grouped to make the timeline easier to review. "
                    "This does not show that the notes are connected or explain why anything happened."
                ),
            })

    # The projection is consumed for the current turn. Prefer the most
    # recent bounded windows so old history cannot crowd out current changes.
    candidates.sort(key=lambda item: (
        item["end_event_day"], item["start_event_day"],
        item["subject_type"], item["subject_id"],
        tuple(item["supporting_record_ids"]),
    ), reverse=True)
    return candidates if max_candidates is None else candidates[:max_candidates]



def _build_longitudinal_attribute_assessments(
    records: list[dict[str, Any]],
    *,
    history_complete: bool,
    source_lineage_scope_truncated: bool = False,
    window_days: int = 30,
    max_assessments: int = 20,
) -> list[dict[str, Any]]:
    """Compare repeated structured reports without turning them into clinical trends.

    Comparisons require the same explicit person/subject, attribute and unit.
    Event dates determine the sequence; recorded timestamps only break ties.
    The output describes what was recorded and how often, not what caused it.
    """
    if window_days < 1 or max_assessments < 1:
        raise ValueError("longitudinal assessment bounds must be positive")

    grouped: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in records:
        if not isinstance(row, dict):
            continue
        subject_type = str(row.get("subject_type") or "").strip().casefold()
        subject_id = str(row.get("subject_id") or "").strip()
        attribute = str(row.get("attribute") or "").strip().casefold()
        unit = " ".join(str(row.get("unit") or "").split()).casefold()
        event_day = str(row.get("event_day") or "").strip()
        value = " ".join(str(row.get("value") or "").split()).casefold()
        record_id = str(row.get("record_id") or "").strip()
        if not all((subject_type, subject_id, attribute, event_day, value, record_id)):
            continue
        try:
            parsed_day = date.fromisoformat(event_day[:10])
        except ValueError:
            continue
        grouped[(subject_type, subject_id, attribute, unit)].append({
            "record_id": record_id,
            "event_day": parsed_day,
            "value": value[:240],
            "recorded_at": str(row.get("recorded_at") or ""),
            "reporter_key": str(row.get("reporter_key") or "").strip() or None,
            "source_type": str(row.get("source_type") or "unknown"),
            "epistemic_status": str(row.get("epistemic_status") or "unspecified"),
            "information_status": str(row.get("information_status") or "source_record"),
        })

    assessments: list[dict[str, Any]] = []
    for (subject_type, subject_id, attribute, unit), items in grouped.items():
        items.sort(key=lambda item: (
            item["event_day"], item["recorded_at"], item["record_id"],
        ))
        first_day, last_day = items[0]["event_day"], items[-1]["event_day"]
        day_values: dict[date, set[str]] = defaultdict(set)
        day_records: dict[date, list[dict[str, Any]]] = defaultdict(list)
        for item in items:
            day_values[item["event_day"]].add(item["value"])
            day_records[item["event_day"]].append(item)

        distinct_days = sorted(day_values)
        candidate_recording_gaps = []
        for previous_day, next_day in zip(distinct_days, distinct_days[1:]):
            gap_days = (next_day - previous_day).days - 1
            if gap_days >= window_days:
                candidate_recording_gaps.append({
                    "last_observed_event_day": previous_day.isoformat(),
                    "next_observed_event_day": next_day.isoformat(),
                    "unobserved_calendar_days": gap_days,
                    "threshold_days": window_days,
                })
        observation_gaps = (
            candidate_recording_gaps[:12] if history_complete else []
        )
        conflicting_days = [day for day, values in day_values.items() if len(values) > 1]
        ordered_values = [
            (day, next(iter(day_values[day])))
            for day in distinct_days if len(day_values[day]) == 1
        ]
        value_sequence = [value for _day, value in ordered_values]
        repeated_values = {
            value for value in set(value_sequence)
            if sum(1 for _day, observed in ordered_values if observed == value) >= 2
        }
        reported_return = bool(
            len(value_sequence) >= 3
            and value_sequence[0] == value_sequence[-1]
            and any(value != value_sequence[0] for value in value_sequence[1:-1])
        )
        if conflicting_days:
            observed_state = "conflicting_reports_on_same_event_day"
            persistence = "not_established_due_to_conflicting_reports"
        elif len(distinct_days) < 2:
            observed_state = "single_event_day_only"
            persistence = "insufficient_distinct_event_days"
        elif reported_return:
            observed_state = "reported_return_to_prior_value"
            persistence = "variation_and_return_reported"
        elif len(set(value_sequence)) == 1:
            observed_state = "same_reported_value_on_multiple_days"
            persistence = "repeated_across_distinct_days"
        elif value_sequence and value_sequence[-1] in repeated_values:
            observed_state = "repeated_reported_difference"
            persistence = "new_value_repeated_across_distinct_days"
        else:
            observed_state = "single_reported_difference"
            persistence = "not_established_from_one_different_event_day"

        lineage_statuses = {
            str(link.get("independence_status") or "").casefold()
            for item in items
            for link in (item.get("source_lineage") or [])
            if isinstance(link, dict)
        }
        has_shared_origin = "shared_origin" in lineage_statuses
        has_independence_conflict = "independence_conflict" in lineage_statuses
        has_unavailable_lineage = "lineage_unavailable" in lineage_statuses
        has_lineage_review_required = "lineage_review_required" in lineage_statuses
        source_independence_status = (
            "independence_conflict_requires_review" if has_independence_conflict
            else "lineage_review_required" if has_lineage_review_required
            else "shared_origin_detected_and_scope_incomplete"
            if has_shared_origin and (has_unavailable_lineage or source_lineage_scope_truncated)
            else "shared_origin_detected" if has_shared_origin
            else "lineage_unavailable" if has_unavailable_lineage
            else "lineage_scope_incomplete" if source_lineage_scope_truncated
            else "not_assessed"
        )
        total_days = (last_day - first_day).days + 1
        window_count = max(1, (total_days + window_days - 1) // window_days)
        window_items_by_index: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for item in items:
            index = (item["event_day"] - first_day).days // window_days
            window_items_by_index[index].append(item)
        selected_window_indexes = (
            list(range(window_count))
            if window_count <= 12
            else list(range(6)) + list(range(window_count - 6, window_count))
        )
        windows = []
        for index in selected_window_indexes:
            start = first_day + timedelta(days=index * window_days)
            end = min(last_day, start + timedelta(days=window_days - 1))
            window_items = window_items_by_index.get(index, [])
            observed_days = {item["event_day"] for item in window_items}
            windows.append({
                "window_start": start.isoformat(),
                "window_end": end.isoformat(),
                "window_days": (end - start).days + 1,
                "record_count": len(window_items),
                "distinct_event_days": len(observed_days),
                "distinct_reporter_count": len({
                    item["reporter_key"] for item in window_items if item["reporter_key"]
                }),
                "reported_values": sorted({item["value"] for item in window_items})[:6],
                "coverage_status": (
                    "retrieval_incomplete" if not history_complete else
                    "observations_recorded" if len(observed_days) >= 2 else
                    "sparse_or_single_day"
                ),
            })

        last_full_window_index = (
            window_count - 1 if total_days % window_days == 0 else window_count - 2
        )
        if not history_complete:
            recording_frequency = "not_comparable_due_to_incomplete_retrieval"
            frequency_basis = "retrieval_incomplete"
        elif last_full_window_index >= 1:
            first_count = len(window_items_by_index.get(0, []))
            last_count = len(window_items_by_index.get(last_full_window_index, []))
            if last_count > first_count:
                recording_frequency = "increased"
            elif last_count < first_count:
                recording_frequency = "decreased"
            else:
                recording_frequency = "unchanged"
            frequency_basis = "record_count_per_equal_length_observation_window"
        else:
            recording_frequency = "not_comparable"
            frequency_basis = "fewer_than_two_complete_equal_length_windows"

        assessments.append({
            "subject_type": subject_type,
            "subject_id": subject_id,
            "attribute": attribute,
            "unit": unit or None,
            "status": "assessed" if history_complete else "partial_history",
            "observed_state": observed_state,
            "persistence_status": (
                persistence if history_complete
                else "not_established_due_to_incomplete_retrieval"
            ),
            "recording_frequency": recording_frequency,
            "recording_frequency_basis": frequency_basis,
            "window_days": window_days,
            "first_event_day": first_day.isoformat(),
            "last_event_day": last_day.isoformat(),
            "distinct_event_days": len(distinct_days),
            "record_count": len(items),
            "observation_gap_threshold_days": window_days,
            "observation_gap_status": (
                "unknown_due_to_incomplete_retrieval" if not history_complete else
                "recording_gaps_present" if candidate_recording_gaps else
                "no_internal_gap_exceeds_threshold"
            ),
            "observation_gap_candidate_count": len(candidate_recording_gaps),
            "observation_gaps": observation_gaps,
            "observation_gaps_truncated": history_complete and len(candidate_recording_gaps) > 12,
            "distinct_reporter_count": len({
                item["reporter_key"] for item in items if item["reporter_key"]
            }),
            "source_independence_status": source_independence_status,
            "source_lineage_scope_truncated": source_lineage_scope_truncated,
            "source_lineage_links_examined": sum(
                len(item.get("source_lineage") or []) for item in items
            ),
            "conflicting_event_days": [day.isoformat() for day in sorted(conflicting_days)],
            "window_count": len(windows),
            "windows_returned": min(len(windows), 12),
            "windows_truncated": len(windows) > 12,
            "windows": windows[:12],
            "supporting_record_ids": [item["record_id"] for item in items[:40]],
            "supporting_records_truncated": len(items) > 40,
            "interpretation_limit": (
                "This compares structured reports for the same subject, attribute and unit. "
                "It describes recorded values and recording frequency only. A higher or lower record "
                "count may reflect documentation frequency, not a change in the person's condition. "
                "Long intervals without recorded observations describe gaps in the recorded history, not proof that no care events occurred. "
                "It does not establish independent corroboration, clinical improvement, deterioration, cause, or what happened between observations."
                + (
                    " Saved source reviews disagree about whether some records came from separate sources. They are not counted as independent until reviewed."
                    if source_independence_status == "independence_conflict_requires_review" else
                    " A source relationship is awaiting correction review and is excluded from lineage grouping; independence is not established."
                    if source_independence_status == "lineage_review_required" else
                    " Some linked records share a source lineage and must not be counted as independent confirmations."
                    if source_independence_status == "shared_origin_detected" else
                    " Some records share an identified source lineage, and other lineage links remain unchecked; independent confirmation is not established."
                    if source_independence_status == "shared_origin_detected_and_scope_incomplete" else
                    " Source lineage could not be fully checked; independence is not established."
                    if source_independence_status == "lineage_unavailable" else
                    " The lineage scan was incomplete; source independence is not established."
                    if source_independence_status == "lineage_scope_incomplete" else
                    " Source independence was not established by this comparison."
                )
                + (
                    " Retrieval was incomplete, so persistence and absence conclusions are withheld."
                    if not history_complete else ""
                )
            ),
        })

    assessments.sort(key=lambda item: (
        item["last_event_day"], item["subject_type"], item["subject_id"],
        item["attribute"], item.get("unit") or "",
    ), reverse=True)
    return assessments[:max_assessments]


def build_historical_understanding(context: dict[str, Any], query: str | None = None) -> dict[str, Any]:
    sources = context.get("sources") if isinstance(context.get("sources"), dict) else {}
    retrieval_contract = context.get("retrieval_contract") if isinstance(context.get("retrieval_contract"), dict) else {}
    person_scope = str(retrieval_contract.get("person_scope") or "").strip()
    evidence, preferences, changes, corrections, conflicts, missing = [], [], [], [], [], []
    longitudinal_attribute_records: list[dict[str, Any]] = []
    document_sources: list[dict[str, Any]] = []
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    attribute_records: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    source_names = ("events", "evidence_observations", "assertions", "facts", "evidence", "caregiver_observations", "caregiver_perspectives", "caregiver_contexts", "document_extractions", "decisions", "baselines", "change_analyses", "care_state_revisions", "timeline", "corrections")
    for name in source_names:
        source = sources.get(name) or {}
        for row in source.get("items", []) if isinstance(source.get("items"), list) else []:
            if not isinstance(row, dict): continue
            info = str(row.get("information_status") or "").casefold()
            # Baselines are projected in their own governed lane below; they
            # are not ordinary evidence events or factual assertions.
            if name == "baselines":
                continue
            if name == "corrections":
                processing_status = str(row.get("processing_status") or "legacy_unverified").casefold()
                correction_limit = (
                    "The correction record is marked as processed. This projection does not independently verify its target relationship or the underlying care facts; the corrected wording remains the caregiver's corrected account, not independent verification."
                    if processing_status == "completed" else
                    "Correction processing failed. Do not assume the corrected wording replaced the original accepted record."
                    if processing_status == "failed" else
                    "The correction is pending or its processing state is unknown. Do not assume the corrected wording is the current accepted account."
                )
                corrections.append({
                    "record_id": str(row.get("id") or ""), "source_type": "corrections",
                    "target_type": row.get("target_type"), "target_id": row.get("target_id"),
                    "original_text": row.get("original_text"), "corrected_text": row.get("corrected_text"),
                    "reason": row.get("reason"), "status": processing_status,
                    "recorded_at": _iso(row.get("created_at")), "processed_at": _iso(row.get("processed_at")),
                    "recorded_by": row.get("caregiver_id"), "interpretation_limit": correction_limit,
                })
                continue
            if not _active(name, row):
                if info in RETIRED or row.get("superseded_by_observation_ids") or row.get("superseded_by_corrections") or row.get("pending_corrections"):
                    person_voice_attribution = _person_voice_attribution_from_row(row)
                    corrections.append({
                        "source_type": name,
                        "record_id": str(row.get("id") or ""),
                        "status": info or "superseded",
                        "correction_refs": row.get("superseded_by_observation_ids", []) or row.get("superseded_by_corrections", []) or row.get("pending_corrections", []),
                        "recorded_at": _iso(row.get("recorded_at") or row.get("created_at")),
                        "person_voice_category": person_voice_attribution.get("category") if person_voice_attribution else None,
                        "person_voice_attribution": person_voice_attribution,
                        "interpretation_limit": str(row.get("interpretation_limit") or "This earlier version is retained for audit history and must not be presented as current accepted truth.")[:1000],
                    })
                continue
            body = _content(name, row)
            if name == "document_extractions":
                # Extracted text is useful source material, but it is not an
                # accepted LCR care fact until the caregiver reviews and accepts
                # a source-bound assertion. Keep it in a separate, explicitly
                # unreviewed lane so it cannot create patterns or preferences.
                document_sources.append({
                    "record_id": str(row.get("id") or ""),
                    "source_evidence_id": str(row.get("source_evidence_id") or ""),
                    "source_type": name,
                    "extraction_status": str(row.get("extraction_status") or "unknown").casefold(),
                    "recorded_at": _iso(row.get("created_at")),
                    "recorded_by": row.get("caregiver_id"),
                    "content": body,
                    "information_status": info or "document_extracted_unreviewed",
                    "interpretation_limit": str(
                        row.get("interpretation_limit")
                        or "Extracted document text is unreviewed source material, not an accepted care fact. Do not infer that a suggested detail was accepted."
                    )[:1000],
                })
                missing.append({
                    "record_id": str(row.get("id") or ""),
                    "source_type": name,
                    "status": info or "document_extracted_unreviewed",
                    "description": "A saved document has extracted text that remains source material until the caregiver reviews and accepts any care assertions.",
                })
                continue
            if not body: continue
            precision = str(row.get("occurred_at_precision") or row.get("event_time_precision") or "").casefold()
            event_time = _iso(row.get("occurred_at") or row.get("event_time") or row.get("effective_at") or row.get("observed_at"))
            if precision in {"unknown", "legacy_unverified"} or (not precision and row.get("time_provenance") == "server_recorded_at"):
                event_time, precision = None, precision or "legacy_unverified"
            event_timezone = row.get("occurred_at_timezone") or row.get("timezone") or row.get("timezone_name")
            event_day = _event_day(event_time, event_timezone)
            person_voice_attribution = _person_voice_attribution_from_row(row)
            person_voice_category = (
                person_voice_attribution.get("category")
                if person_voice_attribution else None
            )
            record = {
                "record_id": str(row.get("id") or ""), "source_type": name,
                "person_voice_category": person_voice_category or None,
                "person_voice_attribution": person_voice_attribution,
                "event_time": event_time, "event_day": event_day,
                "event_time_precision": precision or ("legacy_unverified" if event_time else "unknown"),
                "event_timezone": event_timezone,
                "time_provenance": row.get("time_provenance") or row.get("event_time_provenance"),
                "recorded_at": _iso(row.get("recorded_at") or row.get("report_time") or row.get("created_at") or row.get("uploaded_at") or row.get("ingested_at") or row.get("timestamp")),
                "recorded_by": (
                    row.get("updated_by_caregiver_id")
                    or row.get("reviewed_by_caregiver_id")
                    or row.get("created_by_caregiver_id")
                    or row.get("uploaded_by_caregiver_id")
                    or row.get("caregiver_id")
                ),
                # Only explicit reporter/observer attribution is a reporter.
                # A creator/uploader is the recorder unless the source type
                # itself is a caregiver-authored perspective.
                "reported_by": (
                    row.get("reported_by_caregiver_id")
                    or row.get("observer_caregiver_id")
                    or (row.get("caregiver_id") if name == "caregiver_perspectives" else None)
                ),
                "reported_by_label": row.get("reported_by_label") or row.get("observer_label"),
                "claim_type": row.get("claim_type"),
                "assertion_kind": row.get("assertion_kind"),
                "information_visibility": row.get("information_visibility"),
                "is_promoted_to_shared": row.get("is_promoted_to_shared"),
                "promoted_at": _iso(row.get("promoted_at")),
                "promoted_by_caregiver_id": row.get("promoted_by_caregiver_id"),
                "field": row.get("field") or row.get("attribute") or row.get("observation_type") or row.get("event_type") or row.get("claim_type"),
                "attribute": row.get("attribute"),
                # CareEvent rows are stored under one person-scoped LCR and
                # do not have separate subject columns. Their authenticated
                # person scope is therefore the explicit subject identity;
                # other source types must supply their own subject identity.
                "subject_type": row.get("subject_type") or ("person" if name == "events" and person_scope else None),
                "subject_id": row.get("subject_id") or (person_scope if name == "events" and person_scope else None),
                "epistemic_status": row.get("epistemic_status") or row.get("epistemic_state"),
                "information_status": row.get("information_status") or "source_record",
                "source_status": row.get("assertion_status") or row.get("evidence_status") or row.get("status"),
                "confidence": _safe_source_confidence(
                    row.get("confidence") if row.get("confidence") is not None
                    else row.get("confidence_score") if row.get("confidence_score") is not None
                    else row.get("source_confidence")
                ),
                "interpretation_limit": str(row.get("interpretation_limit") or "")[:1000] or None,
                "content": body,
                "evidence_ids": row.get("evidence_ids") if isinstance(row.get("evidence_ids"), list) else ([str(row.get("evidence_id"))] if row.get("evidence_id") else []),
            "source_lineage": row.get("source_lineage") if isinstance(row.get("source_lineage"), list) else [],
            }
            evidence.append(record)
            structured_value = (
                row.get("normalized_value")
                if row.get("normalized_value") not in (None, "")
                else row.get("value_text")
                if row.get("value_text") not in (None, "")
                else row.get("asserted_value")
                if row.get("asserted_value") not in (None, "")
                else row.get("fact_value")
                if row.get("fact_value") not in (None, "")
                else None
            )
            if (
                record.get("subject_type") and record.get("subject_id")
                and record.get("field") and event_day
                and isinstance(structured_value, (str, int, float))
                and not isinstance(structured_value, bool)
            ):
                longitudinal_attribute_records.append({
                    "record_id": record["record_id"],
                    "source_type": name,
                    "subject_type": record["subject_type"],
                    "subject_id": record["subject_id"],
                    "attribute": record["field"],
                    "unit": row.get("units") or row.get("unit"),
                    "value": str(structured_value),
                    "event_day": event_day,
                    "recorded_at": record["recorded_at"],
                    "reporter_key": record.get("reported_by") or record.get("reported_by_label"),
                    "epistemic_status": record.get("epistemic_status"),
                    "information_status": record.get("information_status"),
                    "source_lineage": record.get("source_lineage", []),
                })
            if name in {"events", "evidence_observations", "caregiver_observations"}:
                if name != "events" and "preference" in (
                    str(row.get("observation_kind") or "") + " "
                    + str(row.get("attribute") or "") + " "
                    + str(row.get("observation_type") or "")
                ).casefold():
                    preferences.append({
                        "record_id": record["record_id"], "subject": row.get("subject_label"),
                        "attribute": row.get("attribute"), "value": row.get("value_text") or row.get("normalized_value") or row.get("source_passage"),
                        "event_time": event_time, "event_day": event_day,
                        "event_time_precision": record["event_time_precision"],
                        "event_timezone": record["event_timezone"],
                        "recorded_at": record["recorded_at"],
                        "recorded_by": record["recorded_by"], "reported_by": record["reported_by"], "source_type": name,
                        "epistemic_status": record["epistemic_status"],
                    })
                key = (
                    str(row.get("subject_label") or row.get("subject_id") or "care recipient").strip().casefold(),
                    str(row.get("attribute") or row.get("observation_type") or row.get("event_type") or "observation").strip().casefold(),
                )
                value = str(
                    row.get("normalized_value") or row.get("value_text")
                    or row.get("observation_content") or row.get("description")
                    or row.get("title") or ""
                ).strip().casefold()
                if all(key) and value and event_time:
                    groups[(key[0], key[1], value)].append(record)
                    attribute_records[(key[0], key[1])].append({"record": record, "value": value, "event_day": record["event_day"] or str(event_time)[:10]})
            if name == "assertions" and ("preference" in str(row.get("assertion_kind") or "").casefold() or "preference" in str(row.get("field") or "").casefold()):
                preferences.append({
                    "record_id": record["record_id"], "subject": row.get("subject_id"),
                    "attribute": row.get("field"), "value": row.get("asserted_value"),
                    "event_time": event_time, "event_day": event_day,
                    "event_time_precision": record["event_time_precision"],
                    "event_timezone": record["event_timezone"],
                        "recorded_at": record["recorded_at"], "recorded_by": record["recorded_by"],
                    "reported_by": record["reported_by"], "source_type": name,
                    "epistemic_status": record["epistemic_status"],
                })
            elif name == "caregiver_perspectives" and "preference" in str(row.get("claim_type") or "").casefold():
                preferences.append({"record_id": record["record_id"], "subject": "care recipient", "attribute": row.get("claim_type"), "value": row.get("claim_content"), "event_time": None, "event_timezone": record["event_timezone"], "recorded_at": record["recorded_at"], "recorded_by": record["recorded_by"], "source_type": name, "epistemic_status": record["epistemic_status"]})
            if name in {"change_analyses", "care_state_revisions"}:
                changes.append({"record_id": record["record_id"], "source_type": name, "event_time": event_time, "recorded_at": record["recorded_at"], "description": body, "interpretation_limit": "A saved record change is not, by itself, proof of a real-world change."})
    for (subject, attribute), entries in attribute_records.items():
        by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for entry in entries:
            by_day[entry["event_day"]].append(entry)
        for event_day, day_entries in by_day.items():
            reporters = {str(entry["record"].get("reporter_key") or "").strip() for entry in day_entries} - {""}
            values = {entry["value"] for entry in day_entries}
            if len(reporters) > 1 and len(values) > 1:
                conflicts.append({
                    "source_type": "same_day_caregiver_report_disagreement", "subject": subject,
                    "attribute": attribute, "event_date": event_day, "status": "unresolved_report_disagreement",
                    "reports": [{"record_id": entry["record"]["record_id"], "reported_by": entry["record"].get("reported_by"),
                            "recorded_by": entry["record"].get("recorded_by"),
                                 "value": entry["value"], "event_time_precision": entry["record"].get("event_time_precision"),
                                 "recorded_at": entry["record"].get("recorded_at")} for entry in day_entries],
                    "interpretation_limit": "Different caregiver reports for the same attribute and event date are preserved as a disagreement. The system does not choose which report is correct.",
                })
    preference_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for item in preferences:
        if item.get("value") not in (None, ""):
            preference_groups[(str(item.get("subject") or "care recipient").casefold(), str(item.get("attribute") or "preference").casefold())].append(item)
    for (subject, attribute), rows in preference_groups.items():
        # Never compare event time on one statement with recording time on
        # another. Within a day, only exact timestamps can establish sequence.
        # Approximate/date-only reports with different values on the same day
        # are unordered and must not manufacture a preference transition.
        all_have_event_time = all(item.get("event_time") for item in rows)
        all_have_event_day = all(item.get("event_day") for item in rows)
        all_have_recorded_time = all(item.get("recorded_at") for item in rows)
        all_exact_event_times = all(
            item.get("event_time_precision") == "exact" for item in rows
        )
        if all_have_event_time and all_have_event_day and all_exact_event_times:
            instants = {
                item.get("record_id"): _event_instant(
                    item.get("event_time"), item.get("event_timezone")
                )
                for item in rows
            }
            if any(value is None for value in instants.values()):
                # Exact-looking wall-clock values without an explicit timezone
                # cannot establish cross-record chronology. Do not silently use
                # the server timezone or lexicographic offset ordering.
                continue
            ordering_basis = "event_time"
            ordered = sorted(rows, key=lambda item: (
                instants.get(item.get("record_id")), item.get("record_id") or ""
            ))
        elif all_have_event_time and all_have_event_day:
            values_by_day: dict[str, set[str]] = defaultdict(set)
            for item in rows:
                values_by_day[str(item["event_day"])].add(str(item.get("value")).casefold())
            if any(len(day_values) > 1 for day_values in values_by_day.values()):
                # Multiple values share a day but their approximate/date-only
                # event times cannot establish which preference came first.
                continue
            ordering_basis = "event_day"
            ordered = sorted(rows, key=lambda item: (
                item.get("event_day") or "", item.get("recorded_at") or "",
                item.get("record_id") or "",
            ))
        elif all_have_recorded_time:
            recorded_instants = {
                item.get("record_id"): _event_instant(item.get("recorded_at"))
                for item in rows
            }
            if any(value is None for value in recorded_instants.values()):
                # A recording timestamp without an explicit zone cannot safely
                # order records created in different application/database zones.
                continue
            ordering_basis = "recorded_at"
            ordered = sorted(rows, key=lambda item: (
                recorded_instants.get(item.get("record_id")), item.get("record_id") or ""
            ))
        else:
            # Without one complete, shared clock there is no defensible order.
            continue
        distinct = []
        for item in ordered:
            if not distinct or str(item.get("value")).casefold() != str(distinct[-1].get("value")).casefold():
                distinct.append(item)
        if len(distinct) > 1:
            changes.append({
                "source_type": "documented_preference_history", "subject": subject, "attribute": attribute,
                "ordering_basis": ordering_basis,
                "earlier": {"record_id": distinct[-2]["record_id"], "value": distinct[-2]["value"], "event_time": distinct[-2].get("event_time"), "recorded_at": distinct[-2].get("recorded_at"), "recorded_by": distinct[-2].get("recorded_by"), "reported_by": distinct[-2].get("reported_by"), "source_type": distinct[-2].get("source_type"), "epistemic_status": distinct[-2].get("epistemic_status")},
                "later": {"record_id": distinct[-1]["record_id"], "value": distinct[-1]["value"], "event_time": distinct[-1].get("event_time"), "recorded_at": distinct[-1].get("recorded_at"), "recorded_by": distinct[-1].get("recorded_by"), "reported_by": distinct[-1].get("reported_by"), "source_type": distinct[-1].get("source_type"), "epistemic_status": distinct[-1].get("epistemic_status")},
                "status": "documented_preference_change_candidate" if ordering_basis in {"event_time", "event_day"} else "documented_preference_report_sequence",
                "interpretation_limit": (
                    "The records document different preference statements at different event times. Confirm with the person or caregiver before treating the newer statement as a settled current preference."
                    if ordering_basis == "event_time" else
                    "The records document different preference statements on different event dates, but the exact within-day order is unknown. Confirm with the person or caregiver before treating the newer statement as a settled current preference."
                    if ordering_basis == "event_day" else
                    "The records were entered at different times, but their real-world effective dates are not all known. This is a reporting sequence, not proof that the person's preference changed."
                ),
            })
    resolution_history_by_conflict: dict[str, list[dict[str, Any]]] = defaultdict(list)
    resolution_source = sources.get("contradiction_resolution_events") or {}
    for event in resolution_source.get("items", []) if isinstance(resolution_source.get("items"), list) else []:
        if not isinstance(event, dict) or not event.get("contradiction_id"):
            continue
        resolution_history_by_conflict[str(event["contradiction_id"])].append({
            "event_id": str(event.get("id") or ""),
            "previous_status": event.get("previous_status"),
            "new_status": event.get("new_status"),
            "rationale": str(event.get("rationale") or "")[:1000] or None,
            "resolution_scope": str(event.get("resolution_scope") or "")[:1000] or None,
            "unresolved_remainder": str(event.get("unresolved_remainder") or "")[:1000] or None,
            "evidence_ids": event.get("evidence_ids") if isinstance(event.get("evidence_ids"), list) else [],
            "actor_caregiver_id": event.get("actor_caregiver_id"),
            "recorded_at": _iso(event.get("created_at")),
        })
    for history in resolution_history_by_conflict.values():
        instants = [_event_instant(item.get("recorded_at")) for item in history]
        if history and all(value is not None for value in instants):
            history.sort(key=lambda item: (
                _event_instant(item.get("recorded_at")), item.get("event_id") or ""
            ))
            for item in history:
                item["chronology_order"] = "exact_recorded_instant"
        else:
            # Without an explicit offset, lexical timestamp order can reverse
            # real instants across time zones. Keep a deterministic identifier
            # order for display, but do not imply that it is chronological.
            history.sort(key=lambda item: item.get("event_id") or "")
            for item in history:
                item["chronology_order"] = "recorded_timestamp_timezone_unknown"
    for name in ("contradictions", "conflicts", "reconciliations"):
        src = sources.get(name) or {}
        for row in src.get("items", []) if isinstance(src.get("items"), list) else []:
            if isinstance(row, dict):
                conflict_id = str(row.get("id") or "")
                conflicts.append({
                    "record_id": conflict_id,
                    "source_type": name,
                    "status": row.get("resolution_status") or row.get("status") or row.get("reconciliation_status"),
                    "description": str(row.get("description") or row.get("decision_notes") or row.get("conflict_type") or "Conflicting reports require review")[:1000],
                    "subject_type": row.get("subject_type"),
                    "subject_id": row.get("subject_id"),
                    "field": row.get("field"),
                    "event_id": row.get("event_id"),
                    "effective_from": _iso(row.get("effective_from")),
                    "effective_to": _iso(row.get("effective_to")),
                    "evidence_ids": row.get("evidence_ids") if isinstance(row.get("evidence_ids"), list) else [],
                    "source_assertion_ids": row.get("source_assertion_ids") if isinstance(row.get("source_assertion_ids"), list) else [],
                    "resolution_notes": str(row.get("resolution_notes") or row.get("decision_notes") or "")[:1000] or None,
                    "resolution_scope": str(row.get("resolution_scope") or "")[:1000] or None,
                    "unresolved_remainder": str(row.get("unresolved_remainder") or "")[:1000] or None,
                    "resolved_at": _iso(row.get("resolved_at") or row.get("reviewed_at")),
                    "resolved_by": row.get("resolved_by_caregiver_id") or row.get("reviewed_by_caregiver_id"),
                    "resolution_history": resolution_history_by_conflict.get(conflict_id, [])[-5:],
                    "resolution_history_count": len(resolution_history_by_conflict.get(conflict_id, [])),
                    "resolution_history_truncated": len(resolution_history_by_conflict.get(conflict_id, [])) > 5,
                    "resolution_attention": (
                        "unresolved_remainder"
                        if str(row.get("unresolved_remainder") or "").strip()
                        else "review_required"
                        if str(row.get("resolution_status") or row.get("status") or row.get("reconciliation_status") or "").casefold()
                        in {"unresolved", "open", "contested", "pending", "in_review", "partially_resolved"}
                        else "recorded_resolution"
                        if str(row.get("resolution_status") or row.get("status") or row.get("reconciliation_status") or "").casefold()
                        in {"resolved", "closed", "accepted"}
                        else "status_unclear"
                    ),
                    "interpretation_limit": "A recorded resolution describes the review decision and its stated scope. It does not independently verify the underlying care facts; any unresolved remainder stays unresolved. A resolved status does not close a separately recorded unresolved remainder.",
                })
    er = context.get("entity_resolution")
    if isinstance(er, dict): conflicts.extend({"source_type": "assertion_conflict", **x} for x in er.get("assertion_conflicts", [])[:8] if isinstance(x, dict))
    # Never attach a resolution event to a guessed or text-similar parent. If
    # its contradiction was not retrieved, expose the missing dependency
    # without presenting the orphan event's rationale as a care conclusion.
    retrieved_conflict_ids = {
        str(item.get("record_id") or "")
        for item in conflicts
        if isinstance(item, dict) and item.get("record_id")
    }
    for event in resolution_source.get("items", []) if isinstance(resolution_source.get("items"), list) else []:
        if not isinstance(event, dict) or not event.get("contradiction_id"):
            continue
        if str(event.get("contradiction_id")) not in retrieved_conflict_ids:
            missing.append({
                "record_id": str(event.get("id") or ""),
                "source_type": "contradiction_resolution_events",
                "status": "parent_contradiction_not_retrieved",
                "description": (
                    "A conflict-resolution history entry exists, but its parent contradiction "
                    "was not present in this retrieved history. The decision cannot be safely "
                    "attached to a care issue until that parent is retrieved."
                ),
            })
    # Put unresolved or partially resolved conflicts ahead of closed items.
    # Unknown states remain review-relevant; a status label alone is never
    # treated as evidence that the underlying care assertion is true.
    def conflict_priority(item: dict[str, Any]) -> tuple[int, str]:
        attention = str(item.get("resolution_attention") or "").casefold()
        priority = {
            "unresolved_remainder": 0,
            "review_required": 1,
            "status_unclear": 2,
            "recorded_resolution": 3,
        }.get(attention, 2)
        return priority, str(item.get("record_id") or "")
    conflicts.sort(key=conflict_priority)
    for name in ("information_gaps", "missing_information", "uncertainties", "open_questions"):
        src = sources.get(name) or {}
        for row in src.get("items", []) if isinstance(src.get("items"), list) else []:
            if isinstance(row, dict): missing.append({"record_id": str(row.get("id") or ""), "source_type": name, "description": str(row.get("description") or row.get("gap_reason") or row.get("field") or row.get("question") or row.get("topic") or "Information gap")[:1000], "status": row.get("status") or row.get("lifecycle_status")})
    for name, src in sources.items():
        if src.get("status") in {"failed", "partial", "unsearchable", "unavailable_schema", "unavailable_scope", "not_authorized"}:
            missing.append({"source_type": name, "status": src.get("status"), "description": str(src.get("interpretation_limit") or "This source could not be fully checked.")[:1000]})
    patterns = []
    for (subject, attribute, value), rows in groups.items():
        days = sorted({r["event_day"] for r in rows if r.get("event_day")})
        if len(days) >= 3:
            ordered_support = sorted(
                rows,
                key=lambda record: (
                    record.get("event_day") or "",
                    record.get("recorded_at") or "",
                    record.get("record_id") or "",
                ),
            )
            support = ordered_support[:12]
            epistemic_statuses = sorted({
                str(record.get("epistemic_status") or "unspecified").casefold()
                for record in ordered_support
            })
            precision_values = sorted({
                str(record.get("event_time_precision") or "unknown")
                for record in ordered_support
            })
            patterns.append({
                "subject": subject,
                "attribute": attribute,
                "value": value,
                "occurrence_count": len(days),
                "event_dates": days[:12],
                "supporting_record_ids": [record["record_id"] for record in support],
                "supporting_record_count": len(ordered_support),
                "supporting_records_truncated": len(ordered_support) > len(support),
                "supporting_records": [{
                    "record_id": record["record_id"],
                    "source_type": record.get("source_type"),
                    "event_day": record.get("event_day"),
                    "event_time_precision": record.get("event_time_precision"),
                    "epistemic_status": record.get("epistemic_status"),
                    "reported_by": record.get("reported_by"),
                } for record in support],
                "epistemic_statuses": epistemic_statuses,
                "event_time_precisions": precision_values,
                "status": "documented_recurrence_candidate",
                "interpretation_limit": (
                    "Repeated documentation across distinct event days supports a recurrence candidate only. "
                    "Review the linked reports and their epistemic status; repetition does not establish "
                    "cause, severity, diagnosis, or a clinical pattern."
                ),
            })
    # Different values on different event dates are documentation-change
    # candidates. Same-day disagreements are excluded from this comparison so a
    # conflict cannot be mislabelled as a temporal change.
    for (subject, attribute), entries in attribute_records.items():
        by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for entry in entries:
            by_day[entry["event_day"]].append(entry)
        stable_entries = [
            entry
            for day_entries in by_day.values()
            if len({entry["value"] for entry in day_entries}) == 1
            for entry in day_entries
        ]
        values = {entry["value"] for entry in stable_entries}
        dates = sorted({entry["event_day"] for entry in stable_entries})
        if len(values) > 1 and len(dates) >= 2:
            # Compare calendar-day groups, not approximate clock values.
            # Multiple same-day observations with one consistent value can
            # support a day-level comparison; their internal order is irrelevant.
            entries_by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for entry in stable_entries:
                entries_by_day[entry["event_day"]].append(entry)
            ordered_days = sorted(entries_by_day)
            earlier_day = ordered_days[-2]
            later_day = ordered_days[-1]
            earlier_ids = [
                entry["record"]["record_id"]
                for entry in entries_by_day[earlier_day]
            ]
            later_ids = [
                entry["record"]["record_id"]
                for entry in entries_by_day[later_day]
            ]
            changes.append({
                "source_type": "observed_value_comparison", "subject": subject, "attribute": attribute,
                "earlier_record_ids": earlier_ids[-5:],
                "later_record_ids": later_ids[-5:],
                "ordering_basis": "event_day",
                "event_dates": [earlier_day, later_day], "status": "documented_value_change_candidate",
                "interpretation_limit": "Different recorded values on different event dates may reflect context or reporting differences; same-day disagreements are kept separate. These records do not establish a real-world trend or cause.",
            })
    patterns.sort(key=lambda x: (-x["occurrence_count"], x["subject"], x["attribute"]))
    # Chronology is ordered at the precision actually supplied. Within a
    # calendar day, exact timestamps can be compared only when every record in
    # that day has exact precision. Approximate/date-only records are grouped by
    # day and ordered by report time solely for stable presentation, not as an
    # assertion about which event happened first.
    dated_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    undated_records: list[dict[str, Any]] = []
    for item in evidence:
        event_time = item.get("event_time")
        if event_time:
            dated_groups[item.get("event_day") or str(event_time)[:10]].append(item)
        else:
            undated_records.append(item)
    ordered_evidence: list[dict[str, Any]] = []
    for event_day in sorted(dated_groups):
        day_records = dated_groups[event_day]
        all_exact = all(item.get("event_time_precision") == "exact" for item in day_records)
        if all_exact:
            instants = [
                _event_instant(item.get("event_time"), item.get("event_timezone"))
                for item in day_records
            ]
            if all(value is not None for value in instants):
                day_records.sort(key=lambda item: (
                    _event_instant(item.get("event_time"), item.get("event_timezone")),
                    item.get("recorded_at") or "", item["record_id"],
                ))
                for item in day_records:
                    item["chronology_order"] = "exact_timestamp"
            else:
                day_records.sort(key=lambda item: (item.get("recorded_at") or "", item["record_id"]))
                for item in day_records:
                    item["chronology_order"] = "exact_clock_timezone_unknown"
        else:
            day_records.sort(key=lambda item: (item.get("recorded_at") or "", item["record_id"]))
            for item in day_records:
                item["chronology_order"] = "date_group_only"
        ordered_evidence.extend(day_records)
    undated_records.sort(key=lambda item: (item.get("recorded_at") or "", item["record_id"]))
    for item in undated_records:
        item["chronology_order"] = "event_time_unknown"
    evidence = ordered_evidence + undated_records
    dates = [x["event_time"] for x in evidence if x.get("event_time")]
    event_days = [x["event_day"] for x in evidence if x.get("event_day")]
    range_precisions = {x.get("event_time_precision") for x in evidence if x.get("event_time")}
    scan, complete = context.get("retrieval_scan_complete") is True, context.get("retrieval_projection_complete") is True
    limits = []
    if not evidence:
        limits.append("No relevant historical evidence was returned.")
        missing.append({
            "source_type": "historical_retrieval",
            "status": "not_documented",
            "description": "No relevant accepted historical evidence was found in the retrieved records. This does not establish that the event or condition did not occur.",
        })
    if not scan or not complete: limits.append("The available history was not completely retrieved; absence conclusions are not supported.")
    if len(set(event_days)) < 2: limits.append("There is insufficient dated history across multiple event days to establish a change over time.")
    if any(x.get("event_time_precision") in {"unknown", "legacy_unverified"} for x in evidence): limits.append("Some records have unknown or unverified event timing and cannot be placed precisely in event chronology.")
    temporal_cooccurrence_candidates = _build_temporal_cooccurrence_candidates(
        evidence,
        subject_scope=("person", person_scope) if person_scope else None,
    )
    # Retain the full candidate count until the shared projection limiter runs.
    # Otherwise the helper's own top-N slice makes a capped result look complete.
    trajectory_candidates = _build_trajectory_candidates(
        evidence,
        subject_scope=("person", person_scope) if person_scope else None,
        max_candidates=None,
    )
    longitudinal_attribute_assessments = _build_longitudinal_attribute_assessments(
        longitudinal_attribute_records,
        history_complete=bool(scan and complete),
        source_lineage_scope_truncated=bool(
            (context.get("evidence_lineage") or {}).get("scope_truncated")
            if isinstance(context.get("evidence_lineage"), dict) else False
        ),
    )
    projection_limits = {
        "evidence": 40,
        "document_sources": 20,
        "patterns": 12,
        "temporal_cooccurrence_candidates": 8,
        "trajectory_candidates": 12,
        "longitudinal_attribute_assessments": 12,
        "preferences": 20,
        "changes": 20,
        "conflicts": 20,
        "corrections": 20,
        "missing_information": 20,
    }
    projection_counts = {
        "evidence": len(evidence),
        "document_sources": len(document_sources),
        "patterns": len(patterns),
        "temporal_cooccurrence_candidates": len(temporal_cooccurrence_candidates),
        "trajectory_candidates": len(trajectory_candidates),
        "longitudinal_attribute_assessments": len(longitudinal_attribute_assessments),
        "preferences": len(preferences),
        "changes": len(changes),
        "conflicts": len(conflicts),
        "corrections": len(corrections),
        "missing_information": len(missing),
    }
    truncated_sections = [
        name for name, maximum in projection_limits.items()
        if projection_counts[name] > maximum
    ]
    if truncated_sections:
        limits.append(
            "The historical context reached its presentation limit for "
            + ", ".join(truncated_sections)
            + ". Additional retrieved records were not included in this context."
        )
    historical_projection_complete = not truncated_sections
    reproducibility = _build_source_snapshot_manifest(context)
    return {
        "contract_version": HISTORICAL_UNDERSTANDING_ALGORITHM_VERSION,
        "reproducibility": reproducibility,
        "query": (query or "")[:1000],
        "retrieval_status": (
            "available"
            if evidence and complete and scan and historical_projection_complete
            else "insufficient"
        ),
        "event_range": {
            "from": min(event_days) if event_days else None,
            "to": max(event_days) if event_days else None,
            "precision": "exact_day_bounds" if range_precisions == {"exact"} else "date_bounds_only_or_mixed" if event_days else "unknown",
        },
        "evidence": evidence[:projection_limits["evidence"]],
        "document_sources": document_sources[:projection_limits["document_sources"]],
        "patterns": patterns[:projection_limits["patterns"]],
        "temporal_cooccurrence_candidates": temporal_cooccurrence_candidates[:projection_limits["temporal_cooccurrence_candidates"]],
        "trajectory_candidates": trajectory_candidates[:projection_limits["trajectory_candidates"]],
        "longitudinal_attribute_assessments": longitudinal_attribute_assessments[:projection_limits["longitudinal_attribute_assessments"]],
        "preferences": preferences[:projection_limits["preferences"]],
        "personal_baseline_understanding": _build_personal_baseline_understanding(sources),
        "relationships": _build_relationship_understanding(sources),
        "decision_support": _build_decision_outcome_understanding(sources),
        "caregiver_perspectives": _build_caregiver_perspective_understanding(sources),
        "changes": changes[:projection_limits["changes"]],
        "conflicts": conflicts[:projection_limits["conflicts"]],
        "corrections": corrections[:projection_limits["corrections"]],
        "missing_information": missing[:projection_limits["missing_information"]],
        "limitations": limits,
        "coverage": {
            "history_coverage": context.get("history_coverage"),
            "retrieval_scan_complete": scan,
            "retrieval_projection_complete": complete,
            "historical_projection_complete": historical_projection_complete,
            "truncated_sections": truncated_sections,
            "projection_counts": projection_counts,
            "projection_limits": projection_limits,
            "missing_required_sources": context.get("missing_required_sources", []),
            "missing_optional_sources": context.get("missing_optional_sources", []),
        },
        "interpretation_boundary": "Only linked source records support these results. Repeated records are not proof of causation or diagnosis. Missing documentation is not evidence that an event did not occur.",
    }

