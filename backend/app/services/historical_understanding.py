"""Read-only, deterministic historical understanding over canonical LCR projections."""
from __future__ import annotations
from collections import defaultdict
from datetime import date, datetime
from typing import Any

RETIRED = {"historical_event", "historical_observation", "historical_evidence", "historical_fact", "unprocessed_capture", "event_correction_pending", "event_currentness_unknown", "observation_currentness_unknown"}
WITHDRAWN = {"withdrawn", "retracted", "superseded", "deleted", "deleted_by_caregiver", "rejected"}


def _iso(v: Any) -> str | None:
    if v is None: return None
    if isinstance(v, (datetime, date)): return v.isoformat()
    return str(v).strip() or None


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
    if status in WITHDRAWN or epistemic in WITHDRAWN or information_status in RETIRED:
        return False
    if row.get("superseded_by_observation_ids") or row.get("superseded_by_corrections") or row.get("pending_corrections"):
        return False
    return not (source == "events" and status in {"invalidated", "superseded", "retracted", "withdrawn", "deleted", "unparsed_raw"})


def build_historical_understanding(context: dict[str, Any], query: str | None = None) -> dict[str, Any]:
    sources = context.get("sources") if isinstance(context.get("sources"), dict) else {}
    evidence, preferences, changes, corrections, conflicts, missing = [], [], [], [], [], []
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    source_names = ("events", "evidence_observations", "assertions", "facts", "evidence", "caregiver_observations", "caregiver_perspectives", "caregiver_contexts", "document_extractions", "decisions", "change_analyses", "care_state_revisions", "timeline", "corrections")
    for name in source_names:
        source = sources.get(name) or {}
        for row in source.get("items", []) if isinstance(source.get("items"), list) else []:
            if not isinstance(row, dict): continue
            info = str(row.get("information_status") or "").casefold()
            if name == "corrections":
                corrections.append({
                    "record_id": str(row.get("id") or ""), "source_type": "corrections",
                    "target_type": row.get("target_type"), "target_id": row.get("target_id"),
                    "original_text": row.get("original_text"), "corrected_text": row.get("corrected_text"),
                    "reason": row.get("reason"), "status": row.get("processing_status"),
                    "recorded_at": _iso(row.get("created_at")), "recorded_by": row.get("caregiver_id"),
                })
                continue
            if not _active(name, row):
                if info in RETIRED or row.get("superseded_by_observation_ids") or row.get("superseded_by_corrections") or row.get("pending_corrections"):
                    corrections.append({"source_type": name, "record_id": str(row.get("id") or ""), "status": info or "superseded", "correction_refs": row.get("superseded_by_observation_ids", []) or row.get("superseded_by_corrections", []) or row.get("pending_corrections", []), "recorded_at": _iso(row.get("recorded_at") or row.get("created_at"))})
                continue
            body = _content(name, row)
            if not body: continue
            precision = str(row.get("occurred_at_precision") or row.get("event_time_precision") or "").casefold()
            event_time = _iso(row.get("occurred_at") or row.get("event_time") or row.get("effective_at") or row.get("observed_at"))
            if precision in {"unknown", "legacy_unverified"} or (not precision and row.get("time_provenance") == "server_recorded_at"):
                event_time, precision = None, precision or "legacy_unverified"
            record = {
                "record_id": str(row.get("id") or ""), "source_type": name,
                "event_time": event_time, "event_time_precision": precision or ("legacy_unverified" if event_time else "unknown"),
                "event_timezone": row.get("occurred_at_timezone") or row.get("timezone") or row.get("timezone_name"),
                "time_provenance": row.get("time_provenance") or row.get("event_time_provenance"),
                "recorded_at": _iso(row.get("recorded_at") or row.get("report_time") or row.get("created_at") or row.get("uploaded_at") or row.get("ingested_at") or row.get("timestamp")),
                "recorded_by": row.get("created_by_caregiver_id") or row.get("reported_by_caregiver_id") or row.get("uploaded_by_caregiver_id") or row.get("observer_caregiver_id") or row.get("caregiver_id"),
                "epistemic_status": row.get("epistemic_status") or row.get("epistemic_state"),
                "information_status": row.get("information_status") or "source_record", "content": body,
                "evidence_ids": row.get("evidence_ids") if isinstance(row.get("evidence_ids"), list) else ([str(row.get("evidence_id"))] if row.get("evidence_id") else []),
            }
            evidence.append(record)
            if name in {"events", "evidence_observations", "caregiver_observations"}:
                if name != "events" and "preference" in (
                    str(row.get("observation_kind") or "") + " "
                    + str(row.get("attribute") or "") + " "
                    + str(row.get("observation_type") or "")
                ).casefold():
                    preferences.append({
                        "record_id": record["record_id"], "subject": row.get("subject_label"),
                        "attribute": row.get("attribute"), "value": row.get("value_text"),
                        "event_time": event_time, "recorded_at": record["recorded_at"],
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
            if name == "assertions" and ("preference" in str(row.get("assertion_kind") or "").casefold() or "preference" in str(row.get("field") or "").casefold()):
                preferences.append({"record_id": record["record_id"], "subject": row.get("subject_id"), "attribute": row.get("field"), "value": row.get("asserted_value"), "event_time": event_time, "recorded_at": record["recorded_at"], "epistemic_status": record["epistemic_status"]})
            elif name == "caregiver_perspectives" and "preference" in str(row.get("claim_type") or "").casefold():
                preferences.append({"record_id": record["record_id"], "subject": row.get("caregiver_id"), "attribute": row.get("claim_type"), "value": row.get("claim_content"), "event_time": None, "recorded_at": record["recorded_at"], "epistemic_status": record["epistemic_status"]})
            if name in {"change_analyses", "care_state_revisions"}:
                changes.append({"record_id": record["record_id"], "source_type": name, "event_time": event_time, "recorded_at": record["recorded_at"], "description": body, "interpretation_limit": "A saved record change is not, by itself, proof of a real-world change."})
    for name in ("contradictions", "conflicts", "reconciliations"):
        src = sources.get(name) or {}
        for row in src.get("items", []) if isinstance(src.get("items"), list) else []:
            if isinstance(row, dict):
                conflicts.append({"record_id": str(row.get("id") or ""), "source_type": name, "status": row.get("resolution_status") or row.get("status") or row.get("reconciliation_status"), "description": str(row.get("description") or row.get("decision_notes") or row.get("conflict_type") or "Conflicting reports require review")[:1000], "evidence_ids": row.get("evidence_ids") if isinstance(row.get("evidence_ids"), list) else []})
    er = context.get("entity_resolution")
    if isinstance(er, dict): conflicts.extend({"source_type": "assertion_conflict", **x} for x in er.get("assertion_conflicts", [])[:8] if isinstance(x, dict))
    for name in ("information_gaps", "missing_information", "uncertainties", "open_questions"):
        src = sources.get(name) or {}
        for row in src.get("items", []) if isinstance(src.get("items"), list) else []:
            if isinstance(row, dict): missing.append({"record_id": str(row.get("id") or ""), "source_type": name, "description": str(row.get("description") or row.get("gap_reason") or row.get("field") or row.get("question") or row.get("topic") or "Information gap")[:1000], "status": row.get("status") or row.get("lifecycle_status")})
    for name, src in sources.items():
        if src.get("status") in {"failed", "partial", "unsearchable", "unavailable_schema", "unavailable_scope", "not_authorized"}:
            missing.append({"source_type": name, "status": src.get("status"), "description": str(src.get("interpretation_limit") or "This source could not be fully checked.")[:1000]})
    patterns = []
    for (subject, attribute, value), rows in groups.items():
        days = sorted({r["event_time"][:10] for r in rows if r.get("event_time")})
        if len(days) >= 3:
            patterns.append({"subject": subject, "attribute": attribute, "value": value, "occurrence_count": len(days), "event_dates": days[:12], "supporting_record_ids": [r["record_id"] for r in rows[:12]], "status": "documented_recurrence_candidate", "interpretation_limit": "Repeated documentation does not establish cause, severity, or a clinical pattern."})
    # Different values for the same subject/attribute are surfaced as
    # documentation-change candidates, never as proof of a real-world trend.
    by_attribute: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for (subject, attribute, _value), rows in groups.items():
        by_attribute[(subject, attribute)].extend(rows)
    for (subject, attribute), rows in by_attribute.items():
        values = {str(row.get("content") or "").casefold() for row in rows}
        dates = sorted({row["event_time"][:10] for row in rows if row.get("event_time")})
        if len(values) > 1 and len(dates) >= 2:
            ordered = sorted(rows, key=lambda row: (row.get("event_time") or "", row.get("recorded_at") or ""))
            changes.append({
                "source_type": "observed_value_comparison", "subject": subject, "attribute": attribute,
                "earlier_record_ids": [row["record_id"] for row in ordered[:-1][-5:]],
                "later_record_ids": [ordered[-1]["record_id"]],
                "event_dates": dates[-12:], "status": "documented_value_change_candidate",
                "interpretation_limit": "Different recorded values may reflect context or reporting differences; they do not establish a real-world trend or cause.",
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
            dated_groups[str(event_time)[:10]].append(item)
        else:
            undated_records.append(item)
    ordered_evidence: list[dict[str, Any]] = []
    for event_day in sorted(dated_groups):
        day_records = dated_groups[event_day]
        all_exact = all(item.get("event_time_precision") == "exact" for item in day_records)
        if all_exact:
            day_records.sort(key=lambda item: (item.get("event_time") or "", item.get("recorded_at") or "", item["record_id"]))
            for item in day_records:
                item["chronology_order"] = "exact_timestamp"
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
    event_days = [str(value)[:10] for value in dates]
    range_precisions = {x.get("event_time_precision") for x in evidence if x.get("event_time")}
    scan, complete = context.get("retrieval_scan_complete") is True, context.get("retrieval_projection_complete") is True
    limits = []
    if not evidence: limits.append("No relevant historical evidence was returned.")
    if not scan or not complete: limits.append("The available history was not completely retrieved; absence conclusions are not supported.")
    if len(dates) < 2: limits.append("There is insufficient dated history to establish a change over time.")
    if any(x.get("event_time_precision") in {"unknown", "legacy_unverified"} for x in evidence): limits.append("Some records have unknown or unverified event timing and cannot be placed precisely in event chronology.")
    return {"contract_version": "historical-understanding.v1", "query": (query or "")[:1000], "retrieval_status": "available" if evidence and complete and scan else "insufficient", "event_range": {"from": min(event_days) if event_days else None, "to": max(event_days) if event_days else None, "precision": "exact_day_bounds" if range_precisions == {"exact"} else "date_bounds_only_or_mixed" if event_days else "unknown"}, "evidence": evidence[:40], "patterns": patterns[:12], "preferences": preferences[:20], "changes": changes[:20], "conflicts": conflicts[:20], "corrections": corrections[:20], "missing_information": missing[:20], "limitations": limits, "coverage": {"history_coverage": context.get("history_coverage"), "retrieval_scan_complete": scan, "retrieval_projection_complete": complete, "missing_required_sources": context.get("missing_required_sources", []), "missing_optional_sources": context.get("missing_optional_sources", [])}, "interpretation_boundary": "Only linked source records support these results. Repeated records are not proof of causation or diagnosis. Missing documentation is not evidence that an event did not occur."}
