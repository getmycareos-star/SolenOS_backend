"""Deterministic Universal Care Handoff Engine; no model controls content selection."""
from datetime import datetime, timezone
from typing import Any

POLICY_VERSION = "uche-deterministic-v1"
TEMPORAL_POLICY_VERSION = "uche-temporal-v1"
SUPPORTED_STANDARD_WINDOWS = (7, 30, 60, 90, 120, 240, 365)

FAMILY = {
    "start_here": {"care_facts", "care_events", "care_transitions", "care_timeline_entries"},
    "current_status": {"care_facts", "care_events", "care_assertions", "caregiver_observations", "caregiver_perspectives"},
    "daily_routine": {"caregiver_profiles", "caregiver_contexts", "caregiver_activities", "caregiver_observations"},
    "health_medication": {"appointments", "medications", "care_assertions", "evidence_review_records"},
    "next_actions": {"actions", "care_decisions", "open_questions", "information_gaps", "caregiver_responsibilities", "caregiver_handoffs", "responsibility_gaps", "open_loop_records", "open_loop_intelligence"},
    "safety_contingencies": {"care_events", "care_transitions", "care_facts", "open_questions"},
    "family_coordination": {"caregiver_profiles", "caregiver_roles", "caregiver_responsibilities", "caregiver_handoffs", "caregiver_contexts", "care_network_relationships", "responsibility_gaps", "perspective_conflicts", "duplicate_actions", "caregiver_activities"},
    "person_voice": set(),
    "conflicts": {"contradictions"},
    "uncertainty": {"perspective_conflicts"},
    "documents": {"evidence_uploads", "document_records"},
}
PROFESSIONAL = {
    "transition_summary": {"care_facts", "care_timeline_entries", "care_events", "care_transitions", "caregiver_profiles", "caregiver_roles", "caregiver_responsibilities", "caregiver_handoffs", "responsibility_gaps"},
    "baseline": {"care_facts", "care_timeline_entries", "care_events", "care_assertions"},
    "provenance": {"care_facts", "care_timeline_entries", "care_events", "care_transitions", "appointments", "actions", "care_decisions", "open_questions", "information_gaps", "caregiver_observations", "caregiver_perspectives", "caregiver_handoffs", "evidence_review_records"},
    "medication_reconciliation": {"medications", "care_assertions", "evidence_review_records", "evidence_claim_assessments"},
    "clinical_functional": {"care_events", "care_facts", "care_assertions", "caregiver_observations"},
    "problems_uncertainty": {"open_questions", "information_gaps", "uncertainty_assessments", "contradictions", "perspective_conflicts", "responsibility_gaps", "duplicate_actions"},
    "care_plan": {"care_decisions", "actions", "decision_outcomes", "care_action_outcomes"},
    "action_register": {"actions", "care_decisions", "open_questions", "information_gaps", "caregiver_responsibilities", "caregiver_handoffs", "responsibility_gaps", "open_loop_records", "open_loop_intelligence"},
    "person_family_context": {"caregiver_profiles", "caregiver_roles", "caregiver_contexts", "care_network_relationships", "caregiver_observations", "caregiver_perspectives"},
    "transition_details": {"care_transitions", "appointments", "care_events"},
    "contingency": {"care_events", "care_decisions", "open_questions"},
    "integrity": {"care_facts", "care_timeline_entries", "care_events", "care_transitions", "appointments", "actions", "care_decisions", "open_questions", "information_gaps", "evidence_review_records"},
}
TITLES = {
    "start_here":"What matters most right now","current_status":"How the person is doing",
    "daily_routine":"How to care for them","health_medication":"Health and medication information",
    "next_actions":"What needs to happen next","safety_contingencies":"Safety and documented contingencies",
    "family_coordination":"Family coordination","transition_summary":"Transition summary and current situation",
    "baseline":"Relevant history and baseline","provenance":"Evidence and provenance register",
    "medication_reconciliation":"Medication information and reconciliation status",
    "clinical_functional":"Documented clinical and functional observations",
    "problems_uncertainty":"Open concerns, conflicts and uncertainty","care_plan":"Recorded care decisions and actions",
    "action_register":"Action register and accountability","person_family_context":"Person-centred and family context",
    "transition_details":"Transition-specific information","contingency":"Documented contingency information",
    "integrity":"Record integrity and coverage",
    "person_voice":"Person's perspective and wishes",
    "conflicts":"Conflicting care information",
    "uncertainty":"Conflicting or uncertain information",
    "documents":"Information from documents",
}
PRESERVE = {"open_loop_records","open_loop_intelligence","open_questions","information_gaps","contradictions","perspective_conflicts","caregiver_handoffs","care_decisions","decision_outcomes","care_action_outcomes","care_events"}


def _iso(value: Any) -> str | None:
    if value is None: return None
    if isinstance(value, datetime):
        if value.tzinfo is None: value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


