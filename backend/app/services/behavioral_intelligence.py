"""Deterministic, evidence-grounded behavioural intelligence.

This is a read-only projection over source-attributed LCR observations. It never
writes accepted facts, diagnoses, establishes causation, or treats silence as absence.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

VERSION = "behavioural-intelligence.v1"
MAX_OBSERVATIONS = 1000
MIN_EPISODES = 3
MIN_DAYS = 2

BEHAVIOURS = {
    "agitation": ("agitat", "irritable", "irritab", "pacing", "shout", "yell", "struck out", "became aggressive"),
    "anxiety_fear": ("anxious", "anxiety", "afraid", "fearful", "frightened", "worried", "panic", "nervous", "nervousness", "uneasy"),
    "distress": ("distress", "upset", "crying", "tearful", "resist", "refus", "sobbing"),
    "confusion_disorientation": ("confus", "disorient", "lost", "does not know where", "doesn't know where", "not recognise", "not recognize", "did not recognise", "did not recognize", "misidentified"),
    "wandering": ("wander", "walked away", "tried to leave", "exit seeking", "exit-seeking", "getting lost", "got lost", "left the house", "tried to get out", "walked out"),
    "repetitive_questions": ("repeated question", "repeated questions", "repeatedly asked", "asked again", "asking again", "same question", "asked the same thing", "keeps asking", "repeated the question"),
    "sleep_behaviour": ("woke", "waking", "awake at night", "up all night", "night-time", "nighttime", "sleep disrupted", "could not sleep", "couldn't sleep", "restless overnight", "sleeping during the day", "daytime sleeping", "reversed sleep", "sleep-wake reversal"),
    "social_withdrawal_or_change": ("withdrew", "withdrawn", "avoided people", "avoided conversation", "stopped talking", "stopped joining", "less sociable", "unusually quiet"),
    "personal_care_resistance": ("resisted care", "resisted bathing", "resisted a bath", "refused bathing", "refused a bath", "refused shower", "resisted showering", "refused to get dressed", "refused dressing", "resisted dressing", "resisted washing", "difficulty with personal care"),
    "restlessness": ("restless", "unable to sit still", "pacing back and forth", "kept moving around"),
    "unusual_behaviour": ("unusual behaviour", "unusual behavior", "out of character", "not like herself", "not like himself", "acting differently", "behaving differently"),
}
MEDICAL_TERMS = {
    "possible_pain_or_discomfort": ("pain", "hurts", "aching", "sore", "discomfort", "grimacing"),
    "possible_infection_or_acute_illness": ("fever", "infection", "uti", "urinary infection", "chills", "unwell", "illness", "vomiting"),
    "possible_dehydration_or_reduced_intake": ("dehydrated", "not drinking", "reduced fluids", "poor intake"),
    "possible_constipation_or_toileting_issue": ("constipat*", "not passed stool", "urinary retention", "unable to urinate"),
    "possible_medication_related_change": ("medication change", "new medication", "dose changed", "missed dose", "medicine changed", "side effect"),
    "possible_sleep_disruption": ("sleep deprived", "no sleep", "hardly slept", "sleep disruption"),
    "possible_delirium_or_acute_confusional_state": ("delirium", "acute confusional state", "acute confusion"),
}
IMPROVEMENT = ("settled", "more settled", "calmed", "calmer", "less distressed", "less anxious", "less agitated", "improved", "reduced", "eased")
WORSENING = ("worsened", "more distressed", "more upset", "more agitated", "became more upset", "increased agitation", "increased distress", "made it worse", "made her worse", "escalated")
CONTEXT_KEYS = (
    "preceding_activity", "activity", "environment", "noise", "lighting", "temperature",
    "location", "people_present", "caregiver_approach", "communication", "routine_change",
    "time_of_day", "possible_discomfort", "intervention", "response", "outcome",
    "duration", "intensity", "caregiver_impact", "supervision_requirement", "care_task_difficulty",
)


def _text(value: Any) -> str:
    return " ".join(str(value or "").casefold().split())


def _contains_term(text: str, term: str) -> bool:
    """Match medical phrases on word boundaries; '*' denotes a word prefix."""
    prefix = term.endswith("*")
    token = term[:-1] if prefix else term
    pattern = r"\b" + re.escape(token).replace(r"\ ", r"\s+") + (r"\w*" if prefix else r"\b")
    return re.search(pattern, text) is not None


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


def _context(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
        except (TypeError, ValueError):
            marker = "Behavioural context (source quoted): "
            marker_at = value.rfind(marker)
            if marker_at >= 0:
                try:
                    parsed = json.loads(value[marker_at + len(marker):].strip())
                    return parsed if isinstance(parsed, dict) else {}
                except (TypeError, ValueError):
                    return {}
    return {}


_NEGATION_PATTERN = re.compile(
    r"\b(?:no|not(?!\s+only)|never|without|denies|denied|deny|doesn['’]t|didn['’]t|"
    r"isn['’]t|wasn['’]t|weren['’]t|hasn['’]t|hadn['’]t|"
    r"free\s+of|absence\s+of)\b",
    re.IGNORECASE,
)


def _sentence_has_unnegated_term(text: str, terms: tuple[str, ...]) -> bool:
    """Require a non-negated occurrence without letting negation cross clause boundaries."""
    return any(_contains_unnegated_term(text, term) for term in terms)


def _contains_negated_term(text: str, term: str) -> bool:
    """Return true when a matched phrase is explicitly negated in its own clause."""
    prefix_match = term.endswith("*")
    token = term[:-1] if prefix_match else term
    pattern = r"\b" + re.escape(token).replace(r"\ ", r"\s+") + (
        r"\w*" if prefix_match else r"\b"
    )
    sentences = re.split(r"(?<=[.!?;])\s+|\n+", text)
    for sentence in sentences:
        for clause in re.split(r"\b(?:but|however|although|yet|then)\b", sentence):
            for match in re.finditer(pattern, clause, re.IGNORECASE):
                if _NEGATION_PATTERN.search(clause[max(0, match.start() - 72):match.start()]):
                    return True
    return False


def _source_or_attribute_has_unnegated_term(attribute: str, source: str, term: str) -> bool:
    """Prefer source polarity over a structured label that may merely name the concept."""
    if _contains_term(source, term):
        return _contains_unnegated_term(source, term)
    return _contains_unnegated_term(attribute, term)


def _contains_unnegated_term(text: str, term: str) -> bool:
    """Match a phrase/prefix only when that occurrence is not explicitly negated."""
    prefix_match = term.endswith("*")
    token = term[:-1] if prefix_match else term
    pattern = r"\b" + re.escape(token).replace(r"\ ", r"\s+") + (
        r"\w*" if prefix_match else r"\b"
    )
    sentences = re.split(r"(?<=[.!?;])\s+|\n+", text)
    for sentence in sentences:
        clauses = re.split(r"\b(?:but|however|although|yet|then)\b", sentence)
        for clause in clauses:
            for match in re.finditer(pattern, clause, re.IGNORECASE):
                prefix = clause[max(0, match.start() - 72):match.start()]
                if not _NEGATION_PATTERN.search(prefix):
                    return True
    return False


def _categories(row: dict[str, Any]) -> list[str]:
    attribute = _text(row.get("attribute") or row.get("event_type") or row.get("observation_category"))
    source = _text(" ".join(str(row.get(k) or "") for k in ("source_passage", "value_text", "normalized_value", "title", "description")))
    result = []
    for category, terms in BEHAVIOURS.items():
        source_mentions_category = any(
            re.search(r"\b" + re.escape(term) + r"\w*\b", source)
            for term in terms
        )
        if source_mentions_category:
            if _sentence_has_unnegated_term(source, terms):
                result.append(category)
            continue
        if any(term in attribute for term in terms) or category.replace("_", " ") in attribute:
            result.append(category)
    return result


def _explicit_context(row: dict[str, Any]) -> dict[str, str]:
    raw = _context(row.get("context"))
    # Context metadata is not evidence by itself. Retain a value only when its
    # normalized wording is present in the accepted source passage/value.
    source_text = _text(" ".join(
        str(row.get(key) or "")
        for key in ("source_passage", "value_text", "normalized_value")
    ))
    result = {
        key: str(raw[key]).strip()[:240]
        for key in CONTEXT_KEYS
        if raw.get(key) is not None
        and str(raw[key]).strip()
        and _text(raw[key]) in source_text
    }
    occurred = _time(row.get("occurred_at") or row.get("observed_at"))
    zone = row.get("occurred_at_timezone")
    precision = _text(row.get("occurred_at_precision"))
    if occurred and zone and precision == "exact":
        try:
            hour = occurred.astimezone(ZoneInfo(str(zone))).hour
            result.setdefault("time_of_day", "morning" if 5 <= hour < 12 else "afternoon" if 12 <= hour < 17 else "evening" if 17 <= hour < 22 else "overnight")
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return result


def _textual_hedge_marker(row: dict[str, Any]) -> str | None:
    """Exclude hedged behaviour claims, not clear behaviour with an uncertain explanation."""
    source = _text(" ".join(
        str(row.get(key) or "")
        for key in ("source_passage", "value_text", "normalized_value")
    ))
    # The source passage can mention a behaviour different from the
    # extractor's primary attribute. Check the complete behaviour vocabulary.
    relevant_terms = [term for terms in BEHAVIOURS.values() for term in terms]
    behaviour_pattern = re.compile(
        r"\b(?:" + "|".join(
            re.escape(term).replace(r"\ ", r"\s+")
            for term in sorted(set(relevant_terms), key=len, reverse=True)
        ) + r")\w*\b",
        re.IGNORECASE,
    )
    hedge_pattern = re.compile(
        r"\b(?:maybe|perhaps|possibly|might(?:\s+have|\s+be)?|may\s+(?:have|be)|"
        r"could(?:\s+be|\s+have)?|seems?|seemed|appears?|appeared|apparently|"
        r"not\s+sure|i\s+think|i\s+thought|as\s+if)\b",
        re.IGNORECASE,
    )
    for sentence in re.split(r"(?<=[.!?;])\s+|\n+", source):
        behaviour_matches = list(behaviour_pattern.finditer(sentence))
        if not behaviour_matches:
            continue
        for hedge in hedge_pattern.finditer(sentence):
            # A hedge before the behaviour term qualifies the behavioural claim.
            # A hedge after a clearly stated behaviour often qualifies only the
            # proposed explanation (e.g. "distressed, perhaps because she was tired").
            if any(match.start() >= hedge.end() for match in behaviour_matches):
                return hedge.group(0)
            # "She was distressed, I think" qualifies the whole report; a causal
            # phrase after the behaviour ("maybe because of pain") does not.
            if hedge.start() > behaviour_matches[-1].end() and re.search(
                r"\b(?:i\s+think|i\s+thought|not\s+sure|seems?|apparently)\b",
                sentence[behaviour_matches[-1].end():],
                re.IGNORECASE,
            ):
                return hedge.group(0)
    return None


def _source_id(row: dict[str, Any]) -> str:
    return str(row.get("evidence_id") or row.get("source_id") or row.get("id") or "")


def _source_reference(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "observation_id": str(row.get("id") or ""),
        "source_record_id": str(row.get("source_record_id") or row.get("id") or ""),
        "source_record_type": str(row.get("source_record_type") or "evidence_observation"),
        "evidence_id": str(row.get("evidence_id") or ""),
        "observer_label": row.get("observer_label"),
        "observer_caregiver_id": row.get("observer_caregiver_id"),
        "recorded_by_caregiver_id": row.get("created_by_caregiver_id"),
        "occurred_at": row.get("occurred_at") or row.get("observed_at"),
        "recorded_at": row.get("recorded_at"),
        "occurred_at_precision": row.get("occurred_at_precision"),
        "epistemic_status": row.get("epistemic_status"),
    }


def _distinct(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse duplicate extraction of one episode, not separate episodes in one source.

    Evidence IDs represent source documents, not episode identity. Several dated
    observations may legitimately come from one caregiver note or document.
    """
    seen: set[tuple[str, str, str, str]] = set()
    result = []
    for row in sorted(
        rows,
        key=lambda r: (
            _time(r.get("occurred_at") or r.get("observed_at"))
            or datetime.max.replace(tzinfo=timezone.utc),
            str(r.get("id") or ""),
        ),
    ):
        source_id = _source_id(row)
        occurred = _time(row.get("occurred_at") or row.get("observed_at"))
        identity = (
            source_id,
            occurred.isoformat() if occurred else "unknown",
            _text(row.get("attribute")),
            _text(row.get("source_passage") or row.get("value_text")),
        )
        if source_id and identity not in seen:
            seen.add(identity)
            result.append(row)
    return result


