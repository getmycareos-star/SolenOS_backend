"""Evidence-bounded personal functional ability intelligence.

Read-only projection over accepted, source-attributed LCR observations. It does
not infer ability from silence, diagnosis, age, uncompleted activities, or
unstructured narrative. It never writes accepted care facts or diagnoses.
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

VERSION = "functional-independence.v3"
MAX_OBSERVATIONS = 2000

# Deliberately explicit aliases. Activity classification is based on the
# structured observation attribute, never on broad keyword scans of source text.
ACTIVITY_ALIASES = {
    "bathing": {"bathing", "bath", "showering", "shower", "washing", "personal_hygiene", "hygiene"},
    "dressing": {"dressing", "getting_dressed", "clothing"},
    "eating": {"eating", "feeding", "self_feeding", "meals", "utensil_use", "swallowing"},
    "mobility": {"mobility", "walking", "ambulation", "transfers", "transferring", "standing", "sitting", "stairs"},
    "communication": {"communication", "expressive_communication", "understanding", "comprehension", "speech"},
    "toileting": {"toileting", "toilet", "continence", "toilet_hygiene"},
    "familiar_activities": {"familiar_activities", "household_activities", "instrumental_activities", "meal_preparation", "laundry", "using_household_objects"},
    "daily_routines": {"daily_routines", "routine", "sequencing", "task_sequencing"},
    "medication_management": {"medication_management", "medication_routine", "medication_adherence"},
    "safety_awareness": {"safety_awareness", "hazard_awareness", "risk_awareness"},
}
LEVELS = {
    "independent": 0,
    "independent_with_difficulty": 1,
    "verbal_prompting": 2,
    "supervision": 3,
    "partial_physical_assistance": 4,
    "substantial_assistance": 5,
    "fully_dependent": 6,
}
LEVEL_ALIASES = {
    "independent": "independent", "no assistance": "independent", "without help": "independent",
    "independent with difficulty": "independent_with_difficulty", "with difficulty": "independent_with_difficulty",
    "verbal prompting": "verbal_prompting", "prompting": "verbal_prompting", "reminders": "verbal_prompting",
    "verbal cues": "verbal_prompting", "supervision": "supervision", "standby assistance": "supervision",
    "partial physical assistance": "partial_physical_assistance", "some physical help": "partial_physical_assistance",
    "hands on assistance": "partial_physical_assistance", "hands-on assistance": "partial_physical_assistance",
    "substantial assistance": "substantial_assistance", "most steps performed by caregiver": "substantial_assistance",
    "fully dependent": "fully_dependent", "dependent": "fully_dependent", "total assistance": "fully_dependent",
    "assistance unspecified": "assistance_unspecified",
}
LEVEL_LABELS = {
    "independent": "Does it without help",
    "independent_with_difficulty": "Can do it alone, but with difficulty",
    "verbal_prompting": "Needs reminders or spoken guidance",
    "supervision": "Needs someone nearby for safety",
    "partial_physical_assistance": "Needs some hands-on help",
    "substantial_assistance": "Needs a lot of hands-on help",
    "fully_dependent": "Needs another person to do all the steps",
    "assistance_unspecified": "The note does not say how much help was given",
}
LEVEL_ALIASES.update({key.replace("_", " "): key for key in LEVELS})


def _utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            result = json.loads(value)
            return result if isinstance(result, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def _key(value: Any) -> str:
    return " ".join(str(value or "").casefold().replace("-", " ").replace("_", " ").split())


def _activity(attribute: Any) -> str | None:
    raw = str(attribute or "").casefold().replace("-", "_").replace(" ", "_")
    parts = [part for part in raw.replace(".", "_").replace(":", "_").split("_") if part]
    candidates = {"_".join(parts[i:j]) for i in range(len(parts)) for j in range(i + 1, len(parts) + 1)}
    for activity, aliases in ACTIVITY_ALIASES.items():
        if raw in aliases or any(candidate in aliases for candidate in candidates):
            return activity
    return None


def _level(value: Any) -> str | None:
    key = _key(value)
    return LEVEL_ALIASES.get(key)


def _extract(row: dict[str, Any]) -> dict[str, Any] | None:
    activity = _activity(row.get("attribute"))
    if not activity:
        return None
    context = _mapping(row.get("context"))
    attribute = _key(row.get("attribute"))
    # Separate ability from assistance actually supplied. Never collapse these:
    # a caregiver may help prevent risk even when the person retains ability.
    ability = _level(context.get("demonstrated_ability") or context.get("ability_level"))
    is_received_attribute = (
        "assistance_received" in attribute or "help_provided" in attribute
    )
    required = _level(
        context.get("assistance_required") or context.get("assistance_level")
        or context.get("support_level")
    )
    # Do not read an assistance_received value as assistance_required merely
    # because both attribute names contain the word "assistance".
    if (
        required is None
        and not is_received_attribute
        and ("assistance_required" in attribute or "assistance_level" in attribute or "support" in attribute)
    ):
        required = _level(row.get("normalized_value"))
    received = _level(context.get("assistance_received") or context.get("help_provided"))
    if received is None and is_received_attribute:
        received = _level(row.get("normalized_value") or row.get("value_text"))
    # For explicitly named assistance-required attributes, value_text may
    # contain the normalized human-readable level. Generic narrative is never searched.
    if required is None and not is_received_attribute and (
        "assistance_required" in attribute or "assistance_level" in attribute or "support" in attribute
    ):
        required = _level(row.get("value_text"))
    if ability is None and ("ability" in attribute or "capacity" in attribute):
        ability = _level(row.get("normalized_value") or row.get("value_text"))
    if required is None and ability is None and received is None:
        return None
    occurred = _utc(row.get("occurred_at") or row.get("observed_at"))
    evidence_id = str(row.get("evidence_id") or "")
    precision = str(row.get("occurred_at_precision") or "unknown").casefold()
    if not occurred or not evidence_id or precision not in {"exact", "date"}:
        return None
    return {
        "observation_id": str(row.get("id") or ""),
        "evidence_id": evidence_id,
        "activity": activity,
        "assistance_required": required,
        "assistance_received": received,
        "demonstrated_ability": ability,
        "occurred_at": occurred.isoformat(),
        "recorded_at": _utc(row.get("recorded_at")).isoformat() if _utc(row.get("recorded_at")) else None,
        "observer_label": row.get("observer_label"),
        "observer_caregiver_id": row.get("observer_caregiver_id"),
        "recorded_by_caregiver_id": row.get("created_by_caregiver_id"),
        "epistemic_status": row.get("epistemic_status"),
        "source_passage": row.get("source_passage"),
        "occurred_at_precision": precision,
        "source_span_start": row.get("source_span_start"),
        "source_span_end": row.get("source_span_end"),
        "context": {
            key: str(context[key])[:240]
            for key in (
                "preceding_activity", "environment", "location", "routine_change",
                "possible_discomfort", "pain_or_discomfort", "fatigue", "sleep",
                "illness", "medication_change", "caregiver_approach", "intervention",
                "response", "outcome", "duration", "safety_reason",
                "reported_timing", "onset_description", "onset", "frequency",
                "attempt_count", "attempt_context", "task_complexity", "assistive_device",
                "environmental_conditions", "person_choice", "reason_for_assistance",
                "source_kind", "document_source_attribution", "document_page_number",
                "document_statement_kind", "document_temporal_context",
                "source_kind", "caregiver_reviewed", "accepted_wording_matches_original_source",
                "reviewed_by_caregiver_id", "source_attribution",
            )
            if context.get(key) is not None and str(context[key]).strip()
        },
    }



def _functional_follow_up_candidates(profiles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Offer optional, evidence-linked questions without creating tasks or facts."""
    candidates: list[dict[str, Any]] = []
    for profile in profiles:
        activity = str(profile.get("activity") or "").replace("_", " ")
        if not activity:
            continue
        conflicts = profile.get("same_time_disagreements") or []
        evidence_ids = list(profile.get("evidence_ids") or [])
        question = None
        reason = None
        priority = "routine"
        measure = "assistance_required"
        if conflicts:
            conflict = conflicts[0]
            measure = str(conflict.get("measure") or "assistance_required")
            evidence_ids = list(conflict.get("evidence_ids") or evidence_ids)
            if conflict.get("conflict_type") == "same_date_reports_differ":
                question = (
                    "The reports about " + activity + " differ for the same date. "
                    "Were they describing the same occasion or different occasions?"
                )
            elif measure == "demonstrated_ability":
                question = (
                    "The reports about what the person could do during " + activity
                    + " differ for the same time. What did you personally observe?"
                )
            elif measure == "assistance_received":
                question = (
                    "The reports about help given during " + activity
                    + " differ for the same time. What help was actually provided?"
                )
            else:
                question = (
                    "The reports about help needed for " + activity + " differ for the same time. "
                    "What did you personally see, and were the reports about the same occasion?"
                )
            reason = "Different source reports cannot be reconciled from the record alone."
            priority = "important"
        elif profile.get("potential_support_gap") == "potential_support_gap":
            question = "Was the help needed with " + activity + " available at the time?"
            reason = "The same observation records different levels of help needed and help received."
            priority = "important"
        elif profile.get("change") == "increased_assistance":
            question = (
                "Did the person start needing more help with " + activity
                + " suddenly, or did it happen gradually?"
            )
            reason = "The recorded help-needed level is higher than the earliest available report."
        elif profile.get("change") == "variable_assistance":
            question = (
                "What was different between the occasions when more help was needed with "
                + activity + " and the occasions when less help was needed?"
            )
            reason = "The recorded level of help varies; the reason is not established."
        else:
            ability_track = (profile.get("measure_profiles") or {}).get("demonstrated_ability") or {}
            ability_change = ability_track.get("change")
            if ability_change == "reduced_ability":
                measure = "demonstrated_ability"
                evidence_ids = list(ability_track.get("evidence_ids") or evidence_ids)
                question = "What changed in what the person could do during " + activity + "?"
                reason = "The recorded descriptions show less ability than the available reference; the reason is not established."
            elif ability_change == "increased_ability":
                measure = "demonstrated_ability"
                evidence_ids = list(ability_track.get("evidence_ids") or evidence_ids)
                question = "What was different on the occasions when the person could do more during " + activity + "?"
                reason = "The recorded descriptions show more ability than the available reference; the reason is not established."
            elif ability_change == "variable_ability":
                measure = "demonstrated_ability"
                evidence_ids = list(ability_track.get("evidence_ids") or evidence_ids)
                question = "What was different between the occasions when the person could do more or less during " + activity + "?"
                reason = "The recorded descriptions of ability vary; the reason is not established."
        if not question:
            continue
        candidates.append({
            "activity": profile.get("activity"),
            "measure": measure,
            "question": question,
            "reason": reason,
            "priority": priority,
            "evidence_ids": evidence_ids[:8],
            "answerer": "caregiver_if_known",
            "source": "functional_independence_projection",
            "conversation_only": True,
            "persisted_question": False,
            "creates_task": False,
        })
    candidates.sort(key=lambda item: (item["priority"] != "important", item["activity"]))
    return candidates[:5]