def _category(table: str, audience: str, details: dict[str, Any] | None = None) -> str:
    details = details if isinstance(details, dict) else {}
    field_name = str(details.get("field") or "").casefold()
    source_context = details.get("source_context") if isinstance(details.get("source_context"), dict) else {}
    if table == "care_assertions" and "medication" in field_name:
        return "health_medication" if audience == "family" else "medication_reconciliation"
    if source_context.get("kind") == "persons_voice":
        if source_context.get("source_kind") == "caregiver_interpretation":
            return "uncertainty" if audience == "family" else "problems_uncertainty"
        return "person_voice" if audience == "family" else "person_family_context"
    mapping = FAMILY if audience == "family" else PROFESSIONAL
    return next((key for key, tables in mapping.items() if table in tables),
                "family_coordination" if audience == "family" else "provenance")


def _density(days: int) -> tuple[str, str]:
    if days <= 7: return "event_level", "detailed_recent_continuity"
    if days <= 30: return "event_level_with_context", "recent_care_overview"
    if days <= 90: return "chronology_and_recurrence", "extended_care_review"
    if days <= 120: return "longitudinal_milestones", "four_month_care_history"
    if days <= 240: return "major_events_and_open_threads", "extended_longitudinal_history"
    return "annual_milestones_and_open_threads", "annual_care_continuity"


def _timeline_buckets(items: list[dict[str, Any]], days: int) -> list[dict[str, Any]]:
    """Group source references by event time without substituting recorded time."""
    buckets: dict[str, dict[str, Any]] = {}
    for item in items:
        raw = item.get("event_at")
        if not raw:
            key, label, basis = "event_time_not_recorded", "Event time not recorded", "unknown"
        else:
            try:
                parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                if days <= 30:
                    key = parsed.astimezone(timezone.utc).date().isoformat()
                    label, basis = key, "event_time"
                elif days <= 90:
                    iso = parsed.astimezone(timezone.utc).isocalendar()
                    key = f"{iso.year}-W{iso.week:02d}"
                    label, basis = key, "event_time"
                else:
                    key = parsed.astimezone(timezone.utc).strftime("%Y-%m")
                    label, basis = key, "event_time"
            except (TypeError, ValueError):
                key, label, basis = "event_time_unparseable", "Event time unavailable", "unknown"
        bucket = buckets.setdefault(key, {
            "period_key": key, "label": label, "time_basis": basis,
            "record_count": 0, "source_refs": [], "source_tables": [],
        })
        bucket["record_count"] += 1
        bucket["source_refs"].append(item["source_ref"])
        table = item.get("source_table")
        if table and table not in bucket["source_tables"]:
            bucket["source_tables"].append(table)
    return [buckets[key] for key in sorted(buckets)]