def _source_diversity(rows: list[dict[str, Any]]) -> dict[str, Any]:
    evidence_sources = {_source_id(row) for row in rows if _source_id(row)}
    reporters = {
        str(row.get("observer_caregiver_id") or row.get("observer_label") or "").strip().casefold()
        for row in rows
        if str(row.get("observer_caregiver_id") or row.get("observer_label") or "").strip()
    }
    return {
        "distinct_source_count": len(evidence_sources),
        "distinct_reporter_count": len(reporters),
        "corroboration_status": (
            "multiple_reporters_recorded" if len(reporters) > 1
            else "single_reporter_or_reporter_unknown"
        ),
    }


def _response(row: dict[str, Any], context: dict[str, str]) -> str:
    value = _text(context.get("outcome") or context.get("response"))
    source = _text(row.get("source_passage"))
    combined = value + " " + source
    worsening = any(_contains_unnegated_term(combined, term) for term in WORSENING)
    improvement = any(_contains_unnegated_term(combined, term) for term in IMPROVEMENT)
    negated_improvement = any(_contains_negated_term(combined, term) for term in IMPROVEMENT)
    if worsening and improvement:
        return "reported_mixed_or_unclear"
    if worsening:
        return "reported_worsening"
    if improvement and negated_improvement:
        return "reported_mixed_or_unclear"
    if improvement:
        return "reported_improvement"
    return "reported_mixed_or_unclear" if value or negated_improvement else "outcome_not_recorded"