def build_functional_independence_intelligence(
    observations: list[dict[str, Any]], *, person_id: str,
    as_of: datetime | None = None, truncated: bool = False,
    currentness_complete: bool = True,
    activity_baselines: list[dict[str, Any]] | None = None,
    include_full_occasions: bool = False,
) -> dict[str, Any]:
    """Build deterministic activity profiles without treating missing data as decline."""
    reference = _utc(as_of) or datetime.now(timezone.utc)
    excluded = {
        "other_attributes": 0, "uncertain_or_inferred": 0,
        "negated_or_ambiguous": 0, "missing_event_time_or_source": 0,
        "future_dated": 0, "duplicate_source_occurrence": 0,
    }
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen: set[tuple[str, str, str]] = set()
    for raw in observations[:MAX_OBSERVATIONS]:
        row = dict(raw)
        if str(row.get("person_id") or "") != str(person_id):
            continue
        if str(row.get("epistemic_status") or "").casefold() not in {"reported", "observed", "verified"}:
            excluded["uncertain_or_inferred"] += 1
            continue
        if row.get("negated") is True or row.get("hedge_marker") or row.get("ambiguity_note"):
            excluded["negated_or_ambiguous"] += 1
            continue
        parsed = _extract(row)
        if parsed is None:
            if _activity(row.get("attribute")):
                excluded["missing_event_time_or_source"] += 1
            else:
                excluded["other_attributes"] += 1
            continue
        event_time = _utc(parsed["occurred_at"])
        if event_time and event_time > reference:
            excluded["future_dated"] += 1
            continue
        # Distinct source spans on the same date can describe separate
        # occasions. Keep them separate when the extractor preserved spans;
        # exact duplicate extraction of the same span remains idempotent.
        span_start = row.get("source_span_start")
        span_end = row.get("source_span_end")
        identity = (
            parsed["evidence_id"], parsed["activity"], parsed["occurred_at"],
            span_start, span_end,
        ) if span_start is not None or span_end is not None else (
            (
                parsed["evidence_id"], parsed["activity"], parsed["occurred_at"],
                "caregiver_reviewed_assertion", str(row.get("id") or ""),
            )
            if row.get("source_kind") == "caregiver_reviewed_daily_capture"
            else (
                parsed["evidence_id"], parsed["activity"], parsed["occurred_at"],
                str(row.get("source_passage") or ""),
            )
        )
        if identity in seen:
            excluded["duplicate_source_occurrence"] += 1
            continue
        seen.add(identity)
        groups[parsed["activity"]].append(parsed)

    qualified_baseline_by_scope: dict[str, dict[str, Any]] = {}
    for item in activity_baselines or []:
        if not isinstance(item, dict):
            continue
        activity = str(item.get("activity") or "")
        measure = str(item.get("measure") or "")
        level = str(item.get("level") or "")
        scope = f"{activity}:{measure}"
        if activity and measure in {"assistance_required", "demonstrated_ability"} and level in LEVELS and scope not in qualified_baseline_by_scope:
            # The loader returns newest qualified baselines first; retain that one.
            qualified_baseline_by_scope[scope] = item

    profiles = []
    for activity, rows in sorted(groups.items()):
        rows.sort(key=lambda item: (item["occurred_at"], item["recorded_at"] or "", item["observation_id"]))

        # Build three independent timelines. A person's demonstrated ability,
        # the help they need, and the help they receive answer different
        # questions and must never be collapsed into one ordinal sequence.
        measure_specs = (
            ("assistance_required", "Help needed"),
            ("demonstrated_ability", "Ability shown"),
            ("assistance_received", "Help received"),
        )
        measure_profiles: dict[str, dict[str, Any]] = {}
        for measure, measure_label in measure_specs:
            measured_rows = [
                item for item in rows
                if item.get(measure) in LEVELS
            ]
            if not measured_rows:
                continue

            # Exact timestamps can be ordered. Date-only records cannot be
            # ordered within the same day. If a date-only record exists for a
            # day, combine that day's records into one unordered occasion.
            by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for item in measured_rows:
                day = str(item["occurred_at"])[:10]
                by_day[day].append(item)

            occasions: list[dict[str, Any]] = []
            for day, day_rows in sorted(by_day.items()):
                has_date_only = any(
                    item.get("occurred_at_precision") != "exact"
                    for item in day_rows
                )
                if has_date_only:
                    buckets = [(f"date:{day}", day_rows, "date_or_mixed")]
                else:
                    exact_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
                    for item in day_rows:
                        exact_buckets[str(item["occurred_at"])].append(item)
                    buckets = [
                        (f"exact:{instant}", exact_rows, "exact")
                        for instant, exact_rows in sorted(exact_buckets.items())
                    ]

                for occasion_key, occasion_rows, temporal_precision in buckets:
                    levels = sorted(
                        {item[measure] for item in occasion_rows},
                        key=lambda value: LEVELS[value],
                    )
                    evidence_ids = sorted({
                        str(item["evidence_id"]) for item in occasion_rows
                        if item.get("evidence_id")
                    })
                    reporters = list(dict.fromkeys(
                        item.get("observer_label") or item.get("observer_caregiver_id")
                        for item in occasion_rows
                        if item.get("observer_label") or item.get("observer_caregiver_id")
                    ))
                    reporter_ids = list(dict.fromkeys(
                        str(item["observer_caregiver_id"])
                        for item in occasion_rows if item.get("observer_caregiver_id")
                    ))
                    reporter_identity_coverage = (
                        "complete" if occasion_rows and all(item.get("observer_caregiver_id") for item in occasion_rows)
                        else "partial" if reporter_ids else "unavailable"
                    )
                    conflict = len(levels) > 1
                    occasions.append({
                        "occasion_key": occasion_key,
                        "occurred_at": day if temporal_precision == "date_or_mixed" else occasion_rows[0]["occurred_at"],
                        "occurred_at_precision": temporal_precision,
                        "levels": levels,
                        "level": levels[0] if len(levels) == 1 else None,
                        "conflicting": conflict,
                        "evidence_ids": evidence_ids,
                        "reporters": reporters,
                        "distinct_reporter_identity_count": len(reporter_ids),
                        "reporter_identity_coverage": reporter_identity_coverage,
                        "observation_ids": [item["observation_id"] for item in occasion_rows],
                        "source_count": len(evidence_ids),
                        "report_count": len(occasion_rows),
                    })

            occasions.sort(key=lambda item: (str(item["occurred_at"]), item["occasion_key"]))
            conflicts = [
                {
                    "measure": measure,
                    "occurred_at": item["occurred_at"],
                    "temporal_precision": item["occurred_at_precision"],
                    "reported_levels": item["levels"],
                    "evidence_ids": item["evidence_ids"][:50],
                    "evidence_ids_total_count": len(item["evidence_ids"]),
                    "evidence_ids_truncated": len(item["evidence_ids"]) > 50,
                    "reporters": item["reporters"][:20],
                    "reporters_total_count": len(item["reporters"]),
                    "reporters_truncated": len(item["reporters"]) > 20,
                    "report_count": item["report_count"],
                    "conflict_type": (
                        "same_date_reports_differ"
                        if item["occurred_at_precision"] == "date_or_mixed"
                        else "same_time_reports_differ"
                    ),
                    "interpretation": (
                        "The records do not establish which level best describes this occasion. "
                        "No report has been selected as correct."
                    ),
                }
                for item in occasions if item["conflicting"]
            ]
            usable_occasions = [item for item in occasions if not item["conflicting"]]
            qualified_baseline = qualified_baseline_by_scope.get(f"{activity}:{measure}")
            baseline_end = _utc(qualified_baseline.get("window_end")) if qualified_baseline else None
            if qualified_baseline and baseline_end:
                post_baseline_occasions = [
                    item for item in usable_occasions
                    if _utc(item["occurred_at"]) is not None and _utc(item["occurred_at"]) > baseline_end
                ]
                trend_conflicts = [
                    item for item in conflicts
                    if _utc(item["occurred_at"]) is not None and _utc(item["occurred_at"]) > baseline_end
                ]
                baseline_event = {
                    "level": qualified_baseline["level"],
                    "occurred_at": baseline_end.isoformat(),
                    "occurred_at_precision": "baseline_window",
                    "evidence_ids": list(qualified_baseline.get("evidence_ids") or [])[:50],
                    "evidence_ids_total_count": int(qualified_baseline.get("evidence_ids_total_count", len(qualified_baseline.get("evidence_ids") or []))),
                    "evidence_ids_truncated": qualified_baseline.get("evidence_ids_truncated", False),
                    "reporters": ["Qualified personal historical baseline"],
                    "report_count": int(qualified_baseline.get("event_count") or 0),
                    "baseline_id": qualified_baseline.get("baseline_id"),
                    "baseline_qualification": qualified_baseline.get("qualification") or "provisional_coverage_qualified_historical_reference",
                    "baseline_provisional": qualified_baseline.get(
                        "provisional",
                        qualified_baseline.get("qualification") != "coverage_qualified_personal_historical_baseline",
                    ),
                    "baseline_source": qualified_baseline.get("baseline_source"),
                    "coverage_limitations": qualified_baseline.get("coverage_limitations") or [],
                    "documentation_bias_assessed": qualified_baseline.get("documentation_bias_assessed", qualified_baseline.get("documentation_bias_flag") is not None),
                }
                current_event = post_baseline_occasions[-1] if post_baseline_occasions else None
                comparison_events = post_baseline_occasions
                levels_by_occasion = [LEVELS[qualified_baseline["level"]]] + [
                    LEVELS[item["level"]] for item in post_baseline_occasions
                ]
                baseline_qualification = baseline_event["baseline_qualification"]
            else:
                trend_conflicts = conflicts
                baseline_event = usable_occasions[0] if usable_occasions else None
                current_event = usable_occasions[-1] if usable_occasions else None
                comparison_events = usable_occasions[1:] if usable_occasions else []
                levels_by_occasion = [LEVELS[item["level"]] for item in usable_occasions]
                baseline_qualification = (
                    "provisional_incomplete_history" if baseline_event and truncated
                    else "provisional_first_recorded_observation" if baseline_event
                    else "not_established"
                )
            deltas = [
                right - left
                for left, right in zip(levels_by_occasion, levels_by_occasion[1:])
            ]
            if trend_conflicts:
                change = "conflicting_reports"
            elif len(levels_by_occasion) < 2:
                change = "insufficient_history"
            elif any(delta > 0 for delta in deltas) and any(delta < 0 for delta in deltas):
                change = "variable_assistance"
            elif any(delta > 0 for delta in deltas):
                change = "increased_assistance"
            elif any(delta < 0 for delta in deltas):
                change = "reduced_assistance"
            else:
                change = "no_change_observed"
            # The ordinal scale is assistance-equivalent. For demonstrated
            # ability, a higher assistance-equivalent level means less ability,
            # not that more help was necessarily provided or required.
            if measure == "demonstrated_ability":
                change = {
                    "increased_assistance": "reduced_ability",
                    "reduced_assistance": "increased_ability",
                    "variable_assistance": "variable_ability",
                }.get(change, change)

            event_days = sorted({
                str(item["occurred_at"])[:10] for item in occasions
            })
            first_day = event_days[0] if event_days else None
            last_day = event_days[-1] if event_days else None
            span_days = (
                (datetime.fromisoformat(last_day) - datetime.fromisoformat(first_day)).days
                if first_day and last_day else 0
            )
            repeated_increase_days = 0
            if baseline_event:
                baseline_rank = LEVELS[baseline_event["level"]]
                repeated_increase_days = len({
                    str(item["occurred_at"])[:10]
                    for item in comparison_events
                    if LEVELS[item["level"]] > baseline_rank
                })

            def _event_view(item: dict[str, Any] | None) -> dict[str, Any] | None:
                if item is None:
                    return None
                level = item["level"]
                return {
                    "level": level,
                    "label": LEVEL_LABELS.get(level),
                    "observed_at": item["occurred_at"],
                    "occurred_at_precision": item["occurred_at_precision"],
                    "evidence_ids": item["evidence_ids"][:50],
                    "evidence_ids_total_count": item.get("evidence_ids_total_count", len(item["evidence_ids"])),
                    "evidence_ids_truncated": item.get("evidence_ids_truncated", len(item["evidence_ids"]) > 50),
                    "reporters": item["reporters"][:20],
                    "distinct_reporter_identity_count": item.get("distinct_reporter_identity_count", 0),
                    "reporter_identity_coverage": item.get("reporter_identity_coverage", "unavailable"),
                    "report_count": item["report_count"],
                    "baseline_id": item.get("baseline_id"),
                    "baseline_qualification": item.get("baseline_qualification"),
                    "provisional": item.get("baseline_provisional", True),
                    "baseline_source": item.get("baseline_source"),
                    "coverage_limitations": item.get("coverage_limitations") or [],
                    "documentation_bias_assessed": item.get("documentation_bias_assessed", False),
                }

            measure_profiles[measure] = {
                "measure": measure,
                "measure_label": measure_label,
                "baseline": _event_view(baseline_event),
                "current": _event_view(current_event),
                "change": change,
                "change_basis": (
                    "unresolved_same_occasion_disagreement" if trend_conflicts
                    else "coverage_qualified_activity_baseline"
                    if baseline_qualification == "coverage_qualified_personal_historical_baseline" and len(levels_by_occasion) >= 2
                    else "provisional_coverage_qualified_historical_reference"
                    if baseline_qualification == "provisional_coverage_qualified_historical_reference" and len(levels_by_occasion) >= 2
                    else "ordered_same_measure_observations"
                    if len(levels_by_occasion) >= 2
                    else "insufficient_distinct_occasions"
                ),
                "observations_compared": len(levels_by_occasion),
                "observation_count": len(measured_rows),
                "distinct_occasion_count": len(occasions),
                "distinct_observation_days": len(event_days),
                "observation_span_days": span_days,
                "repeated_increase_days": repeated_increase_days,
                "repeated_help_need_increase_days": repeated_increase_days if measure == "assistance_required" else None,
                "repeated_ability_reduction_days": repeated_increase_days if measure == "demonstrated_ability" else None,
                "conflict_count": len(trend_conflicts),
                "historical_conflict_count": len(conflicts) - len(trend_conflicts),
                "conflicts_truncated": len(trend_conflicts) > 20,
                "same_time_disagreements": trend_conflicts[:20],
                "evidence_ids": list(dict.fromkeys(
                    str(item["evidence_id"]) for item in measured_rows if item.get("evidence_id")
                )),
                "reporters": list(dict.fromkeys(
                    item["observer_label"] or item["observer_caregiver_id"]
                    for item in measured_rows
                    if item["observer_label"] or item["observer_caregiver_id"]
                )),
                "distinct_reporter_identity_count": len({
                    str(item["observer_caregiver_id"])
                    for item in measured_rows if item.get("observer_caregiver_id")
                }),
                "reporter_identity_coverage": (
                    "complete" if measured_rows and all(item.get("observer_caregiver_id") for item in measured_rows)
                    else "partial" if any(item.get("observer_caregiver_id") for item in measured_rows)
                    else "unavailable"
                ),
                "baseline_qualification": baseline_qualification,
                "coverage": {
                    "recorded_observation_days": len(event_days),
                    "first_recorded_day": first_day,
                    "last_recorded_day": last_day,
                    "span_days": span_days,
                    "observation_frequency_known": False,
                    "coverage_fraction": None,
                    "interpretation": (
                        "These are days with recorded evidence, not proof that the person was observed on other days."
                    ),
                },
                "trend_assessment": {
                    "direction": (
                        "less_ability_demonstrated" if measure == "demonstrated_ability" and change == "reduced_ability"
                        else "more_ability_demonstrated" if measure == "demonstrated_ability" and change == "increased_ability"
                        else "variable_ability" if measure == "demonstrated_ability" and change == "variable_ability"
                        else "increasing_assistance" if change == "increased_assistance"
                        else "decreasing_assistance" if change == "reduced_assistance"
                        else "variable" if change == "variable_assistance"
                        else "conflicted" if change == "conflicting_reports"
                        else "not_established" if change == "insufficient_history"
                        else "no_change_in_recorded_levels" if change == "no_change_observed"
                        else "unknown"
                    ),
                    "net_level_change": (
                        levels_by_occasion[-1] - levels_by_occasion[0]
                        if len(levels_by_occasion) >= 2 and not trend_conflicts else None
                    ),
                    "net_ability_level_change": (
                        levels_by_occasion[0] - levels_by_occasion[-1]
                        if measure == "demonstrated_ability" and len(levels_by_occasion) >= 2 and not trend_conflicts
                        else None
                    ),
                    "repeated_increase_days": repeated_increase_days,
                    "persistence_established": False,
                    "clinical_significance_assessed": False,
                },
                "occasion_count": len(occasions),
                "occasions_truncated": len(occasions) > 50 and not include_full_occasions,
                "occasions": (
                    occasions if include_full_occasions or len(occasions) <= 50
                    else occasions[:25] + occasions[-25:]
                ),
            }

        # Backwards-compatible primary view: prefer help needed, otherwise
        # demonstrated ability. Help received remains a separate timeline.
        primary_measure = (
            "assistance_required" if "assistance_required" in measure_profiles
            else "demonstrated_ability" if "demonstrated_ability" in measure_profiles
            else None
        )
        primary = measure_profiles.get(primary_measure) if primary_measure else None
        required_rows = [item for item in rows if item.get("assistance_required") in LEVELS]
        ability_rows = [item for item in rows if item.get("demonstrated_ability") in LEVELS]
        received_rows = [item for item in rows if item.get("assistance_received")]
        latest_received = received_rows[-1] if received_rows else None
        latest_primary = None
        if primary and primary.get("current"):
            current_ids = set(primary["current"].get("evidence_ids") or [])
            current_at = primary["current"].get("observed_at")
            candidates = [
                item for item in (required_rows if primary_measure == "assistance_required" else ability_rows)
                if item["evidence_id"] in current_ids and (
                    (item["occurred_at"] == current_at if primary["current"].get("occurred_at_precision") == "exact" else item["occurred_at"][:10] == str(current_at)[:10])
                )
            ]
            if candidates:
                latest_primary = candidates[-1]

        baseline = primary.get("baseline") if primary else None
        current = None
        if primary and primary.get("current"):
            if primary_measure == "assistance_required":
                current = {
                    "assistance_required": primary["current"]["level"],
                    "assistance_required_label": primary["current"]["label"],
                    "demonstrated_ability": None,
                    "demonstrated_ability_label": None,
                    "assistance_received": None,
                    "assistance_received_label": None,
                    "measure": primary_measure,
                    "observed_at": primary["current"]["observed_at"],
                    "recorded_at": latest_primary.get("recorded_at") if latest_primary else None,
                    "observer_label": ", ".join(primary["current"]["reporters"]) or None,
                    "evidence_ids": primary["current"]["evidence_ids"],
                }
            else:
                current = {
                    "assistance_required": None,
                    "assistance_required_label": None,
                    "demonstrated_ability": primary["current"]["level"],
                    "demonstrated_ability_label": primary["current"]["label"],
                    "assistance_received": None,
                    "assistance_received_label": None,
                    "measure": primary_measure,
                    "observed_at": primary["current"]["observed_at"],
                    "recorded_at": latest_primary.get("recorded_at") if latest_primary else None,
                    "observer_label": ", ".join(primary["current"]["reporters"]) or None,
                    "evidence_ids": primary["current"]["evidence_ids"],
                }

        # Support gap is only assessable when required and received help were
        # documented in the same source observation. Never compare different
        # days or reporters as though they described one care episode.
        support_gap = None
        if latest_primary and latest_primary.get("assistance_required") in LEVELS and latest_primary.get("assistance_received") in LEVELS:
            support_gap = (
                "potential_support_gap"
                if LEVELS[latest_primary["assistance_received"]] < LEVELS[latest_primary["assistance_required"]]
                else "no_gap_identified_from_same_observation"
            )
        preserved_ability = bool(
            (primary_measure == "demonstrated_ability" and primary and primary.get("current", {}).get("level") in {"independent", "independent_with_difficulty"})
            or any(item.get("demonstrated_ability") in {"independent", "independent_with_difficulty"} for item in rows)
            or any(item.get("assistance_required") in {"independent", "independent_with_difficulty"} for item in rows)
        )
        review_flags = []
        primary_change_needs_review = bool(
            primary
            and primary.get("baseline_qualification") == "coverage_qualified_personal_historical_baseline"
            and (
                (primary_measure == "assistance_required" and primary.get("change") == "increased_assistance")
                or (primary_measure == "demonstrated_ability" and primary.get("change") == "reduced_ability")
            )
        )
        if primary_change_needs_review and primary.get("repeated_increase_days", 0) >= 2:
            message = (
                "Less ability is recorded on more than one later day."
                if primary_measure == "demonstrated_ability"
                else "More help is recorded on more than one later day."
            )
            review_flags.append({
                "type": "repeated_functional_change_review",
                "message": message + " Review the original reports and the person's current support.",
                "clinical_urgency": "not_assessed",
            })

        all_conflicts = [
            disagreement
            for item in measure_profiles.values()
            for disagreement in item.get("same_time_disagreements", [])
        ]
        evidence_ids = list(dict.fromkeys(item["evidence_id"] for item in rows))
        reporters = list(dict.fromkeys(
            item["observer_label"] or item["observer_caregiver_id"]
            for item in rows if item["observer_label"] or item["observer_caregiver_id"]
        ))
        profiles.append({
            "activity": activity,
            "activity_label": activity.replace("_", " ").title(),
            "observation_count": len(rows),
            "distinct_source_count": len({item["evidence_id"] for item in rows}),
            "first_observed": rows[0]["occurred_at"],
            "last_observed": rows[-1]["occurred_at"],
            "baseline": {
                "level": baseline["level"],
                "label": baseline["label"],
                "basis": (
                    "coverage_qualified_personal_historical_baseline"
                    if primary.get("baseline_qualification") == "coverage_qualified_personal_historical_baseline"
                    else "provisional_coverage_qualified_historical_reference"
                    if primary.get("baseline_qualification") == "provisional_coverage_qualified_historical_reference"
                    else "earliest_explicit_observation"
                ),
                "measure": primary_measure,
                "provisional": baseline.get("provisional", primary.get("baseline_qualification") != "coverage_qualified_personal_historical_baseline"),
                "qualification": primary.get("baseline_qualification"),
                "baseline_id": baseline.get("baseline_id"),
                "evidence_ids_total_count": baseline.get("evidence_ids_total_count", len(baseline.get("evidence_ids") or [])),
                "evidence_ids_truncated": baseline.get("evidence_ids_truncated", False),
                "baseline_source": baseline.get("baseline_source"),
                "coverage_limitations": baseline.get("coverage_limitations") or [],
                "documentation_bias_assessed": baseline.get("documentation_bias_assessed", False),
                "evidence_ids": baseline["evidence_ids"],
                "observed_at": baseline["observed_at"],
            } if baseline else None,
            "latest_help_received": {
                "level": latest_received["assistance_received"],
                "label": LEVEL_LABELS.get(latest_received["assistance_received"]),
                "observed_at": latest_received["occurred_at"],
                "evidence_id": latest_received["evidence_id"],
                "observer_label": latest_received["observer_label"],
            } if latest_received else None,
            "current": current,
            "change": primary.get("change") if primary else "insufficient_structured_assistance_evidence",
            "same_time_disagreements": all_conflicts[:20],
            "conflict_count": len(all_conflicts),
            "conflicts_truncated": len(all_conflicts) > 20,
            "has_unresolved_same_time_disagreement": bool(all_conflicts),
            "change_basis": primary.get("change_basis") if primary else "insufficient_evidence",
            "observations_compared": primary.get("observations_compared", 0) if primary else 0,
            "measure_profiles": measure_profiles,
            "evidence_ids": evidence_ids,
            "reporters": reporters,
            "recorded_by_caregiver_ids": list(dict.fromkeys(
                item["recorded_by_caregiver_id"] for item in rows if item["recorded_by_caregiver_id"]
            )),
            "preserved_ability_observed": preserved_ability,
            "potential_support_gap": support_gap,
            "review_flags": review_flags,
            "context_observed": [
                {"evidence_id": item["evidence_id"], "occurred_at": item["occurred_at"], **item["context"]}
                for item in rows if item["context"]
            ],
            "coverage": {
                "measures": {
                    name: item["coverage"] for name, item in measure_profiles.items()
                },
                "history_truncated": bool(truncated),
                "assertion_currentness_check_complete": bool(currentness_complete),
                "interpretation": (
                    "Recorded days describe the evidence available to SolenOS. They do not show how often an activity was attempted or observed."
                ),
            },
            "limitations": [
                *(
                    ["Accepted assertion sources could not be checked for correction/currentness; this profile is incomplete."]
                    if not currentness_complete else []
                ),
                "The first available observation is a provisional reference, not proof of the person's usual or premorbid ability.",
                "Help received, help needed and demonstrated ability are separate timelines.",
                "Reports without a reliable event date cannot establish a longitudinal comparison.",
                "Records from the same date without a known order are not treated as a before-and-after change.",
                "No observation during a period does not establish that the ability was absent or unchanged.",
                "A repeated recorded change is not a diagnosis or a measure of clinical urgency.",
            ],
        })

    return {
        "person_id": str(person_id),
        "as_of": reference.isoformat(),
        "version": VERSION,
        "source": "accepted_person_scoped_lcr_observations",
        "read_only": True,
        "truncated": bool(truncated or len(observations) > MAX_OBSERVATIONS),
        "currentness_check_complete": bool(currentness_complete),
        "retrieval_status": (
            "partial_currentness_unavailable" if not currentness_complete
            else "partial_history_truncated" if truncated or len(observations) > MAX_OBSERVATIONS
            else "available" if observations
            else "empty"
        ),
        "observation_count_considered": min(len(observations), MAX_OBSERVATIONS),
        "excluded_counts": excluded,
        "profiles": profiles,
        "caregiver_follow_up_candidates": _functional_follow_up_candidates(profiles),
        "follow_up_policy": {
            "maximum_questions_per_companion_turn": 1,
            "conversation_only": True,
            "persisted_questions_created": False,
            "tasks_created": False,
            "existing_necessary_open_questions_take_priority": True,
        },
        "support_implications": {
            "activities_with_physical_assistance": sum(
                1 for profile in profiles
                if profile["current"] and profile["current"]["assistance_required"] in {
                    "partial_physical_assistance", "substantial_assistance", "fully_dependent"
                }
            ),
            "activities_with_potential_support_gap": sum(
                1 for profile in profiles if profile["potential_support_gap"] == "potential_support_gap"
            ),
            "activities_with_help_received_but_no_ability_measure": sum(
                1 for profile in profiles
                if profile["latest_help_received"] is not None and "demonstrated_ability" not in profile["measure_profiles"]
            ),
            "caregiver_burden_measured": False,
            "interpretation": "These are recorded support requirements, not a measurement of caregiver burden or proof that support was unavailable.",
        },
        "preserved_abilities": [
            {
                "activity": profile["activity"],
                "demonstrated_ability": profile["measure_profiles"]["demonstrated_ability"]["current"]["level"],
                "evidence_ids": profile["measure_profiles"]["demonstrated_ability"]["current"]["evidence_ids"],
            }
            for profile in profiles
            if (
                profile["measure_profiles"].get("demonstrated_ability")
                and profile["measure_profiles"]["demonstrated_ability"].get("current")
                and profile["measure_profiles"]["demonstrated_ability"]["current"]["level"] in {"independent", "independent_with_difficulty"}
            )
        ],
        "overall_interpretation": {
            "status": (
                "partial_currentness_unavailable" if not currentness_complete
                else "evidence_available" if profiles
                else "insufficient_evidence"
            ),
            "statement": (
                "Some accepted assertion sources could not be checked for correction/currentness. "
                "These profiles are incomplete and must not be treated as a complete view of the person's functional history."
                if not currentness_complete else
                "These profiles describe only activities with explicit, source-linked functional observations. "
                "They are not a complete assessment of daily independence."
                if profiles else
                "There is not enough structured, source-linked functional evidence to assess daily independence. "
                "This must not be interpreted as preserved ability or loss of independence."
            ),
            "unobserved_activities_are_unknown": True,
            "causation_assessed": False,
            "clinical_diagnosis_made": False,
        },
        "limitations": [
            *(
                ["Accepted assertion sources could not be checked for correction/currentness; functional conclusions are incomplete."]
                if not currentness_complete else []
            ),
            "This projection cannot observe care directly; it only reflects recorded source evidence.",
            "Narrative mentions and non-performance are not treated as proof of inability.",
            "Co-occurring context is descriptive and does not establish causation.",
            "A sudden or material functional change requires human review and, where appropriate, clinical assessment.",
            "Synthetic software tests do not establish clinical validity.",
        ],
    }