def compare_handoff_sources(previous_records: list[dict[str, Any]], current_records: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare source snapshots without interpreting missing rows as deletion or resolution."""
    def index(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        result = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            table, ident = row.get("source_table"), row.get("source_id")
            if table and ident:
                result[f"{table}:{ident}"] = row
        return result

    previous, current = index(previous_records), index(current_records)
    added = sorted(set(current) - set(previous))
    not_returned = sorted(set(previous) - set(current))
    common = set(previous) & set(current)
    comparable = {
        ref for ref in common
        if isinstance(previous[ref].get("source_fingerprint"), str)
        and isinstance(current[ref].get("source_fingerprint"), str)
    }
    changed = sorted(
        ref for ref in comparable
        if previous[ref].get("source_fingerprint") != current[ref].get("source_fingerprint")
    )
    unchanged = sorted(
        ref for ref in comparable
        if previous[ref].get("source_fingerprint") == current[ref].get("source_fingerprint")
    )
    unverified = sorted(common - comparable)
    return {
        "status": "compared",
        "comparison_basis": "source_reference_and_source_fingerprint",
        "added_source_refs": added,
        "changed_source_refs": changed,
        "unchanged_source_refs": unchanged,
        "comparison_unverified_source_refs": unverified,
        "not_returned_in_current_selection_refs": not_returned,
        "counts": {
            "added": len(added), "changed": len(changed),
            "unchanged": len(unchanged), "unverified": len(unverified),
            "not_returned": len(not_returned),
        },
        "interpretation_limit": (
            "A source not returned in the current selection is not evidence that it was deleted, resolved, "
            "or did not happen. A changed fingerprint identifies a changed source snapshot, not clinical significance. "
            "This comparison is not a rate, trend, or outcome comparison."
        ),
    }


def build_deterministic_handoff(*, records: list[dict[str, Any]], audience: str, purpose: str,
    window_days: int, window_mode: str, window_start: datetime, window_end: datetime,
    source_statuses: dict[str, Any], retrieval_complete: bool, partial_sources: list[str]) -> dict[str, Any]:
    if audience not in {"family","professional"}: raise ValueError("unsupported_handoff_audience")
    if not 1 <= int(window_days) <= 365: raise ValueError("handoff_window_out_of_range")
    if window_mode not in {"rolling","fixed"}: raise ValueError("unsupported_handoff_window_mode")
    mapping = FAMILY if audience == "family" else PROFESSIONAL
    grouped = {key: [] for key in mapping}
    selected = sorted((r for r in records if isinstance(r,dict) and r.get("source_id") and r.get("source_table")),
        key=lambda r:(str(r.get("event_at") or r.get("recorded_at") or ""),str(r.get("recorded_at") or ""),str(r.get("source_table")),str(r.get("source_id"))))
    rendered = []
    for r in selected:
        table = str(r["source_table"])
        category = _category(table, audience, r.get("details"))
        source_ref = f"{table}:{r['source_id']}"
        source_text = str(r.get("text") or "").strip()
        if not source_text: continue
        item = {
            "section": TITLES.get(category, "Care record"), "section_key": category,
            "summary": source_text[:1200], "supporting_quote": source_text[:1200], "text": source_text[:1200],
            "source_text_length": len(source_text), "source_text_truncated": len(source_text) > 1200,
            "source_ref": source_ref, "source_table": table, "source_id": str(r["source_id"]),
            "epistemic_status": r.get("epistemic_status") or "not_recorded",
            "record_status": r.get("record_status") or "not_recorded",
            "event_at": _iso(r.get("event_at")), "recorded_at": _iso(r.get("recorded_at")),
            "due_at": _iso(r.get("due_at")), "source_attribution": r.get("source_attribution"),
            "evidence_ids": list(r.get("evidence_ids") or []), "stale_warning": bool(r.get("stale_warning")),
            "details": r.get("details") if isinstance(r.get("details"),dict) else {},
            "event_time_precision": (r.get("details") or {}).get("occurred_at_precision") if isinstance(r.get("details"),dict) else None,
            "event_timezone": (r.get("details") or {}).get("occurred_at_timezone") if isinstance(r.get("details"),dict) else None,
            "conflict_context": ({
                key: (r.get("details") or {}).get(key)
                for key in ("resolution_status", "source_assertion_ids", "resolution_scope", "unresolved_remainder")
                if isinstance(r.get("details"),dict) and (r.get("details") or {}).get(key) is not None
            } if isinstance(r.get("details"),dict) else {}),
            "semantic_entailment_status": "source_text_only_no_paraphrase",
            "interpretation_limit": "Source text is not an independent clinical assessment. Review attribution, time and status before sharing.",
        }
        grouped.setdefault(category, []).append(item)
        rendered.append(item)
    groups = []
    for key, title in TITLES.items():
        if key not in mapping: continue
        items = grouped.get(key, [])
        groups.append({"key":key,"title":title,"status":"available" if items else "no_records_returned",
            "items":items,"record_count":len(items),
            **({} if items else {"coverage_note":"No matching records were returned. This does not establish that nothing happened."})})
    density, presentation = _density(window_days)
    return {
        "status":"generated" if rendered or retrieval_complete else "source_only_fallback",
        "provider":"solenos","model":None,"authority":"deterministic_solenos_universal_care_handoff_engine",
        "generation_contract":"system_selected_exact_source_assembly","policy_version":POLICY_VERSION,
        "temporal_policy_version":TEMPORAL_POLICY_VERSION,
        "audience_protocol":"family_care_handoff_v1" if audience=="family" else "professional_care_handoff_v1",
        "purpose":purpose,"window":{"mode":window_mode,"days":window_days,"from":_iso(window_start),"to":_iso(window_end),
            "standard_period":window_days in SUPPORTED_STANDARD_WINDOWS,"supported_standard_periods":list(SUPPORTED_STANDARD_WINDOWS),
            "density":density,"presentation":presentation},
        "sections":rendered,"section_groups":groups,
        "timeline_buckets":_timeline_buckets(rendered, window_days),
        "sources_available":len(records),"sources_considered":len(rendered),
        "sources_represented":len({x["source_ref"] for x in rendered}),"sources_omitted":max(0,len(records)-len(rendered)),
        "sources_omitted_from_context_count":0,"sources_omitted_from_context_refs":[],
        "sources_considered_but_not_used_count":0,
        "source_selection_policy":"deterministic_protocol_category_and_complete_authorized_source_set_v1",
        "source_statuses":source_statuses,"retrieval_complete":bool(retrieval_complete),"partial_sources":list(partial_sources or []),
        "coverage_disclosure":"Some source adapters were partial or unavailable. Missing records are not evidence of absence."
            if partial_sources or not retrieval_complete else
            "Coverage reflects only the listed source adapters; it is not proof that all care activity was documented.",
        "semantic_entailment_status":"not_applicable_exact_source_text",
        "interpretation_limit":"The system selected and assembled authorized source records. It did not diagnose, infer causation, resolve conflicts, determine clinical significance, or verify caregiver reports. Event and recorded timestamps remain separate.",
    }
