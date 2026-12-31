"""Five deterministic navigation views over one authoritative LCR projection."""
from __future__ import annotations
from typing import Any
import json
from datetime import datetime, timezone

_RETIRED = {"withdrawn", "retracted", "superseded", "deleted", "rejected", "historical_event", "historical_observation", "historical_fact", "unprocessed_capture", "event_correction_pending", "event_currentness_unknown", "observation_currentness_unknown"}
_UNSURE = {"reconciliations", "conflicts", "uncertainties", "information_gaps", "missing_information", "open_questions"}
_FOLLOW_UP = {"follow_up_links", "follow_up_outcomes", "open_loop_records"}
_HAPPENED = {"events", "decision_outcomes", "action_outcomes", "follow_up_outcomes"}
_KNOWLEDGE = {"assertions", "facts", "medications", "allergies", "appointments", "documents", "evidence_observations", "caregiver_observations", "caregiver_contexts"}
_ESTABLISHED = {"verified", "confirmed", "established", "independently_verified"}

def _rows(value: Any) -> list[dict[str, Any]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []

def _state_summary(value: Any) -> str:
    if value is None:
        return "No prior state was recorded."
    if isinstance(value, str):
        try:
            import json
            value = json.loads(value)
        except (TypeError, ValueError):
            return "A saved state snapshot is available."
    if isinstance(value, dict):
        for key in ("title", "description", "asserted_value", "fact_value", "decision_text", "status", "state", "value"):
            candidate = value.get(key)
            if isinstance(candidate, (str, int, float)) and str(candidate).strip():
                return str(candidate).strip()[:500]
        return "A saved state snapshot is available; its fields are not summarized here."
    return "A saved state snapshot is available."


def _ref(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row.get("id") or ""),
        "source_collection": str(row.get("source_collection") or ""),
        "source_type": row.get("source_type"),
        "title": row.get("title") or row.get("kind") or "Care record",
        "description": row.get("description") or "",
        "status": row.get("status") or "status_unknown",
        "epistemic_state": row.get("epistemic_state") or row.get("epistemic_status") or "not_specified",
        "information_status": row.get("information_status"),
        "dependency_currentness": row.get("dependency_currentness"),
        "occurred_at": row.get("occurred_at"),
        "reported_at": row.get("reported_at"),
        "recorded_at": row.get("recorded_at"),
        "evidence_ids": list(row.get("evidence_ids") or []),
        "interpretation_limit": row.get("interpretation_limit"),
        "related_record_type": row.get("related_record_type"),
        "related_record_id": row.get("related_record_id"),
        "source_label": row.get("source_label"),
        "reported_by_label": row.get("reported_by_label"),
        "recorded_by_label": row.get("recorded_by_label"),
        "reporter_kind": row.get("reporter_kind"),
        "source_event_id": row.get("source_event_id"),
        "source_document_id": row.get("source_document_id"),
    }