def build_behavioral_intelligence(
    observations: list[dict[str, Any]],
    *,
    person_id: str,
    as_of: datetime | None = None,
    truncated: bool = False,
) -> dict[str, Any]:
    now = _time(as_of) or datetime.now(timezone.utc)
    eligible: list[dict[str, Any]] = []
    valid_rows: list[dict[str, Any]] = []
    excluded = {"missing_event_time": 0, "uncertain_or_inferred": 0, "negated_or_ambiguous": 0, "missing_source": 0}
    for raw in observations[:MAX_OBSERVATIONS]:
        row = dict(raw)
        if str(row.get("person_id") or "") != str(person_id):
            continue
        if _text(row.get("epistemic_status")) not in {"reported", "observed", "verified"}:
            excluded["uncertain_or_inferred"] += 1
            continue
        if row.get("negated") is True:
            excluded["negated_or_ambiguous"] += 1
            continue
        if row.get("hedge_marker") or row.get("ambiguity_note") or _textual_hedge_marker(row):
            excluded["uncertain_or_inferred"] += 1
            continue
        if not _source_id(row):
            excluded["missing_source"] += 1
            continue
        occurred = _time(row.get("occurred_at") or row.get("observed_at"))
        precision = _text(row.get("occurred_at_precision"))
        if row.get("occurred_at") is not None and precision in {"unknown", "legacy_unverified", "unverified", "not_recorded"}:
            occurred = _time(row.get("observed_at"))
        if occurred is None:
            excluded["missing_event_time"] += 1
            continue
        if occurred > now:
            continue
        row["_occurred"] = occurred
        row["_categories"] = _categories(row)
        row["_context"] = _explicit_context(row)
        valid_rows.append(row)
        if row["_categories"]:
            eligible.append(row)

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in eligible:
        for category in row["_categories"]:
            grouped[category].append(row)

    findings, associations, responses, medical_flags = [], [], [], []
    for category, raw_rows in sorted(grouped.items()):
        rows = _distinct(raw_rows)
        dates = {r["_occurred"].date().isoformat() for r in rows}
        recurring = len(rows) >= MIN_EPISODES and len(dates) >= MIN_DAYS
        ids = sorted({str(r.get("evidence_id")) for r in rows if r.get("evidence_id")})
        source_record_ids = sorted({str(r.get("source_record_id") or r.get("id") or _source_id(r)) for r in rows if (r.get("source_record_id") or r.get("id") or _source_id(r))})
        first_observed = min(r["_occurred"] for r in rows)
        last_observed = max(r["_occurred"] for r in rows)
        observed_span_days = max(0, (last_observed.date() - first_observed.date()).days)
        findings.append({
            "category": category, "observation_count": len(rows),
            "distinct_observation_days": len(dates),
            "first_observed_at": first_observed.isoformat(),
            "last_observed_at": last_observed.isoformat(),
            "personal_history_reference": {
                "status": "descriptive_only",
                "observation_count": len(rows),
                "distinct_observation_days": len(dates),
                "observed_span_days": observed_span_days,
                "observation_coverage": "unknown",
                "stable_personal_baseline_established": False,
                "interpretation": "This describes the available recorded history for this behaviour. It is not a complete or stable personal baseline because observation coverage is unknown.",
            },
            "evidence_ids": ids,
            "source_record_ids": source_record_ids,
            "source_references": [_source_reference(r) for r in rows],
            "recorded_frequency_context": {
                "current_14_day_observation_count": sum(1 for r in rows if r["_occurred"] >= now - timedelta(days=14)),
                "previous_14_day_observation_count": sum(1 for r in rows if now - timedelta(days=28) <= r["_occurred"] < now - timedelta(days=14)),
                "comparison_status": "descriptive_counts_only_coverage_unknown",
                "interpretation": "These are recorded counts, not rates. A change in reporting frequency or missing observation coverage may explain the difference.",
            },
            "reported_intensity_values": sorted({str(r["_context"].get("intensity")) for r in rows if r["_context"].get("intensity")}),
            "reported_duration_values": sorted({str(r["_context"].get("duration")) for r in rows if r["_context"].get("duration")}),
            "pattern_status": "recurring_observations" if recurring else "limited_observations",
            "interpretation": "Repeated source-linked reports are present." if recurring else "There are not yet enough distinct observations to describe a recurring pattern.",
            "limitations": ["Counts describe recorded reports, not the true rate of behaviour.", "Unknown observation coverage means silence cannot be interpreted as absence."],
        })
        context_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        intervention_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            ctx = row["_context"]
            for key, value in ctx.items():
                if key not in {"intervention", "response", "outcome", "duration", "intensity"}:
                    context_groups[(key, _text(value))].append(row)
            intervention = _text(ctx.get("intervention"))
            if intervention:
                intervention_groups[(intervention, _response(row, ctx))].append(row)
        for (key, value), matched in context_groups.items():
            unique = _distinct(matched)
            days = {r["_occurred"].date().isoformat() for r in unique}
            if len(unique) < MIN_EPISODES or len(days) < MIN_DAYS:
                continue
            associations.append({
                "behaviour_category": category, "context_dimension": key,
                "context_value": value, "association_status": "suspected_association",
                "observation_count": len(unique), **_source_diversity(unique), "distinct_observation_days": len(days),
                "evidence_ids": sorted({str(r.get("evidence_id")) for r in unique if r.get("evidence_id")}),
                "source_record_ids": sorted({str(r.get("source_record_id") or r.get("id") or _source_id(r)) for r in unique if (r.get("source_record_id") or r.get("id") or _source_id(r))}),
                "source_references": [_source_reference(r) for r in unique],
                "statement": f"{category.replace('_', ' ')} has repeatedly been reported alongside {key.replace('_', ' ')}: {value}. This is an association to review, not an established cause.",
                "alternative_explanations": ["Other unrecorded circumstances may contribute.", "The association may be coincidental or reflect recording patterns.", "A physical or medical contributor may be present."],
            })
        for (intervention, response), matched in intervention_groups.items():
            responses.append({
                "behaviour_category": category, "intervention": intervention,
                "recorded_response": response, "observation_count": len(matched), **_source_diversity(matched),
                "evidence_ids": sorted({str(r.get("evidence_id")) for r in matched if r.get("evidence_id")}),
                "source_record_ids": sorted({str(r.get("source_record_id") or r.get("id") or _source_id(r)) for r in matched if (r.get("source_record_id") or r.get("id") or _source_id(r))}),
                "source_references": [_source_reference(r) for r in matched],
                "interpretation": "Recorded response history only; sequence does not establish that the intervention caused the outcome.",
            })
        for row in rows:
            attribute = _text(row.get("attribute"))
            source = _text(" ".join(str(row.get(key) or "") for key in ("source_passage", "value_text", "normalized_value"))) + " " + " ".join(_text(v) for k, v in row["_context"].items() if k == "possible_discomfort")
            possible = [
                flag for flag, terms in MEDICAL_TERMS.items()
                if any(_source_or_attribute_has_unnegated_term(attribute, source, term) for term in terms)
            ]
            sudden = any(_contains_unnegated_term(source, term) for term in ("sudden", "suddenly", "new confusion", "acute change", "rapid change", "much more confused", "newly confused", "marked change today", "worsening over hours"))
            cross_domain = []
            for other in valid_rows:
                if other is row:
                    continue
                other_attribute = _text(other.get("attribute"))
                other_text = _text(" ".join(str(other.get(key) or "") for key in ("source_passage", "value_text", "normalized_value")))
                other_flags = [
                    flag for flag, terms in MEDICAL_TERMS.items()
                    if any(_source_or_attribute_has_unnegated_term(other_attribute, other_text, term) for term in terms)
                ]
                if not other_flags:
                    continue
                delta_hours = abs((other["_occurred"] - row["_occurred"]).total_seconds()) / 3600
                if delta_hours > 72:
                    continue
                same_source = _source_id(other) == _source_id(row)
                cross_domain.append({
                    "possible_contributor": other_flags[0],
                    "source_attribute": str(other.get("attribute") or "")[:100],
                    "evidence_id": str(other.get("evidence_id") or ""),
                    "source_record_id": str(other.get("source_record_id") or other.get("id") or _source_id(other)),
                    "occurred_at": other["_occurred"].isoformat(),
                    "time_difference_hours": round(delta_hours, 1),
                    "relationship_status": "same_source_co_report" if same_source else "temporal_association_only",
                    "source_reference": _source_reference(other),
                })
            if possible or cross_domain or (sudden and category in {"confusion_disorientation", "agitation", "distress"}):
                contributors = sorted(set(possible + [item["possible_contributor"] for item in cross_domain]))
                source_refs = [_source_reference(row)] + [item["source_reference"] for item in cross_domain[:5]]
                evidence_ids = sorted({str(value) for value in [row.get("evidence_id")] + [item.get("evidence_id") for item in cross_domain] if value})
                source_record_ids = sorted({str(value) for value in [row.get("source_record_id") or row.get("id") or _source_id(row)] + [item.get("source_record_id") for item in cross_domain] if value})
                medical_flags.append({
                    "behaviour_category": category,
                    "possible_contributors": contributors,
                    "temporally_associated_observations": cross_domain[:5],
                    "sudden_change_language_present": sudden,
                    "evidence_ids": evidence_ids,
                    "source_record_ids": source_record_ids,
                    "source_references": source_refs,
                    "interpretation": "Physical or medical observations near a behavioural event are possible contributors to review only; temporal proximity does not establish a cause.",
                    "guidance": "If this behaviour change is new, sudden, marked or worsening, seek prompt professional assessment because physical or medical causes may contribute. Seek urgent help if the person is acutely unwell or in immediate danger. SolenOS cannot determine the cause.",
                })

    observed_days = {r["_occurred"].date() for r in eligible}
    baseline = {
        "status": "provisional_only" if len(eligible) >= 5 and len(observed_days) >= 14 else "not_established",
        "observation_coverage": "unknown",
        "reason": "Recorded observations do not establish a stable personal baseline without explicit subject-specific observation coverage. Any provisional baseline must remain qualified.",
    }
    return {
        "schema_version": VERSION, "person_id": str(person_id),
        "as_of": now.isoformat(), "status": "evidence_bounded_assessment",
        "baseline": baseline, "behavioural_findings": findings,
        "suspected_context_associations": associations,
        "intervention_response_history": responses,
        "possible_physical_or_medical_contributors": medical_flags,
        "coverage_and_uncertainty": {
            "source_observation_count": len(observations),
            "eligible_behaviour_observation_count": len(eligible),
            "excluded_observations": excluded,
            "source_scan_truncated": bool(truncated or len(observations) > MAX_OBSERVATIONS),
            "observation_coverage": "unknown", "missing_data_is_not_absence": True,
            "causal_claims_permitted": False,
            "limitations": [
                "This deterministic analysis is not a diagnosis or clinical assessment.",
                "A suspected context association is not an established trigger or cause.",
                "Recorded frequency is not a true rate without observation coverage.",
                "Reported, observed and verified evidence remain distinct.",
                "One evidence source is not counted more than once as independent corroboration.",
            ],
        },
    }


