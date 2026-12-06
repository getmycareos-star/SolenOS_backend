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

VERSION = "functional-independence.v2"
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
                "source_kind", "document_source_attribution", "document_page_number",
                "document_statement_kind", "document_temporal_context",
                "source_kind", "caregiver_reviewed", "accepted_wording_matches_original_source",
                "reviewed_by_caregiver_id", "source_attribution",
            )
            if context.get(key) is not None and str(context[key]).strip()
        },
    }


def build_functional_independence_intelligence(
    observations: list[dict[str, Any]], *, person_id: str,
    as_of: datetime | None = None, truncated: bool = False,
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

    profiles = []
    for activity, rows in sorted(groups.items()):
        rows.sort(key=lambda item: (item["occurred_at"], item["observation_id"]))
        explicit = [item for item in rows if item["assistance_required"] or item["demonstrated_ability"]]
        received_rows = [item for item in rows if item["assistance_received"]]
        baseline = explicit[0] if explicit else None
        latest = explicit[-1] if explicit else None
        latest_received = received_rows[-1] if received_rows else None
        baseline_field = "assistance_required" if baseline and baseline["assistance_required"] else "demonstrated_ability"
        current_field = "assistance_required" if latest and latest["assistance_required"] else "demonstrated_ability"

        # Two caregivers can describe the same dated occasion differently.
        # Do not sort those reports into a fictional before/after trajectory.
        # We only call this a same-time disagreement when separate source
        # evidence records conflict; separate spans in one source remain
        # separate observations, not presumed independent reports.
        same_time_disagreements = []
        if baseline and latest and baseline_field == current_field:
            same_time_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for item in explicit:
                if item.get("occurred_at_precision") != "exact":
                    continue
                if item.get(baseline_field) in LEVELS:
                    same_time_groups[str(item["occurred_at"])].append(item)
            for observed_at, group in sorted(same_time_groups.items()):
                levels = sorted(
                    {item[baseline_field] for item in group},
                    key=lambda value: LEVELS[value],
                )
                source_ids = sorted({str(item["evidence_id"]) for item in group})
                if len(levels) > 1 and len(source_ids) > 1:
                    same_time_disagreements.append({
                        "measure": baseline_field,
                        "occurred_at": observed_at,
                        "reported_levels": levels,
                        "evidence_ids": source_ids,
                        "reports": [
                            {
                                "evidence_id": str(item["evidence_id"]),
                                "level": item[baseline_field],
                                "observer_label": item.get("observer_label"),
                                "observer_caregiver_id": item.get("observer_caregiver_id"),
                            }
                            for item in group
                        ],
                        "interpretation": (
                            "Separate source records describe different assistance levels "
                            "for the same precisely dated occasion. Neither report is selected "
                            "as correct."
                        ),
                    })
            conflict_times = {item["occurred_at"] for item in same_time_disagreements}
            if baseline and baseline["occurred_at"] in conflict_times:
                baseline = None
            if latest and latest["occurred_at"] in conflict_times:
                latest = None

        change = "unknown"
        previous_level = baseline.get(baseline_field) if baseline else None
        current_level = latest.get(current_field) if latest else None
        observations_compared = 0
        if same_time_disagreements:
            change = "conflicting_reports"
        elif baseline and latest and baseline["observation_id"] != latest["observation_id"]:
            if baseline_field != current_field:
                # Assistance required, help received and demonstrated ability
                # are distinct measures. Never compare one against another.
                change = "not_comparable_measure_changed"
            elif baseline["occurred_at"] == latest["occurred_at"]:
                # Multiple reports for one occasion are not a longitudinal trend.
                observations_compared = 1
                change = "insufficient_history"
            else:
                comparable_levels = [
                    LEVELS[item[baseline_field]]
                    for item in explicit
                    if item.get(baseline_field) in LEVELS
                ]
                distinct_times = {
                    item["occurred_at"] for item in explicit
                    if item.get(baseline_field) in LEVELS
                }
                observations_compared = len(distinct_times)
                # Same-time corroboration counts as one occasion, not multiple
                # repeated observations.
                by_time: dict[str, int] = {}
                for item in explicit:
                    if item.get(baseline_field) in LEVELS:
                        by_time.setdefault(item["occurred_at"], LEVELS[item[baseline_field]])
                comparable_levels = [by_time[key] for key in sorted(by_time)]
                if len(comparable_levels) < 2:
                    change = "insufficient_history"
                else:
                    deltas = [
                        right - left
                        for left, right in zip(comparable_levels, comparable_levels[1:])
                    ]
                    has_increase = any(delta > 0 for delta in deltas)
                    has_reduction = any(delta < 0 for delta in deltas)
                    if has_increase and has_reduction:
                        change = "variable_assistance"
                    elif has_increase:
                        change = "increased_assistance"
                    elif has_reduction:
                        change = "reduced_assistance"
                    else:
                        change = "no_change_observed"
        elif len({item["occurred_at"] for item in explicit}) <= 1 and explicit:
            observations_compared = 1
            change = "insufficient_history"
        elif not explicit:
            change = "insufficient_structured_assistance_evidence"

        # This is a first-observed reference, not proof of the person's premorbid
        # or usual ability. It remains provisional until richer history exists.
        support_gap = None
        if latest and latest["assistance_required"] and latest["assistance_received"]:
            if (
                latest["assistance_required"] in LEVELS
                and latest["assistance_received"] in LEVELS
            ):
                support_gap = (
                    "potential_support_gap"
                    if LEVELS[latest["assistance_received"]] < LEVELS[latest["assistance_required"]]
                    else "no_gap_identified_from_recorded_levels"
                )
            else:
                support_gap = "not_assessable_from_recorded_levels"
        preserved_ability = (
            latest["demonstrated_ability"] == "independent"
            or latest["assistance_required"] in {"independent", "independent_with_difficulty"}
        ) if latest else False
        review_flags = []
        if change == "increased_assistance" and previous_level and current_level:
            if LEVELS[current_level] - LEVELS[previous_level] >= 2:
                review_flags.append({
                    "type": "material_functional_change",
                    "message": "A substantial increase in assistance is recorded. Review the source observations and consider whether professional assessment is needed.",
                    "clinical_urgency": "not_assessed",
                })

        profiles.append({
            "activity": activity,
            "activity_label": activity.replace("_", " ").title(),
            "observation_count": len(rows),
            "distinct_source_count": len({item["evidence_id"] for item in rows}),
            "first_observed": rows[0]["occurred_at"],
            "last_observed": rows[-1]["occurred_at"],
            "baseline": {
                "level": previous_level,
                "label": LEVEL_LABELS.get(previous_level) if previous_level else None,
                "basis": "earliest_explicit_observation",
                "measure": baseline_field,
                "provisional": True,
                "evidence_ids": [baseline["evidence_id"]] if baseline else [],
            } if baseline else None,
            "latest_help_received": {
                "level": latest_received["assistance_received"],
                "label": LEVEL_LABELS.get(latest_received["assistance_received"]),
                "observed_at": latest_received["occurred_at"],
                "evidence_id": latest_received["evidence_id"],
                "observer_label": latest_received["observer_label"],
                "same_observation_as_current_ability": bool(
                    latest and latest["observation_id"] == latest_received["observation_id"]
                ),
            } if latest_received else None,
            "current": {
                "assistance_required": latest["assistance_required"],
                "assistance_required_label": LEVEL_LABELS.get(latest["assistance_required"]) if latest["assistance_required"] else None,
                "demonstrated_ability": latest["demonstrated_ability"],
                "demonstrated_ability_label": LEVEL_LABELS.get(latest["demonstrated_ability"]) if latest["demonstrated_ability"] else None,
                "assistance_received": latest["assistance_received"],
                "assistance_received_label": LEVEL_LABELS.get(latest["assistance_received"]) if latest["assistance_received"] else None,
                "measure": current_field,
                "observed_at": latest["occurred_at"],
                "recorded_at": latest["recorded_at"],
                "observer_label": latest["observer_label"],
                "evidence_ids": [latest["evidence_id"]],
            } if latest else None,
            "change": change,
            "same_time_disagreements": same_time_disagreements,
            "has_unresolved_same_time_disagreement": bool(same_time_disagreements),
            "change_basis": (
                "conflicting_same_time_reports"
                if change == "conflicting_reports"
                else "same_measure_observation_sequence"
                if change in {"increased_assistance", "reduced_assistance", "no_change_observed", "variable_assistance"}
                else "not_comparable"
                if change in {"not_comparable_measure_changed", "not_comparable_levels"}
                else "insufficient_evidence"
            ),
            "observations_compared": observations_compared,
            "evidence_ids": list(dict.fromkeys(item["evidence_id"] for item in rows)),
            "reporters": list(dict.fromkeys(
                item["observer_label"] or item["observer_caregiver_id"]
                for item in rows if item["observer_label"] or item["observer_caregiver_id"]
            )),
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
            "limitations": [
                "The baseline is the earliest available structured observation, not a verified historical normal.",
                "Help recorded as received is kept separate from help recorded as needed and from demonstrated ability.",
                "The amount of help received does not by itself establish the person's underlying ability.",
                "No observation during a period does not establish that the ability was absent or unchanged.",
            ],
        })

    return {
        "person_id": str(person_id),
        "as_of": reference.isoformat(),
        "version": VERSION,
        "source": "accepted_person_scoped_lcr_observations",
        "read_only": True,
        "truncated": bool(truncated or len(observations) > MAX_OBSERVATIONS),
        "observation_count_considered": min(len(observations), MAX_OBSERVATIONS),
        "excluded_counts": excluded,
        "profiles": profiles,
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
                if profile["latest_help_received"] is not None and profile["current"] is None
            ),
            "caregiver_burden_measured": False,
            "interpretation": "These are recorded support requirements, not a measurement of caregiver burden or proof that support was unavailable.",
        },
        "preserved_abilities": [
            {
                "activity": profile["activity"],
                "demonstrated_ability": profile["current"]["demonstrated_ability"],
                "evidence_ids": profile["current"]["evidence_ids"],
            }
            for profile in profiles
            if profile["current"] and profile["preserved_ability_observed"]
        ],
        "overall_interpretation": {
            "status": "evidence_available" if profiles else "insufficient_evidence",
            "statement": (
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
            "This projection cannot observe care directly; it only reflects recorded source evidence.",
            "Narrative mentions and non-performance are not treated as proof of inability.",
            "Co-occurring context is descriptive and does not establish causation.",
            "A sudden or material functional change requires human review and, where appropriate, clinical assessment.",
            "Synthetic software tests do not establish clinical validity.",
        ],
    }