def build_lcr_five_views(*, items: Any, source_coverage: Any, retrieval_status: str,
                         history_coverage: str, longitudinal_attribute_assessments: Any = None,
                         non_current_claims: Any = None, open_loop_records: Any = None,
                         event_records: Any = None, state_revisions: Any = None,
                         change_analyses: Any = None, source_records: Any = None) -> dict[str, Any]:
    """Create five traceable lenses; never promote reports or infer causation."""
    rows = _rows(items)
    raw_sources = source_records if isinstance(source_records, dict) else {}
    for source_name, source_payload in raw_sources.items():
        if source_name not in (_KNOWLEDGE | _UNSURE | _FOLLOW_UP | _HAPPENED):
            continue
        if source_name in {"events", "open_loop_records"}:
            # Events and Open Loops have dedicated projections below so their
            # correction filtering and dependency-review metadata are retained.
            continue
        for source_row in _rows(source_payload.get("items") if isinstance(source_payload, dict) else None):
            rows.append({**source_row, "source_collection": source_name})
    coverage = source_coverage if isinstance(source_coverage, dict) else {}
    non_current = non_current_claims if isinstance(non_current_claims, dict) else {}
    views: dict[str, list[dict[str, Any]]] = {
        "what_we_know": [], "what_happened": [], "what_changed": [],
        "what_is_uncertain": [], "what_needs_follow_up": [],
    }
    seen = {name: set() for name in views}

    def add(name: str, row: dict[str, Any], **extra: Any) -> None:
        key = (str(row.get("source_collection") or ""), str(row.get("id") or ""))
        if not key[1] or key in seen[name]:
            return
        seen[name].add(key)
        views[name].append({**_ref(row), **extra})

    for row in rows:
        source = str(row.get("source_collection") or "")
        status = str(row.get("status") or "").casefold()
        epistemic = str(row.get("epistemic_state") or row.get("epistemic_status") or "not_specified").casefold()
        currentness = str(row.get("dependency_currentness") or "current").casefold()
        information_status = str(row.get("information_status") or "").casefold()
        if source in _UNSURE or status in {"conflicting", "unknown", "needs_clarification"}:
            add("what_is_uncertain", row, uncertainty_kind=source or status)
        elif source in _FOLLOW_UP or row.get("kind") in {"Follow-up", "Open care responsibility"}:
            add("what_needs_follow_up", row, follow_up_status=status)
        elif (
            status not in _RETIRED
            and currentness == "current"
            and not any(token in information_status for token in (
                "blocked", "stale", "unknown", "conflicting", "incomplete",
                "uncertain", "missing", "not_current", "correction_pending",
            ))
        ):
            knowledge_state = ("established" if epistemic in _ESTABLISHED else
                               "reported_not_independently_verified" if epistemic in {"reported", "caregiver_reported", "caregiver_report", "unverified"} else
                               "epistemic_status_not_established")
            add("what_we_know", row, knowledge_state=knowledge_state)
        if source in _HAPPENED:
            add("what_happened", row, event_time_basis=("occurred_at" if row.get("occurred_at") else
                "recorded_at_fallback" if row.get("recorded_at") else "time_unknown"))

    # The current-care card intentionally selects only daily captures and
    # attention-worthy events. The historical view must still expose the full
    # bounded, person-scoped event source projection.
    retired_event_states = {"withdrawn", "retracted", "superseded", "deleted", "invalidated"}
    for event in _rows(event_records):
        status = str(event.get("status") or "").casefold()
        if status in retired_event_states:
            continue
        event_row = {
            **event,
            "source_collection": "events",
            "source_type": event.get("event_type") or "care_event",
            "epistemic_state": event.get("epistemic_status") or "caregiver_reported",
            "occurred_at": event.get("occurred_at"),
            "recorded_at": event.get("recorded_at") or event.get("created_at"),
        }
        add("what_happened", event_row,
            event_time_basis=("occurred_at" if event.get("occurred_at") else
                "recorded_at_fallback" if event.get("recorded_at") or event.get("created_at") else "time_unknown"))

    # Open responsibilities are canonical OpenLoopRecord rows. They are not
    # duplicated into current-care items, so project them directly from the
    # already person-scoped source scan rather than silently omitting them.
    closed_loop_states = {"completed", "closed", "resolved", "cancelled", "canceled", "deleted"}
    for loop in _rows(open_loop_records):
        status = str(loop.get("status") or "status_unknown").casefold()
        if status in closed_loop_states:
            continue
        loop_row = {
            **loop,
            "source_collection": "open_loop_records",
            "source_type": loop.get("source_type") or "open_loop_record",
            "epistemic_state": "caregiver_recorded_responsibility",
            "occurred_at": loop.get("requested_at") or loop.get("created_at"),
            "recorded_at": loop.get("created_at"),
            "related_record_type": loop.get("source_type"),
            "related_record_id": loop.get("source_id"),
        }
        add("what_needs_follow_up", loop_row,
            follow_up_status=status,
            owner_role=loop.get("owner_role"),
            owner_label=loop.get("owner_label"),
            assigned_caregiver_id=loop.get("assigned_caregiver_id"),
            deadline_at=loop.get("deadline_at"),
            deadline_source=loop.get("deadline_source"),
            priority=loop.get("priority"),
            dependency_blocked=bool(loop.get("dependency_blocked")),
            dependency_review_required=bool(loop.get("dependency_review_required")),
            follow_up_trust_state=(
                "source_review_required" if loop.get("dependency_review_required")
                else "blocked" if loop.get("dependency_blocked")
                else "persisted_open_responsibility"
            ),
        )

    for row in _rows(longitudinal_attribute_assessments):
        identity = str(row.get("id") or row.get("assessment_id") or "")
        if not identity:
            identity = "longitudinal:" + ":".join(str(row.get(key) or "unknown") for key in (
                "subject_type", "subject_id", "attribute", "unit",
            ))
        views["what_changed"].append({
            "id": identity, "source_collection": "longitudinal_attribute_assessments",
            "source_type": row.get("source_type") or "longitudinal_assessment",
            "title": row.get("attribute") or row.get("field") or "Longitudinal change assessment",
            "description": row.get("summary") or row.get("interpretation") or (
                f"Recorded {row.get('observed_state') or 'change not established'}; "
                f"{row.get('record_count') or 0} report(s) across {row.get('distinct_event_days') or 0} event day(s)."
            ),
            "status": row.get("status") or "assessment_status_unknown",
            "epistemic_state": "derived_assessment",
            "occurred_at": row.get("window_end") or row.get("latest_observed_at"),
            "recorded_at": row.get("created_at"),
            "evidence_ids": list(row.get("evidence_ids") or []),
            "supporting_record_ids": list(row.get("supporting_record_ids") or []),
            "interpretation_limit": row.get("interpretation_limit") or row.get("limitations"),
            "assessment": row,
        })

    def source_has_more(*names: str) -> bool:
        return any(
            isinstance(coverage.get(name), dict)
            and coverage[name].get("has_more") is True
            for name in names
        )

    dependency_review_pending = any(
        isinstance(value, dict)
        and isinstance(value.get("dependency_review"), dict)
        and value["dependency_review"].get("status") == "review_required"
        for value in coverage.values()
    )
    # Persisted Delta runs are included as derived assessments, never as
    # authoritative facts. Keep their source identity and explicit limitation.
    for run in _rows(change_analyses):
        run_id = str(run.get("id") or "")
        if not run_id:
            continue
        try:
            payload = run.get("delta_json")
            parsed = payload if isinstance(payload, dict) else json.loads(payload) if isinstance(payload, str) else {}
        except (TypeError, ValueError):
            parsed = {}
        summary = ""
        if isinstance(parsed, dict):
            for key in ("summary", "plain_language_summary", "change_summary", "interpretation"):
                candidate = parsed.get(key)
                if isinstance(candidate, str) and candidate.strip():
                    summary = candidate.strip()[:1000]
                    break
        views["what_changed"].append({
            "id": run_id,
            "source_collection": "change_analyses",
            "source_type": run.get("source") or "persisted_change_analysis",
            "title": str(run.get("source") or "Persisted change analysis").replace("_", " ").title(),
            "description": summary or "A persisted change assessment is available for review.",
            "status": "persisted_assessment",
            "epistemic_state": "derived_assessment",
            "occurred_at": run.get("event_date"),
            "recorded_at": run.get("created_at"),
            "evidence_ids": list(run.get("evidence_ids") or []),
            "source_event_id": run.get("source_event_id"),
            "interpretation_limit": "This is a persisted derived assessment. It does not establish causation or independently verify the underlying care reports.",
        })

    # Recorded state revisions provide an auditable "what changed" lane.
    # Their timestamp is record time, not necessarily the time the care event
    # occurred. Preserve that distinction in every projected item.
    for revision in _rows(state_revisions):
        revision_id = str(revision.get("id") or "")
        if not revision_id:
            continue
        def decode_snapshot(value: Any) -> Any:
            if value in (None, ""):
                return None
            if isinstance(value, (dict, list)):
                return value
            try:
                return json.loads(str(value))
            except (TypeError, ValueError):
                return {"snapshot_status": "unreadable"}
        views["what_changed"].append({
            "id": revision_id,
            "source_collection": "care_state_revisions",
            "source_type": revision.get("target_type") or "care_state_revision",
            "title": f"{revision.get('target_type') or 'Care record'} {revision.get('change_kind') or 'changed'}",
            "description": "A persisted care-record state revision.",
            "status": revision.get("change_kind") or "changed",
            "epistemic_state": "recorded_state_revision",
            "recorded_at": revision.get("changed_at"),
            "revision_number": revision.get("revision_number"),
            "target_type": revision.get("target_type"),
            "target_id": revision.get("target_id"),
            "before_state": decode_snapshot(revision.get("before_state")),
            "after_state": decode_snapshot(revision.get("after_state")),
            "before_summary": _state_summary(decode_snapshot(revision.get("before_state"))),
            "after_summary": _state_summary(decode_snapshot(revision.get("after_state"))),
            "evidence_ids": list(revision.get("evidence_ids") or []),
            "interpretation_limit": "This timestamp records when the system recorded the state revision. It does not establish when the underlying care event happened.",
        })

    def temporal_sort_value(value: Any) -> tuple[int, float]:
        if not isinstance(value, str) or not value.strip():
            return (0, float("-inf"))
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                return (0, float("-inf"))
            return (1, parsed.astimezone(timezone.utc).timestamp())
        except (TypeError, ValueError, OverflowError, OSError):
            return (0, float("-inf"))

    # Stable ordering makes pagination and caregiver review deterministic.
    # Event chronology never silently falls back to record time as if they
    # were the same clock; missing event time sorts after anchored events.
    views["what_we_know"].sort(
        key=lambda row: temporal_sort_value(row.get("recorded_at")), reverse=True
    )
    views["what_happened"].sort(
        key=lambda row: (
            temporal_sort_value(row.get("occurred_at"))[0],
            temporal_sort_value(row.get("occurred_at"))[1],
            temporal_sort_value(row.get("recorded_at"))[1],
            str(row.get("id") or ""),
        ),
        reverse=True,
    )
    views["what_changed"].sort(
        key=lambda row: temporal_sort_value(row.get("recorded_at")), reverse=True
    )
    views["what_is_uncertain"].sort(
        key=lambda row: temporal_sort_value(row.get("recorded_at")), reverse=True
    )
    views["what_needs_follow_up"].sort(
        key=lambda row: (
            1 if row.get("deadline_at") else 0,
            temporal_sort_value(row.get("deadline_at"))[1],
            temporal_sort_value(row.get("recorded_at"))[1],
            str(row.get("id") or ""),
        ),
        reverse=True,
    )

    incomplete = (retrieval_status not in {"available", "empty"} or history_coverage not in {"complete", "complete_history"}
        or dependency_review_pending
        or any(isinstance(v, dict) and (v.get("has_more") is True or
            v.get("status") not in {"available", "empty", "not_authorized"}) for v in coverage.values()))
    notices = []
    for kind in ("blocked", "unknown"):
        count = int(non_current.get(kind, 0) or 0)
        if count:
            notices.append({"kind": "blocked_claims" if kind == "blocked" else "unknown_currentness",
                "count": count, "interpretation_limit": "These claims are withheld because their currentness is not established."})
    if incomplete:
        notices.append({"kind": "incomplete_retrieval_coverage", "count": 1,
            "interpretation_limit": "Bounded, missing, or failed sources cannot establish absence."})
    open_loop_review = coverage.get("open_loop_records", {}).get("dependency_review", {})
    withheld_followups = int(open_loop_review.get("withheld_record_count", 0) or 0) if isinstance(open_loop_review, dict) else 0
    if isinstance(open_loop_review, dict) and open_loop_review.get("status") == "review_required":
        notices.append({
            "kind": "follow_ups_withheld_for_source_review",
            "count": withheld_followups,
            "interpretation_limit": "Some follow-ups are withheld because a source correction requires caregiver review. Their absence from this list does not mean they were completed or deleted.",
        })

    return {
        "contract_version": "lcr-five-views.v1",
        "projection_source": "authoritative_current_care_projection",
        "read_only": True,
        "views": {
            "what_we_know": {"items": views["what_we_know"][:200], "count": len(views["what_we_know"]),
                "has_more": len(views["what_we_know"]) > 200 or source_has_more("assertions", "facts", "evidence_observations", "caregiver_observations", "caregiver_contexts"),
                "notice": "Established information is distinguished from caregiver-reported information; reports are not silently upgraded."},
            "what_happened": {"items": views["what_happened"][:200], "count": len(views["what_happened"]),
                "has_more": len(views["what_happened"]) > 200 or source_has_more("events", "decision_outcomes", "action_outcomes", "follow_up_links"), "ordering": "event_time_then_record_time; missing event time remains explicit"},
            "what_changed": {"items": views["what_changed"][:100], "count": len(views["what_changed"]),
                "has_more": len(views["what_changed"]) > 100 or source_has_more("care_state_revisions", "change_analyses"), "causal_inference": "not_performed",
                "notice": "Longitudinal assessments are derived comparisons, not causal conclusions."},
            "what_is_uncertain": {"items": views["what_is_uncertain"][:200] + notices,
                "count": len(views["what_is_uncertain"]) + len(notices),
                "has_more": len(views["what_is_uncertain"]) > 200 or source_has_more("conflicts", "reconciliations", "uncertainties", "information_gaps", "missing_information", "open_questions"),
                "notice": "Conflicts, missing information, unknown currentness, and incomplete retrieval remain visible."},
            "what_needs_follow_up": {"items": views["what_needs_follow_up"][:200] + (
                    [{"kind": "follow_ups_withheld_for_source_review", "count": withheld_followups,
                      "interpretation_limit": "Some follow-ups are temporarily withheld pending review of corrected source information."}]
                    if isinstance(open_loop_review, dict) and open_loop_review.get("status") == "review_required" else []
                ),
                "count": len(views["what_needs_follow_up"]) + (1 if isinstance(open_loop_review, dict) and open_loop_review.get("status") == "review_required" else 0),
                "has_more": len(views["what_needs_follow_up"]) > 200 or source_has_more("open_loop_records", "follow_up_links", "open_questions"),
                "notice": "Only persisted follow-ups are listed. No task, owner, or due date is invented."},
        },
        "coverage": {"retrieval_status": retrieval_status, "history_coverage": history_coverage,
            "incomplete": incomplete, "source_coverage": coverage},
    }