BEHAVIOURAL_COVERAGE_SUBJECT_TYPE = "mood_behaviour"
MIN_BASELINE_OBSERVATIONS = 5
MIN_BASELINE_SPAN_DAYS = 14


def apply_subject_specific_observation_coverage(
    projection: dict[str, Any],
    coverage_by_category: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Qualify behavioural history only with exact category coverage.

    A behavioural pattern may be described from reported observations without a
    baseline. A comparison baseline is established only when the same category
    has complete subject-specific coverage and enough dated history.
    """
    result = dict(projection)
    findings = []
    established_categories = []
    provisional_categories = []
    coverage_statuses = []

    for raw in projection.get("behavioural_findings", []):
        if not isinstance(raw, dict):
            continue
        finding = dict(raw)
        category = str(finding.get("category") or "").strip()
        coverage = coverage_by_category.get(category) if category else None
        if not isinstance(coverage, dict):
            coverage = {
                "coverage_status": "unknown",
                "coverage_fraction": None,
                "records": [],
                "limitations": ["No exact category-specific observation coverage was available."],
            }
        coverage_status = str(coverage.get("coverage_status") or "unknown")
        coverage_fraction = coverage.get("coverage_fraction")
        records = coverage.get("records") if isinstance(coverage.get("records"), list) else []
        coverage_record_ids = sorted({
            str(getattr(row, "id", None) or (row.get("id") if isinstance(row, dict) else "")).strip()
            for row in records
            if str(getattr(row, "id", None) or (row.get("id") if isinstance(row, dict) else "")).strip()
        })
        reference = finding.get("personal_history_reference")
        if not isinstance(reference, dict):
            reference = {}
        reference = dict(reference)
        enough_history = (
            int(finding.get("observation_count") or 0) >= MIN_BASELINE_OBSERVATIONS
            and int(finding.get("observed_span_days") or 0) >= MIN_BASELINE_SPAN_DAYS
        )
        complete_coverage = coverage_status == "covered" and coverage_fraction == 1.0
        established = bool(
            complete_coverage
            and enough_history
            and not (projection.get("coverage_and_uncertainty") or {}).get("source_scan_truncated", False)
        )
        baseline_status = "established" if established else (
            "provisional" if coverage_status in {"covered", "partial"} or enough_history else "not_established"
        )
        reference.update({
            "observation_coverage": coverage_status,
            "coverage_fraction": coverage_fraction,
            "coverage_record_ids": coverage_record_ids,
            "baseline_status": baseline_status,
            "stable_personal_baseline_established": established,
            "interpretation": (
                "This category has complete subject-specific observation coverage and sufficient dated history for a descriptive personal comparison baseline. It is not a diagnosis."
                if established else
                "This is a provisional description of recorded behaviour. A stable personal baseline is not established because observation coverage or dated history is insufficient."
            ),
        })
        finding["personal_history_reference"] = reference
        findings.append(finding)
        coverage_statuses.append(coverage_status)
        if established:
            established_categories.append(category)
        elif baseline_status == "provisional":
            provisional_categories.append(category)

    if findings and len(established_categories) == len(findings):
        overall_status = "established"
    elif established_categories:
        overall_status = "partially_established"
    elif provisional_categories:
        overall_status = "provisional_only"
    else:
        overall_status = "not_established"

    if coverage_statuses and all(value == "covered" for value in coverage_statuses):
        overall_coverage = "covered"
    elif any(value == "partial" for value in coverage_statuses):
        overall_coverage = "partial"
    elif any(value == "uncovered" for value in coverage_statuses):
        overall_coverage = "uncovered"
    else:
        overall_coverage = "unknown"

    result["behavioural_findings"] = findings
    result["baseline"] = {
        "status": overall_status,
        "observation_coverage": overall_coverage,
        "established_category_count": len(established_categories),
        "provisional_category_count": len(provisional_categories),
        "established_categories": sorted(set(established_categories)),
        "provisional_categories": sorted(set(provisional_categories)),
        "reason": (
            "Each category is assessed against its own observation coverage and dated history. "
            "A covered category does not establish a baseline for another category."
        ),
    }
    uncertainty = dict(result.get("coverage_and_uncertainty") or {})
    uncertainty["observation_coverage"] = overall_coverage
    uncertainty["subject_specific_coverage"] = {
        str(finding.get("category") or ""): {
            "status": finding.get("personal_history_reference", {}).get("observation_coverage"),
            "coverage_fraction": finding.get("personal_history_reference", {}).get("coverage_fraction"),
            "baseline_status": finding.get("personal_history_reference", {}).get("baseline_status"),
            "coverage_record_ids": finding.get("personal_history_reference", {}).get("coverage_record_ids", []),
        }
        for finding in findings
    }
    uncertainty["missing_data_is_not_absence"] = True
    uncertainty["causal_claims_permitted"] = False
    result["coverage_and_uncertainty"] = uncertainty
    return result
