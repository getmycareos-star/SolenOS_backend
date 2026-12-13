"""Conservative semantic relationship candidates for care assertions.

This module discovers review candidates beyond persisted relationship links.
It never merges identities, upgrades epistemic status, or declares clinical truth.
Callers must scope inputs to one authorized person before invoking it.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any, Iterable

# Deliberately small, auditable normalization vocabulary. These are lexical
# variants, not a clinical ontology and not proof that two reports are equivalent.
_CONCEPT_ALIASES = {
    "shortness of breath": "breathlessness",
    "breathless": "breathlessness",
    "difficulty breathing": "breathlessness",
    "sob": "breathlessness",
    "not eating": "reduced_intake",
    "poor appetite": "reduced_intake",
    "eating less": "reduced_intake",
    "less food": "reduced_intake",
    "fell": "fall_event",
    "falling": "fall_event",
    "fall": "fall_event",
    "confused": "confusion",
    "confusion": "confusion",
    "disoriented": "confusion",
    "poor sleep": "sleep_disruption",
    "sleeping poorly": "sleep_disruption",
    "waking overnight": "sleep_disruption",
    "night waking": "sleep_disruption",
    "unsteady": "mobility_instability",
    "poor balance": "mobility_instability",
    "difficulty walking": "mobility_instability",
    "missed meals": "reduced_intake",
    "refusing food": "reduced_intake",
    "eating very little": "reduced_intake",
}
_NEGATION = re.compile(r"\b(no|not|never|without|denies|denied|isn't|wasn't|hasn't|didn't)\b", re.I)
_HEDGE = re.compile(r"\b(maybe|perhaps|possibly|might|may|seems|seemed|appears|appeared|unsure|not sure)\b", re.I)


def _value(row: Any, key: str) -> Any:
    getter = getattr(row, "get", None)
    if callable(getter):
        return getter(key)
    return getattr(row, key, None)


def _text(row: Any) -> str:
    # Subject/field/kind are structural filters, not semantic text. Including
    # them here would manufacture overlap between unrelated reports in the
    # same field and make the review queue noisy.
    return " ".join(str(_value(row, key) or "") for key in (
        "asserted_value", "source_text", "value_text", "attribute"
    )).strip()


def _normalise(text: str) -> tuple[set[str], bool, bool]:
    raw = " ".join(str(text or "").casefold().split())
    concepts = set()
    for phrase, concept in _CONCEPT_ALIASES.items():
        if phrase in raw:
            concepts.add(concept)
    tokens = set(re.findall(r"[a-z0-9]+", raw))
    tokens -= {"the", "and", "or", "a", "an", "is", "was", "were", "has", "had", "have", "of", "to", "in", "on", "with", "for"}
    # "Not eating" is a positive report of reduced intake, not a negation of it.
    # Remove that known symptom phrase before detecting grammatical negation.
    negation_text = raw.replace("not eating", "reduced intake")
    tokens -= {"no", "not", "never", "without", "denies", "denied"}
    return concepts | tokens, bool(_NEGATION.search(negation_text)), bool(_HEDGE.search(raw))


def _utc(value: Any) -> datetime | None:
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _event_window(row: Any) -> tuple[datetime | None, datetime | None]:
    context = _value(row, "source_context")
    context = context if isinstance(context, dict) else {}
    start = _utc(context.get("observation_window_start") or context.get("event_window_start") or context.get("observed_from"))
    end = _utc(context.get("observation_window_end") or context.get("event_window_end") or context.get("observed_to"))
    # Parse only machine-readable event-time text. Relative/free-text wording remains
    # unresolved until a trusted reference frame resolves it elsewhere.
    point = _utc(
        _value(row, "occurred_at")
        or _value(row, "observed_at")
        or _value(row, "event_time_text")
    )
    if start is None and point is not None:
        start = point
    if end is None and point is not None:
        end = point
    if start and end and start > end:
        return None, None
    return start, end


def evaluate_semantic_relationship_candidates(
    assertions: Iterable[Any],
    *,
    person_id: str,
    max_event_gap_days: int = 14,
    minimum_token_overlap: float = 0.5,
    max_pairs: int = 2000,
) -> dict[str, Any]:
    """Find bounded, person-scoped candidate relationships for human review.

    Exact subject and field alignment is required before text comparison.
    Event windows, recording delay, reporter and context are preserved as
    qualifiers. Recording time is never substituted for event time.
    """
    if not str(person_id or "").strip():
        raise ValueError("person_id is required")
    if max_event_gap_days < 0 or max_pairs < 1:
        raise ValueError("relationship bounds must be non-negative and positive")

    rows = []
    for row in assertions:
        if str(_value(row, "person_id") or "") != str(person_id):
            continue
        status = str(_value(row, "assertion_status") or "reported").casefold()
        if status in {"deleted", "withdrawn", "rejected", "retracted", "superseded", "invalidated"}:
            continue
        row_id = str(_value(row, "id") or "").strip()
        if row_id:
            rows.append(row)

    groups: dict[tuple[str, str, str], list[Any]] = {}
    for row in rows:
        key = (
            str(_value(row, "subject_type") or ""),
            str(_value(row, "subject_id") or ""),
            str(_value(row, "field") or "").casefold(),
        )
        groups.setdefault(key, []).append(row)
    for group_rows in groups.values():
        group_rows.sort(key=lambda item: str(_value(item, "id") or ""))

    candidates = []
    comparisons = 0
    truncated = False
    for group_key in sorted(groups):
        group_rows = groups[group_key]
        for index, left in enumerate(group_rows):
            for right in group_rows[index + 1:]:
                if comparisons >= max_pairs:
                    truncated = True
                    break
                comparisons += 1
                left_id = str(_value(left, "id"))
                right_id = str(_value(right, "id"))
                if (
                    _value(left, "superseded_by_assertion_id") == right_id
                    or _value(right, "superseded_by_assertion_id") == left_id
                ):
                    continue

                left_terms, left_negated, left_hedged = _normalise(_text(left))
                right_terms, right_negated, right_hedged = _normalise(_text(right))
                if not left_terms or not right_terms:
                    continue
                overlap = len(left_terms & right_terms) / max(1, len(left_terms | right_terms))
                if overlap < minimum_token_overlap:
                    continue

                left_start, left_end = _event_window(left)
                right_start, right_end = _event_window(right)
                temporal_status = "event_time_unresolved"
                event_gap_days = None
                if left_start and left_end and right_start and right_end:
                    if left_end < right_start:
                        event_gap_days = (right_start - left_end).total_seconds() / 86400
                    elif right_end < left_start:
                        event_gap_days = (left_start - right_end).total_seconds() / 86400
                    else:
                        event_gap_days = 0.0
                    temporal_status = (
                        "overlapping_observation_windows" if event_gap_days == 0
                        else "within_observation_window" if event_gap_days <= max_event_gap_days
                        else "different_observation_windows"
                    )

                left_context = _value(left, "source_context")
                right_context = _value(right, "source_context")
                context_status = "context_not_comparable"
                if isinstance(left_context, dict) and isinstance(right_context, dict):
                    shared = set(left_context) & set(right_context)
                    if shared:
                        context_status = (
                            "context_agrees_on_shared_fields"
                            if all(left_context[key] == right_context[key] for key in shared)
                            else "context_differs"
                        )

                left_recorded = _utc(_value(left, "recorded_at"))
                right_recorded = _utc(_value(right, "recorded_at"))
                recording_delay_hours = (
                    round(abs((left_recorded - right_recorded).total_seconds()) / 3600, 2)
                    if left_recorded and right_recorded else None
                )
                left_reporter = str(
                    _value(left, "created_by_caregiver_id") or _value(left, "source_label") or ""
                ).strip()
                right_reporter = str(
                    _value(right, "created_by_caregiver_id") or _value(right, "source_label") or ""
                ).strip()
                reporter_relation = (
                    "same_reporter" if left_reporter and left_reporter == right_reporter
                    else "different_reporters" if left_reporter and right_reporter
                    else "reporter_unknown"
                )

                if left_negated != right_negated:
                    relation = "possible_contradiction"
                elif temporal_status == "different_observation_windows":
                    relation = "possible_temporal_recurrence_or_change"
                elif context_status == "context_differs":
                    relation = "possible_contextual_difference"
                else:
                    relation = "possible_same_topic_or_duplicate_report"

                candidate_id = hashlib.sha256(
                    "::".join(sorted((left_id, right_id))).encode("utf-8")
                ).hexdigest()[:24]
                candidates.append({
                    "candidate_id": candidate_id,
                    "left_assertion_id": left_id,
                    "right_assertion_id": right_id,
                    "candidate_relation": relation,
                    "lexical_overlap": round(overlap, 4),
                    "temporal_status": temporal_status,
                    "event_gap_days": round(event_gap_days, 3) if event_gap_days is not None else None,
                    "recording_delay_hours": recording_delay_hours,
                    "reporter_relation": reporter_relation,
                    "context_status": context_status,
                    "uncertainty_present": left_hedged or right_hedged,
                    "negation_mismatch": left_negated != right_negated,
                    "matched_concepts": sorted(left_terms & right_terms),
                    "requires_human_review": True,
                    "does_not_establish_truth_or_causation": True,
                })
            if truncated:
                break
        if truncated:
            break

    return {
        "status": "indeterminate_truncated" if truncated else "candidate_evaluation_complete",
        "person_id": str(person_id),
        "assertions_considered": len(rows),
        "pairs_compared": comparisons,
        "candidate_count": len(candidates),
        "candidates": candidates,
        "truncated": truncated,
        "interpretation_limit": (
            "Candidates are lexical/structured review prompts, not semantic proof. "
            "No identity merge, truth upgrade, clinical conclusion, or automatic LCR write is permitted."
        ),
    }
