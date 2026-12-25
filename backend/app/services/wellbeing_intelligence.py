"""Domain-specific, evidence-constrained wellbeing pattern assessment.

This is a care-record interpretation layer, not a clinical screening or diagnostic
instrument. It only uses structured attributes and source-linked observations.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any


WELLBEING_DOMAINS = {
    "nutrition": {
        "nutrition", "appetite", "food_intake", "meal_intake", "eating",
        "eating_and_drinking", "eating_drinking", "reduced_oral_intake",
        "meal_completion", "food_refusal", "meal_refusal",
    },
    "eating_difficulty": {
        "eating_difficulty", "chewing_difficulty", "swallowing_difficulty",
        "dysphagia", "eating_assistance_required", "feeding_assistance",
        "difficulty_eating", "difficulty_chewing", "difficulty_swallowing",
    },
    "hydration": {
        "hydration", "fluid_intake", "drinking", "water_intake",
        "reduced_fluid_intake", "drinking_difficulty",
        "drinking_assistance_required", "fluid_refusal",
    },
    "weight": {
        "weight", "body_weight", "weight_measurement", "measured_weight",
        "reported_weight_change",
    },
    "sleep": {
        "sleep", "sleep_duration", "sleep_quality", "sleep_disturbance",
        "night_waking", "nighttime_waking", "sleep_disruption",
        "daytime_sleep", "daytime_sleeping",
    },
    "energy_fatigue": {
        "fatigue", "tiredness", "energy", "daily_energy", "low_energy",
        "reduced_energy", "lethargy", "daytime_fatigue",
    },
    "bowel_discomfort": {
        "constipation", "bowel_movement", "bowel_habit", "stool",
        "bowel_discomfort",
    },
    "physical_discomfort": {
        "pain", "physical_discomfort", "discomfort", "abdominal_pain",
        "abdominal_discomfort", "nausea", "physical_symptom",
    },
}

_ACCEPTED_EPISTEMIC = {"reported", "observed", "verified"}
_CLOSED = {
    "resolved", "closed", "completed", "withdrawn", "retracted",
    "superseded", "cancelled", "dismissed", "rejected", "not_applicable",
}
_SOURCE_TYPES = {"evidence_observations", "facts", "caregiver_observations"}
_MAX_WINDOW_DAYS = 30


def _key(value: Any) -> str:
    import re
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").casefold()).strip("_")


_ALIAS_TO_DOMAIN = {
    alias: domain
    for domain, aliases in WELLBEING_DOMAINS.items()
    for alias in aliases
}


def wellbeing_domain_for_attribute(attribute: Any) -> str | None:
    """Classify an explicit structured attribute; never inspect free-text prose."""
    key = _key(attribute)
    if key.startswith("assertion_"):
        key = key[len("assertion_"):]
    return _ALIAS_TO_DOMAIN.get(key)


def _time(value: Any) -> datetime | None:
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


def _source_ids(item: dict[str, Any]) -> list[str]:
    """Resolve source lineage without mistaking duplicate projections for corroboration."""
    values = item.get("evidence_ids")
    if isinstance(values, list):
        linked = sorted({str(value) for value in values if value})
        if linked:
            return linked
    # SQLAlchemy EvidenceObservation rows carry one evidence_id. Some LCR
    # projections expose evidence_ids instead; accept both persisted shapes.
    singular = item.get("evidence_id") or item.get("source_evidence_id")
    if singular:
        return [str(singular)]
    if item.get("source") == "caregiver_observations" and item.get("id"):
        return [str(item["id"])]
    return []


def _source_reference_keys(item: dict[str, Any]) -> list[str]:
    """Collapse reviewed shared-origin copies; never treat pending lineage as independent."""
    links = item.get("source_lineage")
    if not isinstance(links, list):
        return _source_ids(item)
    family_ids: set[str] = set()
    for link in links:
        if not isinstance(link, dict):
            continue
        status = _key(link.get("independence_status"))
        if status in {"lineage_review_required", "lineage_unavailable", "lineage_review_unavailable", "independence_conflict"}:
            return []
        lineage_id = str(link.get("lineage_id") or "").strip()
        evidence_id = str(link.get("evidence_id") or "").strip()
        if status in {"shared_origin", "shared_origin_detected"} and lineage_id:
            family_ids.add("lineage:" + lineage_id)
        elif evidence_id:
            family_ids.add("evidence:" + evidence_id)
    return sorted(family_ids) if family_ids else _source_ids(item)


def _record_reference(item: dict[str, Any], domain: str) -> dict[str, Any]:
    return {
        "source": str(item.get("source") or "unknown"),
        "record_id": str(item.get("id") or ""),
        "subject_label": item.get("subject_label") or item.get("subject"),
        "title": str(item.get("title") or item.get("attribute") or domain)[:240],
        "domain": domain,
        "attribute": item.get("attribute") or item.get("observation_category")
            or item.get("event_type") or item.get("fact_type"),
        "value": item.get("normalized_value") if item.get("normalized_value") is not None
            else item.get("value_text") or item.get("fact_value"),
        "units": item.get("units"),
        "occurred_at": item.get("occurred_at") or item.get("observed_at")
            or item.get("effective_at"),
        "reported_at": item.get("reported_at"),
        "recorded_at": item.get("recorded_at") or item.get("created_at"),
        "time_provenance": item.get("time_provenance"),
        "epistemic_status": item.get("epistemic_status") or item.get("epistemic_state"),
        "observer_label": item.get("observer_label"),
        "evidence_ids": _source_ids(item),
    }


def _eligible_records(records: list[dict[str, Any]], now: datetime):
    superseded = {
        str(item.get("supersedes_observation_id"))
        for item in records
        if item.get("source") == "evidence_observations"
        and item.get("supersedes_observation_id")
    } | {
        str(item.get("id"))
        for item in records
        if item.get("source") == "facts"
        and item.get("superseded_by_fact_id") and item.get("id")
    }
    result = []
    for item in records:
        if not isinstance(item, dict) or item.get("source") not in _SOURCE_TYPES:
            continue
        if not item.get("id") or str(item.get("id")) in superseded:
            continue
        if _key(item.get("lineage_scope_status")) == "not_requested_permission":
            continue
        if item.get("superseded_by_observation_ids"):
            continue
        if _key(item.get("information_status")) in {
            "historical_observation", "historical_observation_source_retired",
            "observation_source_review_blocked", "observation_source_currentness_unknown",
        }:
            continue
        lineage_statuses = {
            _key(link.get("independence_status"))
            for link in (item.get("source_lineage") or [])
            if isinstance(link, dict)
        }
        if lineage_statuses.intersection({
            "lineage_review_required", "lineage_unavailable", "lineage_review_unavailable",
        }):
            continue
        epistemic = _key(item.get("epistemic_status") or item.get("epistemic_state"))
        if epistemic not in _ACCEPTED_EPISTEMIC:
            continue
        if item.get("negated") is True or item.get("hedge_marker") or item.get("ambiguity_note"):
            continue
        if _key(item.get("status") or item.get("lifecycle_status")) in _CLOSED:
            continue
        if _key(item.get("assertion_status")) in {
            "rejected", "superseded", "retracted", "withdrawn", "blocked",
        }:
            continue
        # Evidence lifecycle is independent of observation lifecycle. A valid
        # looking observation must not survive a withdrawn/deleted source.
        evidence_status = _key(item.get("evidence_status"))
        review_status = _key(item.get("source_status"))
        retired_source_states = {
            "deleted_by_caregiver", "withdrawn", "superseded", "retracted",
            "archived", "historical", "historical_only", "blocked",
            "missing_source", "source_status_unknown", "source_review_blocked",
        }
        if evidence_status in retired_source_states or review_status in retired_source_states:
            continue
        attribute = (
            item.get("attribute") or item.get("observation_category")
            or item.get("event_type") or item.get("fact_type")
        )
        domain = wellbeing_domain_for_attribute(attribute)
        person_scope = str(item.get("person_id") or item.get("subject_id") or "").strip()
        # The care-record person is the hard tenant boundary; within that
        # boundary retain the source's subject label so reports about a spouse,
        # caregiver, or another relative cannot be merged into the recipient's
        # own longitudinal pattern. Inconsistent labels fail conservative by
        # producing separate histories rather than guessed identity matching.
        subject_label = _key(item.get("subject_label") or item.get("subject") or "care_recipient")
        subject = f"{person_scope}::{subject_label}" if person_scope else ""
        occurred = _time(item.get("occurred_at") or item.get("observed_at") or item.get("effective_at"))
        source_ids = _source_ids(item)
        precision = _key(item.get("occurred_at_precision") or item.get("time_precision"))
        if precision in {"unknown", "legacy_unverified", "unspecified", "approximate_unbounded"}:
            continue
        if not domain or not subject or not occurred or not source_ids:
            continue
        if occurred > now or occurred < now - timedelta(days=_MAX_WINDOW_DAYS):
            continue
        result.append((subject, domain, occurred, item, source_ids))
    return result


def _domain_label(domain: str) -> str:
    """Plain-language labels for caregiver-visible review prompts."""
    return {
        "nutrition": "eating or appetite",
        "eating_difficulty": "eating, chewing or swallowing",
        "hydration": "drinking and fluids",
        "weight": "body weight",
        "sleep": "sleep",
        "energy_fatigue": "energy or tiredness",
        "bowel_discomfort": "bowel movements or constipation",
        "physical_discomfort": "physical discomfort or pain",
    }.get(domain, "physical wellbeing")


def _weight_kg(item: dict[str, Any]) -> Decimal | None:
    raw = item.get("normalized_value")
    if raw is None:
        raw = item.get("value_text")
    try:
        value = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not value.is_finite() or value <= 0:
        return None
    unit = _key(item.get("units"))
    if unit in {"kg", "kgs", "kilogram", "kilograms"}:
        return value
    if unit in {"lb", "lbs", "pound", "pounds"}:
        return value * Decimal("0.45359237")
    return None


def build_wellbeing_assessment(
    source: dict[str, Any] | None,
    as_of: datetime | str | None = None,
) -> dict[str, Any]:
    """Evaluate a bounded LCR observation source without treating gaps as normality."""
    if not isinstance(source, dict):
        return {
            "status": "unavailable",
            "patterns": [],
            "observations": [],
            "eligible_observations_count": 0,
            "records_considered": 0,
            "history_complete": False,
            "interpretation_limit": (
                "Structured observation history could not be retrieved. "
                "No conclusion can be drawn about the person's wellbeing history."
            ),
        }
    source_status = _key(source.get("status") or "unknown")
    items = source.get("items") if isinstance(source.get("items"), list) else []
    if source_status in {"failed", "unavailable", "unsearchable", "error"}:
        return {
            "status": "unavailable",
            "patterns": [],
            "observations": [],
            "eligible_observations_count": 0,
            "records_considered": 0,
            "source_status": source_status,
            "history_complete": False,
            "interpretation_limit": (
                "Structured observations could not be checked. "
                "This does not mean that no wellbeing changes were recorded."
            ),
        }
    records = [
        {**item, "source": "evidence_observations"}
        for item in items if isinstance(item, dict)
    ]
    lineage_review_required_count = sum(
        1 for item in records
        if any(
            _key(link.get("independence_status")) == "lineage_review_required"
            for link in (item.get("source_lineage") or [])
            if isinstance(link, dict)
        )
    )
    lineage_unavailable_count = sum(
        1 for item in records
        if any(
            _key(link.get("independence_status")) in {"lineage_unavailable", "lineage_review_unavailable"}
            for link in (item.get("source_lineage") or [])
            if isinstance(link, dict)
        )
    )
    lineage_conflict_count = sum(
        1 for item in records
        if any(
            _key(link.get("independence_status")) == "independence_conflict"
            for link in (item.get("source_lineage") or [])
            if isinstance(link, dict)
        )
    )
    lineage_scope_status = _key(source.get("lineage_scope_status") or "unknown")
    lineage_scope_incomplete = (
        lineage_scope_status in {"review_required", "unavailable", "partial", "not_requested_permission", "unknown"}
        or source.get("lineage_scope_truncated") is True
    )
    history_complete = bool(
        source_status in {"available", "empty"}
        and source.get("candidate_scan_complete") is True
        and source.get("returned_history_complete") is True
        and not source.get("has_more")
        and not lineage_review_required_count
        and not lineage_unavailable_count
        and not lineage_conflict_count
        and not lineage_scope_incomplete
    )
    evaluated_at = as_of or datetime.now(timezone.utc)
    eligible = _eligible_records(records, _time(evaluated_at) or datetime.now(timezone.utc))
    patterns = evaluate_wellbeing_patterns(records, evaluated_at)
    observation_refs = []
    for _, domain, _, item, _ in sorted(
        eligible, key=lambda row: row[2], reverse=True
    )[:100]:
        reference = _record_reference(item, domain)
        reference["subject_label"] = item.get("subject_label") or item.get("subject")
        reference["negated"] = item.get("negated")
        reference["hedge_marker"] = item.get("hedge_marker")
        observation_refs.append(reference)
    return {
        "status": "available" if history_complete else "partial",
        "patterns": patterns,
        "observations": observation_refs,
        "eligible_observations_count": len(eligible),
        "records_considered": len(records),
        "source_status": source_status,
        "candidate_count": source.get("candidate_count"),
        "returned_count": source.get("returned_count", len(records)),
        "has_more": bool(source.get("has_more")),
        "history_complete": history_complete,
        "source_lineage_review_required_count": lineage_review_required_count,
        "source_lineage_unavailable_count": lineage_unavailable_count,
        "source_lineage_conflict_count": lineage_conflict_count,
        "source_lineage_scope_status": lineage_scope_status,
        "interpretation_limit": (
            "The available observation history was checked for supported patterns. "
            "This is not a clinical screening result."
            if history_complete else
            (
                "Some observations have source relationships awaiting correction review and were withheld from pattern assessment. "
                if lineage_review_required_count else ""
            )
            + (
                "Source lineage was not requested because this view lacks document-provenance permission; source-family completeness cannot be established. "
                if lineage_scope_status == "not_requested_permission" else ""
            )
            + (
                "The source-lineage scan was partial or unavailable; independent source-family coverage cannot be established. "
                if lineage_scope_status in {"partial", "unavailable", "unknown"} or source.get("lineage_scope_truncated") is True else ""
            )
            + (
                "Some observation source lineage remains contradictory; those records were withheld from pattern assessment. "
                if lineage_conflict_count else ""
            )
            + (
                "Some observation source lineage could not be checked; those records were withheld from pattern assessment. "
                if lineage_unavailable_count else ""
            )
            + "This review covers only the observations retrieved. Older or additional records may exist; "
            "no pattern found here does not establish that no change occurred."
        ),
    }


def evaluate_wellbeing_patterns(
    records: list[dict[str, Any]], now: datetime | str | None = None,
) -> list[dict[str, Any]]:
    """Return cautious recurrence, co-occurrence and measured-weight reviews.

    No free text is used to classify domains. No report count is interpreted as
    intake quantity, symptom severity, clinical risk, diagnosis, or causation.
    """
    as_of = _time(now) or datetime.now(timezone.utc)
    eligible = _eligible_records(records or [], as_of)
    by_subject_domain: dict[tuple[str, str], list[tuple]] = defaultdict(list)
    by_subject: dict[str, list[tuple]] = defaultdict(list)
    for row in eligible:
        subject, domain, occurred, item, source_ids = row
        by_subject_domain[(subject, domain)].append(row)
        by_subject[subject].append(row)

    reviews: list[dict[str, Any]] = []
    for (subject, domain), rows in by_subject_domain.items():
        distinct_records = {str(row[3]["id"]): row for row in rows}
        distinct_days = {row[2].date() for row in rows}
        distinct_sources = {source for row in rows for source in _source_reference_keys(row[3])}
        if len(distinct_records) >= 2 and len(distinct_days) >= 2 and len(distinct_sources) >= 2:
            ordered = sorted(distinct_records.values(), key=lambda row: row[2])
            refs = [_record_reference(row[3], domain) for row in ordered]
            reviews.append({
                "id": f"wellbeing-recurrence:{subject}:{domain}",
                "source": "wellbeing_intelligence",
                "record_id": f"{subject}:{domain}",
                "subject_label": refs[0].get("subject_label") or "care recipient",
                "category": "important_to_address",
                "title": f"Repeated reports about {_domain_label(domain)}",
                "reason": (
                    f"More than one report about {_domain_label(domain)} was recorded on "
                    "different days. Review the original notes together and compare them with "
                    "what is usual for the person. Repeated reports do not by themselves show "
                    "that the person's health is getting worse or explain why a change happened."
                ),
                "pattern_type": "wellbeing_domain_recurrence",
                "wellbeing_domain": domain,
                "record_count": len(refs),
                "distinct_source_reference_count": len(distinct_sources),
                "records": refs,
                "evidence_ids": sorted({source for row in ordered for source in row[4]}),
                "first_observed_at": refs[0]["occurred_at"],
                "last_observed_at": refs[-1]["occurred_at"],
                "interpretation_limit": "Reported recurrence is not a validated clinical screening result.",
            })

    # Compare only a small, explicit vocabulary of reported everyday states.
    # No sentiment model, severity score, or free-text similarity is used.
    allowed_states = {
        "eating_difficulty": {
            "chewing_difficulty_reported", "swallowing_difficulty_reported",
            "choking_reported", "eating_assistance_reported",
        },
        "nutrition": {"reduced_appetite_or_intake", "usual_or_good_appetite"},
        "weight": {"possible weight loss", "possible weight gain"},
        "hydration": {"reduced_drinking", "usual_or_good_drinking"},
        "sleep": {"disrupted_sleep", "reported_sleep_well"},
        "energy_fatigue": {"low_energy_or_tiredness", "usual_energy"},
        "bowel_discomfort": {"constipation_reported", "bowel_movement_reported"},
        "physical_discomfort": {"discomfort_reported", "discomfort_not_reported"},
    }
    for (subject, domain), rows in by_subject_domain.items():
        if domain not in allowed_states:
            continue
        state_rows = [
            row for row in rows
            if isinstance(row[3].get("normalized_value"), str)
            and row[3]["normalized_value"] in allowed_states[domain]
        ]
        by_day: dict[Any, list[tuple]] = defaultdict(list)
        for row in state_rows:
            by_day[row[2].date()].append(row)
        # Multiple same-day descriptions may conflict or refer to different
        # observation windows. Keep them visible as individual observations,
        # but do not choose one arbitrarily to manufacture a state transition.
        ordered = [
            day_rows[0]
            for _, day_rows in sorted(by_day.items())
            if len(day_rows) == 1
        ]
        if len(ordered) < 2:
            continue
        states = [row[3]["normalized_value"] for row in ordered]
        sources = {source for row in ordered for source in row[4]}
        if len(set(states)) < 2 or len(sources) < 2:
            continue
        refs = [_record_reference(row[3], domain) for row in ordered]
        reviews.append({
            "id": f"wellbeing-state-sequence:{subject}:{domain}",
            "source": "wellbeing_intelligence",
            "record_id": f"{subject}:{domain}",
            "category": "important_to_address",
            "title": f"Reports about {_domain_label(domain)} have changed",
            "reason": (
                f"Different descriptions of {_domain_label(domain)} were recorded on separate "
                "days. Review the original notes and dates together. These labels reflect the "
                "words recorded by caregivers; they do not measure severity or establish a cause."
            ),
            "pattern_type": "wellbeing_reported_state_sequence",
            "wellbeing_domain": domain,
            "reported_states": states,
            "record_count": len(refs),
            "records": refs,
            "evidence_ids": sorted(sources),
            "first_observed_at": refs[0]["occurred_at"],
            "last_observed_at": refs[-1]["occurred_at"],
            "interpretation_limit": "Explicit reported wording only; not a validated clinical scale.",
        })

    for subject, rows in by_subject.items():
        latest_time = max(row[2] for row in rows)
        # Cross-domain relationships are only surfaced when source events
        # overlap within 14 days, not merely within the 30-day retrieval window.
        cluster_rows = [row for row in rows if latest_time - row[2] <= timedelta(days=14)]
        domains = {row[1] for row in cluster_rows}
        days = {row[2].date() for row in cluster_rows}
        evidence_ids = {source for row in cluster_rows for source in row[4]}
        source_families = {
            family_id for row in cluster_rows
            for family_id in _source_reference_keys(row[3])
        }
        distinct = {str(row[3]["id"]): row for row in cluster_rows}
        if len(domains) < 2 or len(distinct) < 3 or len(days) < 2 or len(source_families) < 2:
            continue
        ordered = sorted(distinct.values(), key=lambda row: row[2])
        refs = [_record_reference(row[3], row[1]) for row in ordered]
        reviews.append({
            "id": f"wellbeing-cooccurrence:{subject}",
            "source": "wellbeing_intelligence",
            "record_id": subject,
            "subject_label": refs[0].get("subject_label") or "care recipient",
            "category": "important_to_address",
            "title": "Changes reported across several areas of physical wellbeing",
            "reason": (
                "Source-linked observations appear across more than one wellbeing area and "
                "on separate days. Consider the observations together and check whether the "
                "timing and context are relevant. This does not establish that the observations "
                "are related, that one caused another, or that a medical condition is present."
            ),
            "pattern_type": "wellbeing_cross_domain_cooccurrence",
            "wellbeing_domains": sorted(domains),
            "record_count": len(refs),
            "distinct_source_reference_count": len(source_families),
            "records": refs,
            "evidence_ids": sorted(evidence_ids),
            "first_observed_at": refs[0]["occurred_at"],
            "last_observed_at": refs[-1]["occurred_at"],
            "interpretation_limit": "Co-occurrence is not causation or a clinical risk score.",
        })

    for (subject, domain), rows in by_subject_domain.items():
        if domain != "weight":
            continue
        measurements = []
        for row in rows:
            kg = _weight_kg(row[3])
            if kg is not None:
                measurements.append((row[2], row[3], row[4], kg))
        # One measurement is a point, not a trend. Require separate dates and sources.
        by_day: dict[Any, list[tuple]] = defaultdict(list)
        for measurement in measurements:
            by_day[measurement[0].date()].append(measurement)
        # Multiple same-day weigh-ins may use different scales or conditions.
        # Do not silently choose one; only unambiguous single-measurement dates
        # enter this conservative first-to-latest comparison.
        ordered = [
            day_rows[0]
            for _, day_rows in sorted(by_day.items())
            if len(day_rows) == 1
        ]
        source_families = {
            family_id for item in ordered for family_id in _source_reference_keys(item[1])
        }
        if len(ordered) < 2 or len(source_families) < 2:
            continue
        first, latest = ordered[0], ordered[-1]
        change_pct = ((latest[3] - first[3]) / first[3]) * Decimal("100")
        refs = [_record_reference(item[1], "weight") for item in ordered]
        reviews.append({
            "id": f"wellbeing-weight-sequence:{subject}",
            "source": "wellbeing_intelligence",
            "record_id": subject,
            "subject_label": refs[0].get("subject_label") or "care recipient",
            "category": "important_to_address",
            "title": "More than one body-weight measurement is recorded",
            "reason": (
                "Separate body-weight measurements are available. Review the sequence using "
                "the same scale and comparable measurement conditions where possible. This "
                "calculation does not determine whether the change is clinically significant."
            ),
            "pattern_type": "wellbeing_weight_measurement_sequence",
            "first_weight_kg": str(first[3].quantize(Decimal("0.01"))),
            "latest_weight_kg": str(latest[3].quantize(Decimal("0.01"))),
            "change_percent": str(change_pct.quantize(Decimal("0.01"))),
            "record_count": len(refs),
            "distinct_source_reference_count": len(source_families),
            "records": refs,
            "evidence_ids": sorted({source for item in ordered for source in item[2]}),
            "first_observed_at": refs[0]["occurred_at"],
            "last_observed_at": refs[-1]["occurred_at"],
            "interpretation_limit": "Unit-normalized arithmetic only; not a malnutrition diagnosis or threshold.",
        })
    # Explicit fluid-volume and sleep-duration values are compared only when
    # their units are recognized. These are measurement sequences, not daily
    # totals: isolated drinks or sleep intervals must not be summed or guessed.
    for (subject, domain), rows in by_subject_domain.items():
        if domain not in {"hydration", "sleep"}:
            continue
        measurements = []
        for row in rows:
            raw = row[3].get("normalized_value")
            if raw is None:
                raw = row[3].get("value_text")
            try:
                amount = Decimal(str(raw).strip())
            except (InvalidOperation, ValueError, TypeError):
                continue
            if not amount.is_finite() or amount <= 0:
                continue
            unit = _key(row[3].get("units"))
            if domain == "hydration":
                if unit in {"ml", "milliliter", "milliliters", "millilitre", "millilitres"}:
                    normalized, label = amount, "mL"
                elif unit in {"l", "liter", "liters", "litre", "litres"}:
                    normalized, label = amount * Decimal("1000"), "mL"
                elif unit in {"fl_oz", "fluid_ounce", "fluid_ounces"}:
                    normalized, label = amount * Decimal("29.5735295625"), "mL"
                else:
                    continue
            else:
                if unit in {"min", "minute", "minutes"}:
                    normalized, label = amount, "minutes"
                elif unit in {"h", "hr", "hrs", "hour", "hours"}:
                    normalized, label = amount * Decimal("60"), "minutes"
                else:
                    continue
            measurements.append((row[2], row[3], row[4], normalized, label))
        by_day: dict[Any, list[tuple]] = defaultdict(list)
        for measurement in measurements:
            by_day[measurement[0].date()].append(measurement)
        # Multiple same-day entries may be separate drinks or overlapping
        # sleep intervals. Do not sum them or arbitrarily select one.
        ordered = [
            day_rows[0]
            for _, day_rows in sorted(by_day.items())
            if len(day_rows) == 1
        ]
        if len(ordered) < 2 or len({source for item in ordered for source in item[2]}) < 2:
            continue
        first, latest = ordered[0], ordered[-1]
        change_pct = ((latest[3] - first[3]) / first[3]) * Decimal("100")
        refs = [_record_reference(item[1], domain) for item in ordered]
        if domain == "hydration":
            pattern_type = "wellbeing_fluid_volume_measurement_sequence"
            title = "More than one fluid-volume measurement is recorded"
            reason = (
                "Separate fluid-volume measurements are recorded. Check what each one covers "
                "before comparing them. These values do not establish total daily fluid intake "
                "or dehydration."
            )
            first_key, latest_key = "first_volume_ml", "latest_volume_ml"
        else:
            pattern_type = "wellbeing_sleep_duration_measurement_sequence"
            title = "More than one sleep-duration measurement is recorded"
            reason = (
                "Separate sleep-duration measurements are recorded. Check that the same time "
                "period and recording method were used before comparing them. These values do "
                "not establish a sleep disorder or its cause."
            )
            first_key, latest_key = "first_duration_minutes", "latest_duration_minutes"
        reviews.append({
            "id": f"wellbeing-measurement-sequence:{subject}:{domain}",
            "source": "wellbeing_intelligence",
            "record_id": subject,
            "subject_label": refs[0].get("subject_label") or "care recipient",
            "category": "important_to_address",
            "title": title,
            "reason": reason,
            "pattern_type": pattern_type,
            first_key: str(first[3].quantize(Decimal("0.01"))),
            latest_key: str(latest[3].quantize(Decimal("0.01"))),
            "change_percent": str(change_pct.quantize(Decimal("0.01"))),
            "measurement_unit": first[4],
            "record_count": len(refs),
            "records": refs,
            "evidence_ids": sorted({source for item in ordered for source in item[2]}),
            "first_observed_at": refs[0]["occurred_at"],
            "last_observed_at": refs[-1]["occurred_at"],
            "interpretation_limit": "Unit-normalized arithmetic only; not a diagnosis or clinical threshold.",
        })
    return reviews
