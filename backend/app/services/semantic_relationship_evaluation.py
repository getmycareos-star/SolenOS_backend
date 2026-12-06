"""Conservative semantic relationship candidates for care assertions.

This module discovers review candidates beyond persisted relationship links.
It never merges identities, upgrades epistemic status, or declares clinical truth.
Callers must scope inputs to one authorized person before invoking it.
"""
from __future__ import annotations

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
}
_NEGATION = re.compile(r"\b(no|not|never|without|denies|denied|isn't|wasn't|hasn't|didn't)\b", re.I)
_HEDGE = re.compile(r"\b(maybe|perhaps|possibly|might|may|seems|seemed|appears|appeared|unsure|not sure)\b", re.I)


def _value(row: Any, key: str) -> Any:
    return row.get(key) if isinstance(row, dict) else getattr(row, key, None)


def _text(row: Any) -> str:
    return " ".join(str(_value(row, key) or "") for key in (
        "field", "assertion_kind", "asserted_value", "source_text", "value_text", "attribute"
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
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def evaluate_semantic_relationship_candidates(
    assertions: Iterable[Any],
    *,
    person_id: str,
    max_event_gap_days: int = 14,
    minimum_token_overlap: float = 0.5,
    max_pairs: int = 2000,
) -> dict[str, Any]:
    """Find bounded, person-scoped candidate relationships for human review.

    Exact subject/field alignment is required before text comparison. Event-time
    distance and context are retained as qualifiers; recorded time is never
    substituted for event time. A missing event time is explicitly unresolved.
    """
    if not str(person_id or "").strip():
        raise ValueError("person_id is required")
    if max_event_gap_days < 0 or max_pairs < 1:
        raise ValueError("relationship bounds must be non-negative and positive")
    rows = []
    for row in assertions:
        row_person = str(_value(row, "person_id") or "")
        if row_person != str(person_id):
            continue
        status = str(_value(row, "assertion_status") or "reported").casefold()
        if status in {"deleted", "withdrawn", "rejected", "retracted", "superseded", "invalidated"}:
            continue
        row_id = str(_value(row, "id") or "").strip()
        if row_id:
            rows.append(row)

    candidates = []
    comparisons = 0
    truncated = False
    rows.sort(key=lambda item: str(_value(item, "id") or ""))
    for index, left in enumerate(rows):
        for right in rows[index + 1:]:
            if comparisons >= max_pairs:
                truncated = True
                break
            comparisons += 1
            if (
                str(_value(left, "subject_type") or "") != str(_value(right, "subject_type") or "")
                or str(_value(left, "subject_id") or "") != str(_value(right, "subject_id") or "")
                or str(_value(left, "field") or "").casefold() != str(_value(right, "field") or "").casefold()
            ):
                continue
            left_id, right_id = str(_value(left, "id")), str(_value(right, "id"))
            if _value(left, "superseded_by_assertion_id") == right_id or _value(right, "superseded_by_assertion_id") == left_id:
                continue
            left_terms, left_negated, left_hedged = _normalise(_text(left))
            right_terms, right_negated, right_hedged = _normalise(_text(right))
            if not left_terms or not right_terms:
                continue
            overlap = len(left_terms & right_terms) / max(1, len(left_terms | right_terms))
            if overlap < minimum_token_overlap:
                continue

            left_time = _utc(_value(left, "occurred_at") or _value(left, "observed_at"))
            right_time = _utc(_value(right, "occurred_at") or _value(right, "observed_at"))
            temporal_status = "event_time_unresolved"
            if left_time and right_time:
                gap = abs((left_time - right_time).total_seconds()) / 86400
                temporal_status = "within_observation_window" if gap <= max_event_gap_days else "different_observation_windows"

            left_context = _value(left, "source_context")
            right_context = _value(right, "source_context")
            context_status = "context_not_comparable"
            if isinstance(left_context, dict) and isinstance(right_context, dict):
                shared = set(left_context) & set(right_context)
                context_status = (
                    "context_agrees_on_shared_fields"
                    if all(left_context[key] == right_context[key] for key in shared)
                    else "context_differs"
                )

            if left_negated != right_negated:
                relation = "possible_contradiction"
            elif temporal_status == "different_observation_windows":
                relation = "possible_temporal_recurrence_or_change"
            else:
                relation = "possible_same_topic_or_duplicate_report"

            candidates.append({
                "left_assertion_id": left_id,
                "right_assertion_id": right_id,
                "candidate_relation": relation,
                "lexical_overlap": round(overlap, 4),
                "temporal_status": temporal_status,
                "context_status": context_status,
                "uncertainty_present": left_hedged or right_hedged,
                "requires_human_review": True,
                "does_not_establish_truth_or_causation": True,
            })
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
