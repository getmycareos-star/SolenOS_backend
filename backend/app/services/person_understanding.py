"""Unified, deterministic person-understanding projection over the LCR.

This is a read-only composition layer. The LCR remains authoritative; this
projection does not create facts, infer diagnoses, or turn missing reports into
evidence of stability.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from app.services.improvement_intelligence import build_improvement_intelligence

from app.core.personal_baseline_taxonomy import (
    MONITORING_DIMENSIONS,
    TAXONOMY_VERSION,
    monitoring_dimensions_for_subject,
)

ENGINE_VERSION = "person-understanding.v16-trajectory-quality"
POLICY_VERSION = "person-understanding-policy.v1"


def _rows(value: Any) -> list[dict[str, Any]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _belongs_to_person(row: dict[str, Any], person_id: str) -> bool:
    """Reject explicit cross-person rows; callers must supply already-scoped sources.

    A missing person_id is tolerated only because several canonical LCR source
    projections omit the redundant foreign key after person-scoped retrieval.
    """
    row_person_id = row.get("person_id")
    return row_person_id is None or str(row_person_id) == str(person_id)


def _rows_for_person(value: Any, person_id: str) -> list[dict[str, Any]]:
    return [
        row for row in _rows(value)
        if _belongs_to_person(row, person_id)
    ]


def _is_ai_person_voice_interpretation(row: dict[str, Any]) -> bool:
    attribution = row.get("person_voice_attribution")
    return (
        isinstance(attribution, dict)
        and str(attribution.get("source_kind") or "").strip().casefold() == "ai_interpretation"
    )


def _dimensions_for(row: dict[str, Any]) -> list[str]:
    """Classify from semantic subject/type fields, never opaque record IDs."""
    dimensions: list[str] = []
    for field in (
        "subject_type", "field", "attribute", "claim_type", "assertion_kind",
        "observation_type", "category", "event_type",
    ):
        value = row.get(field)
        if value is None:
            continue
        for dimension in monitoring_dimensions_for_subject(value):
            if dimension not in dimensions:
                dimensions.append(dimension)
    return dimensions


def _personhood_category(row: dict[str, Any]) -> str:
    raw = (
        row.get("claim_type") or row.get("assertion_kind")
        or row.get("field") or row.get("attribute") or ""
    )
    category = str(raw).casefold().replace("-", "_").split(".")[-1]
    return category.strip()


def _person_voice_attribution(row: dict[str, Any]) -> dict[str, Any] | None:
    raw = row.get("person_voice_attribution")
    if not isinstance(raw, dict):
        return None
    allowed = {
        "category", "source_kind", "contributor_label", "communication_method",
        "support_used", "communication_certainty", "record_kind", "decision_under_consideration",
        "decision_context", "participation", "person_expression", "outcome",
        "relationship_to_wishes", "rationale", "unresolved_questions",
        "assent_inferred", "interpretation_limit",
    }
    attribution = {key: value for key, value in raw.items() if key in allowed}
    source_kind = str(attribution.get("source_kind") or "unknown").strip().casefold()
    supported_source_kinds = {
        "direct_expression",
        "historical_person_statement",
        "caregiver_observation",
        "third_party_report",
        "professional_documentation",
        "ai_interpretation",
        "unknown",
    }
    if source_kind not in supported_source_kinds:
        source_kind = "unknown"
    attribution["source_kind"] = source_kind
    attribution["currentness"] = "not_established"
    if source_kind == "historical_person_statement":
        # Preserve the earlier words, but never present them as current wishes.
        attribution["wording_status"] = "historical_person_words_not_independently_verified"
        attribution["currentness"] = "historical_not_current"
        attribution.setdefault(
            "interpretation_limit",
            "These are words attributed to the person at an earlier time. They are not automatically current wishes, and exact wording is not independently verified.",
        )
    elif source_kind == "direct_expression":
        attribution["wording_status"] = "not_verified_verbatim"
        attribution.setdefault(
            "interpretation_limit",
            "This is a source-attributed direct expression. Its currentness and exact wording are not independently verified.",
        )
    elif source_kind == "ai_interpretation":
        attribution["person_expression"] = None
        attribution["wording_status"] = "ai_generated_inference_not_person_expression"
        attribution.setdefault(
            "interpretation_limit",
            "This is an AI-generated interpretation awaiting caregiver review. It is not the person's expression or an established wish.",
        )
    else:
        attribution["person_expression"] = None
        attribution["wording_status"] = "not_verified_verbatim"
        attribution.setdefault(
            "interpretation_limit",
            "This is source-attributed Person's Voice information, not proof of current wishes, consent or agreement.",
        )
    return attribution


def _record_ref(row: dict[str, Any], source_type: str) -> dict[str, Any]:
    voice_attribution = _person_voice_attribution(row)
    content_value = str(
        row.get("content") or row.get("value") or row.get("state_value")
        or row.get("description") or row.get("decision_text")
        or row.get("outcome_text") or row.get("reason")
        or row.get("caregiver_action") or row.get("title") or ""
    )[:500]
    if (
        isinstance(voice_attribution, dict)
        and voice_attribution.get("source_kind") == "ai_interpretation"
    ):
        # Do not let an AI inference re-enter the projection through the
        # generic evidence/content field after person_expression was suppressed.
        content_value = ""
    return {
        "record_id": str(
            row.get("record_id") or row.get("baseline_id")
            or row.get("decision_id") or row.get("outcome_id") or row.get("id") or ""
        ),
        "decision_id": row.get("decision_id"),
        "outcome_id": row.get("outcome_id"),
        "source_type": source_type,
        "underlying_source_type": row.get("source_type"),
        "subject_type": row.get("subject_type"),
        "subject_id": row.get("subject_id"),
        "field": row.get("field") or row.get("attribute") or row.get("claim_type") or row.get("category"),
        "claim_type": row.get("claim_type"),
        # Preserve the actual baseline qualification result. Without these
        # fields the projection cannot distinguish an established baseline
        # from provisional or inactive history.
        "baseline_state": row.get("baseline_state"),
        "state_value": row.get("state_value"),
        "confidence": row.get("confidence"),
        "coverage_status": row.get("coverage_status"),
        "history_completeness": row.get("history_completeness"),
        "observation_density": row.get("observation_density"),
        "analysis_version": row.get("analysis_version"),
        "is_active": row.get("is_active"),
        "window_start": row.get("window_start"),
        "window_end": row.get("window_end"),
        "event_count": row.get("event_count"),
        "frequency_per_period": row.get("frequency_per_period"),
        "superseded_by_baseline_id": row.get("superseded_by_baseline_id"),
        "title": row.get("title"),
        "caregiver_action": row.get("caregiver_action"),
        "lifecycle_status": row.get("lifecycle_status"),
        "outcome_status": row.get("outcome_status"),
        "decision_link_status": row.get("decision_link_status"),
        "is_intended_outcome": row.get("is_intended_outcome"),
        "information_visibility": row.get("information_visibility"),
        "is_promoted_to_shared": row.get("is_promoted_to_shared"),
        "promoted_at": row.get("promoted_at"),
        "promotion_attributed": bool(row.get("promoted_by_caregiver_id")),
        # Preserve the fact that a source was attributed without carrying
        # caregiver account identifiers into the derived person projection.
        "reporter_attributed": bool(
            row.get("reported_by")
            or row.get("reported_by_caregiver_id")
            or row.get("observer_caregiver_id")
            or row.get("reported_by_label")
            or row.get("observer_label")
            or (
                row.get("caregiver_id")
                if row.get("source_type") == "caregiver_perspectives"
                else None
            )
        ),
        "event_time": (
            row.get("event_time") or row.get("first_observed_at")
            or row.get("decided_at") or row.get("observed_at")
        ),
        "recorded_at": row.get("recorded_at") or row.get("last_observed_at"),
        "evidence_ids": list(row.get("evidence_ids") or []),
        "source_record_ids": list(row.get("source_record_ids") or []),
        "information_status": row.get("information_status"),
        "epistemic_status": row.get("epistemic_status") or row.get("epistemic_state"),
        "person_voice_category": row.get("person_voice_category"),
        "person_voice_attribution": voice_attribution,
        "content": content_value,
        "interpretation_limit": row.get("interpretation_limit"),
    }


def _component_sha256(value: Any) -> str:
    """Fingerprint a retrieved component without copying its care content."""
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _stable_fingerprint_payload(value: Any) -> Any:
    """Remove retrieval-clock noise while retaining source and reference-date changes."""
    if not isinstance(value, dict):
        return value
    volatile_fields = {
        "as_of", "generated_at", "retrieved_at", "computed_at",
        "built_at", "captured_at",
    }
    stable = {
        key: item for key, item in value.items()
        if key not in volatile_fields
    }
    reference_time = value.get("as_of")
    if reference_time is not None:
        reference_text = (
            reference_time.isoformat()
            if hasattr(reference_time, "isoformat") else str(reference_time)
        )
        stable["reference_date"] = reference_text[:10]
    reproducibility = stable.get("reproducibility")
    if isinstance(reproducibility, dict):
        stable["reproducibility"] = {
            key: item for key, item in reproducibility.items()
            if key not in volatile_fields
        }
    return stable


def build_person_understanding_projection(
    *,
    person_id: str,
    historical_understanding: dict[str, Any] | None,
    behavioral_intelligence: dict[str, Any] | None = None,
    functional_independence: dict[str, Any] | None = None,
    wellbeing_intelligence: dict[str, Any] | None = None,
    caregiver_id: str | None = None,
) -> dict[str, Any]:
    """Compose the existing evidence-grounded projections into seven dimensions.

    All included material is already person-scoped by LCR retrieval. Explicit
    person mismatches are nevertheless rejected as a second composition guard.
    Unknown subjects remain unclassified; they are never assigned by keyword
    substring guesses or by an LLM.
    """
    historical = historical_understanding if isinstance(historical_understanding, dict) else {}
    historical_scope_valid = not (
        historical.get("person_id") is not None
        and str(historical.get("person_id")) != str(person_id)
    )
    if not historical_scope_valid:
        historical = {}
    behavioural = behavioral_intelligence if isinstance(behavioral_intelligence, dict) else {}
    behavioural_scope_valid = not (
        behavioural.get("person_id") is not None
        and str(behavioural.get("person_id")) != str(person_id)
    )
    if not behavioural_scope_valid:
        behavioural = {}
    functional_input_provided = isinstance(functional_independence, dict)
    functional = functional_independence if functional_input_provided else {}
    behavioural_input_provided = isinstance(behavioral_intelligence, dict)
    wellbeing = wellbeing_intelligence if isinstance(wellbeing_intelligence, dict) else {
        "status": "unavailable",
        "patterns": [],
        "history_complete": False,
        "interpretation_limit": "Structured wellbeing observations were not included in this retrieval.",
    }
    wellbeing_patterns = [
        {
            **pattern,
            **(
                {"records": _rows_for_person(pattern.get("records"), person_id)}
                if isinstance(pattern.get("records"), list) else {}
            ),
        }
        for pattern in _rows_for_person(wellbeing.get("patterns"), person_id)
    ]
    wellbeing_observations = _rows_for_person(wellbeing.get("observations"), person_id)
    if str(functional.get("person_id") or "") != str(person_id):
        functional = {}
    functional_profiles = _rows_for_person(functional.get("profiles"), person_id)
    baseline_understanding = historical.get("personal_baseline_understanding")
    if not isinstance(baseline_understanding, dict):
        baseline_understanding = {}

    dimensions: dict[str, dict[str, Any]] = {
        name: {
            "status": "unknown",
            "evidence": [],
            "personal_baselines": [],
            "caregiver_designated_baselines": [],
            "baseline_candidates_pending_review": [],
            "changes": [],
            "patterns": [],
            "wellbeing_patterns": [],
            "wellbeing_intelligence": None,
            "behavioural_findings": [],
            "preferences": [],
            "conflicts": [],
            "missing_information": [],
            "evidence_record_ids": [],
            "evidence_record_count": 0,
            "reporting_activity": {
                "record_count": 0,
                "distinct_event_days": 0,
                "distinct_reporters": 0,
                "source_types": [],
                "is_observation_coverage": False,
            },
            "baseline_status": "unknown",
            "interpretation_limit": (
                "No supported information was retrieved for this dimension. "
                "This does not mean the person has no needs or has remained unchanged."
            ),
        }
        for name in MONITORING_DIMENSIONS
    }
    unclassified: list[dict[str, Any]] = []
    reporter_keys_by_dimension: dict[str, set[str]] = {
        name: set() for name in MONITORING_DIMENSIONS
    }

    def add_rows(rows: list[dict[str, Any]], target_key: str, source_type: str) -> None:
        for row in rows:
            if not _belongs_to_person(row, person_id):
                continue
            # An AI interpretation may be shown as an explicitly labelled
            # review item, but it is not accepted evidence about the person.
            if _is_ai_person_voice_interpretation(row):
                continue
            mapped = _dimensions_for(row)
            if not mapped:
                unclassified.append(_record_ref(row, source_type))
                continue
            for dimension in mapped:
                dimensions[dimension][target_key].append(_record_ref(row, source_type))
                if target_key == "evidence":
                    reporter = row.get("reported_by") or row.get("recorded_by")
                    if reporter:
                        reporter_keys_by_dimension[dimension].add(str(reporter))

    historical_baselines = _rows(baseline_understanding.get("historical_baselines"))
    caregiver_designated = baseline_understanding.get("caregiver_designated")
    if not isinstance(caregiver_designated, dict):
        caregiver_designated = {}
    add_rows(_rows(historical.get("evidence")), "evidence", "historical_evidence")
    add_rows(historical_baselines, "personal_baselines", "historical_baseline")
    add_rows(_rows(caregiver_designated.get("established")), "caregiver_designated_baselines", "caregiver_baseline")
    add_rows(_rows(caregiver_designated.get("pending_review")), "baseline_candidates_pending_review", "baseline_candidate")

    add_rows(_rows(historical.get("changes")), "changes", "change")
    add_rows(_rows(historical.get("patterns")), "patterns", "pattern")
    add_rows(_rows(historical.get("conflicts")), "conflicts", "conflict")
    add_rows(_rows(historical.get("missing_information")), "missing_information", "missing_information")

    preferences = [
        row for row in _rows(historical.get("preferences"))
        if _belongs_to_person(row, person_id)
        and not _is_ai_person_voice_interpretation(row)
    ]
    for preference in preferences:
        mapped = _dimensions_for(preference) or ["lived_experience"]
        for dimension in mapped:
            dimensions[dimension]["preferences"].append(_record_ref(preference, "preference"))

    behavioural_findings = _rows(behavioural.get("behavioural_findings"))
    behavioural_coverage = (
        behavioural.get("coverage_and_uncertainty")
        if isinstance(behavioural.get("coverage_and_uncertainty"), dict) else {}
    )
    behavioural_history_truncated = behavioural_coverage.get("source_scan_truncated") is True
    for finding in behavioural_findings:
        if not _belongs_to_person(finding, person_id):
            continue
        mapped_dimensions = _dimensions_for(finding)
        if not mapped_dimensions:
            unclassified.append(_record_ref(finding, "behavioural_finding"))
            continue
        for dimension in mapped_dimensions:
            dimensions[dimension]["behavioural_findings"].append(
                _record_ref(finding, "behavioural_finding")
            )

    physical_projection = dimensions["physical_condition"]
    physical_projection["wellbeing_intelligence"] = {
        "status": wellbeing.get("status", "unavailable"),
        "history_complete": wellbeing.get("history_complete", False),
        "records_considered": wellbeing.get("records_considered", 0),
        "patterns": wellbeing_patterns[:20],
        "interpretation_limit": wellbeing.get("interpretation_limit"),
    }
    physical_projection["wellbeing_patterns"] = wellbeing_patterns[:20]
    physical_projection["wellbeing_observations"] = wellbeing_observations[:100]
    physical_projection["wellbeing_record_count"] = wellbeing.get(
        "eligible_observations_count", len(wellbeing_observations)
    )
    physical_projection["wellbeing_evidence_ids"] = sorted({
        str(evidence_id)
        for row in wellbeing_observations
        if isinstance(row, dict)
        for evidence_id in (row.get("evidence_ids") or [])
        if evidence_id
    } | {
        str(evidence_id)
        for pattern in wellbeing_patterns
        if isinstance(pattern, dict)
        for evidence_id in (pattern.get("evidence_ids") or [])
        if evidence_id
    })
    if wellbeing.get("status") != "available" or wellbeing.get("history_complete") is not True:
        physical_projection["status"] = "partial"
        physical_projection["interpretation_limit"] = (
            "The physical-condition view includes only the wellbeing observations retrieved. "
            "Some observation history is incomplete or unavailable; missing reports do not establish stability."
        )

    history_coverage = historical.get("coverage") if isinstance(historical.get("coverage"), dict) else {}
    baseline_source_coverage = baseline_understanding.get("source_coverage")
    if not isinstance(baseline_source_coverage, dict):
        baseline_source_coverage = {}
    baseline_source_status = baseline_source_coverage.get("baseline_records")
    baseline_understanding_status = baseline_understanding.get("status", "unknown")
    # Baseline source coverage is a positive assertion, not a blacklist.
    # Missing/unknown status must not be interpreted as a successful empty scan.
    baseline_retrieval_complete = (
        baseline_understanding_status == "available"
        and baseline_source_status in {"available", "empty"}
    )
    retrieval_complete = (
        historical.get("retrieval_status") == "available"
        and history_coverage.get("retrieval_scan_complete") is True
        and history_coverage.get("retrieval_projection_complete") is True
        and history_coverage.get("historical_projection_complete") is True
        and baseline_retrieval_complete
    )
    any_dimension_data = False
    for name, projection in dimensions.items():
        evidence_ids = sorted({
            record_id
            for key in (
                "evidence", "personal_baselines", "caregiver_designated_baselines",
                "baseline_candidates_pending_review", "changes", "patterns",
                "behavioural_findings", "preferences", "conflicts",
                "missing_information",
            )
            for record_id in (
                str(item.get("record_id") or "")
                for item in projection[key]
                if isinstance(item, dict)
            )
            if record_id
        })
        wellbeing_record_ids = {
            str(observation.get("record_id"))
            for observation in projection.get("wellbeing_observations", [])
            if isinstance(observation, dict) and observation.get("record_id")
        } | {
            str(record.get("record_id"))
            for pattern in projection.get("wellbeing_patterns", [])
            if isinstance(pattern, dict)
            for record in (pattern.get("records") or [])
            if isinstance(record, dict) and record.get("record_id")
        }
        evidence_ids = sorted(set(evidence_ids) | wellbeing_record_ids)
        projection["evidence_record_ids"] = evidence_ids
        evidence_rows = projection["evidence"]
        event_days = {
            str(item.get("event_time"))[:10]
            for item in evidence_rows if item.get("event_time")
        }
        reporters = reporter_keys_by_dimension[name]
        source_types = sorted({
            str(item.get("source_type"))
            for item in evidence_rows if item.get("source_type")
        })
        projection["evidence_record_count"] = len(evidence_rows)
        projection["reporting_activity"] = {
            "record_count": len(evidence_rows),
            "distinct_event_days": len(event_days),
            "distinct_reporters": len(reporters),
            "source_types": source_types,
            "is_observation_coverage": False,
            "interpretation_limit": (
                "These counts describe recorded reporting activity only. They do not establish how often the person was observed."
            ),
        }
        has_data = bool(
            evidence_ids or evidence_rows
            or projection.get("wellbeing_patterns")
            or projection.get("wellbeing_observations")
        )
        any_dimension_data = any_dimension_data or has_data
        active_baselines = [
            row for row in projection["personal_baselines"]
            if row.get("baseline_state") in {"established", "provisional"}
        ]
        if any(row.get("baseline_state") == "established" for row in active_baselines):
            projection["baseline_status"] = "established"
        elif active_baselines or projection["caregiver_designated_baselines"]:
            projection["baseline_status"] = "provisional"
        if has_data:
            projection["status"] = "available" if retrieval_complete else "partial"
            projection["interpretation_limit"] = (
                "This dimension summarizes only the person-scoped records and "
                "baseline evidence listed here. It is not a diagnosis or a complete clinical assessment."
                if retrieval_complete else
                "This dimension is based on a partial retrieval. Missing records may change the interpretation."
            )
        elif not retrieval_complete:
            projection["status"] = "partial"

    if behavioural_history_truncated:
        mood_projection = dimensions["mood_behaviour"]
        mood_projection["status"] = "partial"
        mood_projection["interpretation_limit"] = (
            "Some behavioural source observations were beyond the analysis limit. "
            "The patterns shown are incomplete and must not be treated as a complete view."
        )

    personhood_categories = {
        "identity_individuality", "daily_routines", "personal_priorities",
        "decision_participation",
    }
    personhood_source_types = {
        "caregiver_contexts", "caregiver_perspectives",
        "assertions", "evidence_observations", "caregiver_observations",
    }
    personhood_record_ids = {
        str(row.get("record_id") or row.get("id") or "")
        for row in _rows_for_person(historical.get("evidence"), person_id)
        if (
            not _is_ai_person_voice_interpretation(row)
            and (
                _personhood_category(row) in personhood_categories
                or isinstance(row.get("person_voice_attribution"), dict)
                or row.get("source_type") in personhood_source_types
            )
            and (row.get("record_id") or row.get("id"))
        )
    }
    personhood_record_count = len(personhood_record_ids)
    any_dimension_data = any_dimension_data or personhood_record_count > 0

    if functional_profiles:
        daily_function = dimensions["daily_function_independence"]
        daily_function["status"] = (
            "available" if functional.get("history_complete") is True else "partial"
        )
        daily_function["functional_profile_count"] = len(functional_profiles)
        daily_function["interpretation_limit"] = (
            "Structured activity profiles are based on explicitly recorded observations. "
            "The earliest observation is provisional and unobserved activities remain unknown."
        )
    any_dimension_data = any_dimension_data or bool(functional_profiles)
    source_snapshot = historical.get("reproducibility")
    if not isinstance(source_snapshot, dict):
        source_snapshot = {}
    historical_source_manifest = source_snapshot.get("source_manifest")
    if not isinstance(historical_source_manifest, dict):
        historical_source_manifest = {}
    # This is an ephemeral version vector for this exact retrieval, not a
    # persisted immutable history snapshot. Hashes let consumers compare runs
    # without exposing source text or pretending omitted history was captured.
    dependency_sources = {
        str(source_name): {
            "status": source.get("status"),
            "record_count": source.get("record_count"),
            "sha256": source.get("sha256"),
        }
        for source_name, source in sorted(historical_source_manifest.items())
        if isinstance(source, dict)
    }
    dependency_version_vector = {
        "person_understanding_engine": ENGINE_VERSION,
        "person_understanding_policy": POLICY_VERSION,
        "personal_monitoring_taxonomy": TAXONOMY_VERSION,
        "person_scope_sha256": _component_sha256({"person_id": str(person_id)}),
        "caregiver_scope_sha256": _component_sha256({"caregiver_id": str(caregiver_id or "unbound")}),
        "historical_algorithm": source_snapshot.get("algorithm_version"),
        "historical_source_snapshot_sha256": source_snapshot.get("source_snapshot_sha256"),
        "historical_projection_sha256": _component_sha256(_stable_fingerprint_payload(historical)),
        "functional_algorithm": functional.get("version"),
        "functional_input_sha256": _component_sha256(_stable_fingerprint_payload(functional)),
        "wellbeing_algorithm": wellbeing.get("version"),
        "wellbeing_input_sha256": _component_sha256(_stable_fingerprint_payload(wellbeing)),
        "behavioural_algorithm": behavioural.get("version"),
        "behavioural_input_sha256": _component_sha256(_stable_fingerprint_payload(behavioural)),
    }
    dependency_snapshot_sha256 = _component_sha256(dependency_version_vector)
    wellbeing_retrieval_complete = (
        wellbeing.get("status") == "available"
        and wellbeing.get("history_complete") is True
    )
    functional_retrieval_complete = (
        not functional_input_provided
        or (
            functional.get("retrieval_status") in {"available", "empty"}
            and functional.get("history_complete") is True
        )
    )
    behavioural_retrieval_complete = (
        not behavioural_input_provided
        or (
            behavioural_scope_valid
            and (
                behavioural.get("status") in {"available", "empty"}
                or (
                    behavioural.get("status") == "evidence_bounded_assessment"
                    and isinstance(behavioural_coverage, dict)
                    and behavioural_coverage.get("source_scan_truncated") is False
                )
            )
            and not behavioural_history_truncated
        )
    )
    # A trajectory projection is a source-backed navigation layer over dated
    # observations. It is intentionally kept separate from the seven domain
    # dimensions: a multi-domain window does not prove that its observations
    # are related, worsening, improving, or clinically meaningful.
    historical_coverage = historical.get("coverage") if isinstance(historical.get("coverage"), dict) else {}
    trajectory_projection_counts = (
        historical_coverage.get("projection_counts")
        if isinstance(historical_coverage.get("projection_counts"), dict) else {}
    )
    try:
        trajectory_candidate_count = max(
            0, int(trajectory_projection_counts.get("trajectory_candidates", 0))
        )
    except (TypeError, ValueError):
        trajectory_candidate_count = 0
    raw_trajectory_candidates = _rows(historical.get("trajectory_candidates"))
    trajectory_candidates = [
        row for row in raw_trajectory_candidates
        if str(row.get("subject_type") or "").casefold() == "person"
        and str(row.get("subject_id") or "") == str(person_id)
    ]
    out_of_scope_trajectory_candidate_count = (
        len(raw_trajectory_candidates) - len(trajectory_candidates)
    )
    trajectory_projection_complete = (
        historical_coverage.get("history_coverage") == "complete"
        and historical_coverage.get("retrieval_scan_complete") is True
        and historical_coverage.get("retrieval_projection_complete") is True
        and not (historical_coverage.get("missing_required_sources") or [])
        and "trajectory_candidates" not in (historical_coverage.get("truncated_sections") or [])
    )
    trajectory_candidates_safe = []
    for candidate in trajectory_candidates[:8]:
        # Person Understanding carries the integrated trajectory summary and
        # source IDs. Detailed record wording/timestamps remain in the
        # Longitudinal Care Understanding line so the prompt does not duplicate
        # the same raw evidence twice.
        trajectory_candidates_safe.append({
            key: candidate.get(key)
            for key in (
                "status", "direction", "direction_basis", "direction_sequence", "direction_sequence_count", "direction_sequence_truncated",
                "directional_event_day_count", "direction_evidence_record_count",
                "start_event_day", "end_event_day", "event_day_span",
                "maximum_adjacent_gap_days", "maximum_window_span_days",
                "distinct_event_days", "distinct_attributes",
                "supporting_record_count", "supporting_records_truncated",
            )
            if key in candidate
        } | {
            "supporting_record_ids": list(candidate.get("supporting_record_ids") or [])[:8],
            "relationship_established": False,
            "causation_established": False,
        })
    # Trajectory candidates count as person-scoped understanding only after
    # they have been filtered to the authenticated recipient above.
    any_dimension_data = any_dimension_data or bool(trajectory_candidates_safe)
    global_status = (
        "available"
        if retrieval_complete and functional_retrieval_complete and wellbeing_retrieval_complete
        and behavioural_retrieval_complete and any_dimension_data
        else "unknown"
        if retrieval_complete and functional_retrieval_complete and wellbeing_retrieval_complete
        and behavioural_retrieval_complete
        else "partial"
    )

    trajectory_understanding = {
        "status": (
            "available" if trajectory_candidates_safe and trajectory_projection_complete
            else "partial" if trajectory_candidates_safe
            else "no_candidate_in_complete_retrieval" if trajectory_projection_complete
            else "unknown"
        ),
        "history_complete": trajectory_projection_complete,
        "candidate_count": max(trajectory_candidate_count, len(trajectory_candidates)),
        "returned_candidate_count": len(trajectory_candidates_safe),
        "truncated": (
            max(trajectory_candidate_count, len(trajectory_candidates)) > len(trajectory_candidates_safe)
            or "trajectory_candidates" in (historical_coverage.get("truncated_sections") or [])
        ),
        "candidates": trajectory_candidates_safe,
        "interpretation_limit": (
            "These are same-person, dated multi-domain windows assembled to help review the care journey. "
            "Temporal grouping does not establish that observations are related, that one caused another, "
            "or that the person is worsening or recovering. Direction is included only when repeated "
            "explicit source wording supports it. An incomplete retrieval cannot establish that no "
            "additional trajectory candidate exists."
        ),
    }
    trajectory_projection_quality = {
        "status": (
            "complete" if trajectory_projection_complete and not trajectory_understanding["truncated"]
            else "partial" if trajectory_candidates_safe or trajectory_understanding["truncated"]
            else "unknown"
        ),
        "authenticated_subject_scope_applied": bool(person_id),
        "out_of_scope_candidates_excluded": out_of_scope_trajectory_candidate_count,
        "history_scan_complete": historical_coverage.get("retrieval_scan_complete") is True,
        "source_projection_complete": historical_coverage.get("retrieval_projection_complete") is True,
        "trajectory_section_complete": trajectory_projection_complete,
        "candidate_projection_truncated": trajectory_understanding["truncated"],
        "supporting_record_projection_truncated": any(
            candidate.get("supporting_records_truncated") is True
            for candidate in trajectory_candidates_safe
        ),
        "direction_sequence_truncated": any(
            candidate.get("direction_sequence_truncated") is True
            for candidate in trajectory_candidates_safe
        ),
        "source_truth_independently_verified": False,
        "clinical_accuracy_validated": False,
        "causation_assessed": False,
        "interpretation_limit": (
            "These checks describe subject scoping, retrieval coverage and projection limits. "
            "They do not independently verify source truth, clinical accuracy or causation."
        ),
    }
    return {
        "engine_version": ENGINE_VERSION,
        "improvement_intelligence": build_improvement_intelligence(person_understanding={
            "status": global_status,
            "dependency_manifest": {
                "status": "complete" if retrieval_complete and functional_retrieval_complete and wellbeing_retrieval_complete and behavioural_retrieval_complete else "partial",
                "dependency_snapshot_sha256": dependency_snapshot_sha256,
                "historical_sources": dependency_sources,
            },
            "dimensions": dimensions,
        }),
        "policy_version": POLICY_VERSION,
        "person_id": str(person_id),
        "status": global_status,
        "source_snapshot_sha256": source_snapshot.get("source_snapshot_sha256"),
        "dependency_manifest": {
            "snapshot_kind": "ephemeral_retrieval_version_vector",
            "status": (
                "complete"
                if retrieval_complete and functional_retrieval_complete and wellbeing_retrieval_complete
                and behavioural_retrieval_complete
                else "partial"
            ),
            "dependency_snapshot_sha256": dependency_snapshot_sha256,
            "version_vector": dependency_version_vector,
            "historical_sources": dependency_sources,
            "interpretation_limit": (
                "This fingerprint identifies the inputs used for this projection run. "
                "It is not a persisted historical snapshot and cannot reconstruct omitted source history."
            ),
        },
        "historical_understanding_status": historical.get("retrieval_status", "unavailable"),
        "behavioural_understanding_status": behavioural.get("status", "unavailable"),
        "longitudinal_trajectory_understanding": trajectory_understanding,
        "dimensions": dimensions,
        "wellbeing_intelligence": {
            "status": wellbeing.get("status", "unavailable"),
            "retrieval_complete": wellbeing_retrieval_complete,
            "history_complete": wellbeing.get("history_complete", False),
            "patterns": wellbeing_patterns[:20],
            "observations": wellbeing_observations[:100],
            "eligible_observations_count": wellbeing.get(
                "eligible_observations_count", len(wellbeing_observations)
            ),
            "interpretation_limit": wellbeing.get("interpretation_limit"),
        },
        "correction_history": [
            {
                "record_id": row.get("record_id"),
                "source_type": row.get("source_type"),
                "target_type": row.get("target_type"),
                "target_id": row.get("target_id"),
                "status": row.get("status"),
                "correction_refs": row.get("correction_refs"),
                "recorded_at": row.get("recorded_at"),
                "processed_at": row.get("processed_at"),
                "original_text": row.get("original_text"),
                "corrected_text": row.get("corrected_text"),
                "reason": row.get("reason"),
                "person_voice_category": row.get("person_voice_category"),
                "person_voice_attribution": _person_voice_attribution(row),
                "interpretation_limit": row.get("interpretation_limit") or (
                    "This history records that a care detail changed. The corrected account remains attributed to its source and is not independent verification."
                ),
            }
            for row in _rows(historical.get("corrections"))
            if _belongs_to_person(row, person_id)
        ][:40],
        "correction_history_interpretation_limit": (
            "Earlier versions are retained to explain what changed. They must not be treated as current accepted care information."
        ),
        "personhood": {
            "preferences": [
                _record_ref(row, "preference") for row in preferences[:40]
            ],
            "identity_and_individuality": [
                _record_ref(row, "caregiver_perspective")
                for row in _rows(historical.get("evidence"))
                if _personhood_category(row) == "identity_individuality"
                and _belongs_to_person(row, person_id)
            ][:20],
            "daily_routines": [
                _record_ref(row, "caregiver_perspective")
                for row in _rows(historical.get("evidence"))
                if _personhood_category(row) == "daily_routines"
                and _belongs_to_person(row, person_id)
            ][:20],
            "personal_priorities": [
                _record_ref(row, "caregiver_perspective")
                for row in _rows(historical.get("evidence"))
                if _personhood_category(row) == "personal_priorities"
                and _belongs_to_person(row, person_id)
            ][:20],
            "decision_participation": [
                _record_ref(row, "caregiver_perspective")
                for row in _rows(historical.get("evidence"))
                if _personhood_category(row) == "decision_participation"
                and _belongs_to_person(row, person_id)
            ][:20],
            "voice_and_choice": [
                _record_ref(row, "person_voice")
                for row in _rows(historical.get("evidence"))
                if isinstance(row.get("person_voice_attribution"), dict)
                and _belongs_to_person(row, person_id)
            ][:30],
            "reported_context": [
                _record_ref(row, str(row.get("source_type") or "caregiver_context"))
                for row in _rows(historical.get("evidence"))
                if (
                    row.get("source_type") in {
                        "caregiver_contexts", "caregiver_perspectives",
                        "assertions", "evidence_observations", "caregiver_observations",
                    }
                    and _belongs_to_person(row, person_id)
                )
            ][:30],
            "interpretation_limit": (
                "Preferences and personal context are source-attributed reports about what matters to the person. "
                "They are not inferred from diagnosis or assumed to be permanent."
            ),
        },
        "functional_abilities": dimensions["daily_function_independence"],
        "functional_ability_intelligence": {
            "version": functional.get("version"),
            "status": (
                "unavailable"
                if functional.get("retrieval_status", "unavailable") == "unavailable"
                else "partial"
                if functional.get("retrieval_status") == "partial" or functional.get("history_complete") is not True
                else (functional.get("overall_interpretation") or {}).get("status", "unavailable")
                if isinstance(functional.get("overall_interpretation"), dict)
                else "unavailable"
            ),
            "history_complete": functional.get("history_complete", False),
            "truncated": functional.get("truncated", True),
            "profiles": functional_profiles[:20],
            "caregiver_follow_up_candidates": [
                {
                    "activity": item.get("activity"),
                    "question": str(item.get("question") or "")[:280],
                    "reason": str(item.get("reason") or "")[:200],
                    "priority": item.get("priority"),
                    "evidence_ids": [str(value) for value in item.get("evidence_ids", [])[:4]],
                    "conversation_only": True,
                    "persisted_question": False,
                    "creates_task": False,
                }
                for item in _rows_for_person(functional.get("caregiver_follow_up_candidates"), person_id)[:5]
            ],
            "follow_up_policy": {
                "maximum_questions_per_turn": 1,
                "conversation_only": True,
                "existing_necessary_open_questions_take_priority": True,
                "persisted_questions_created": False,
                "tasks_created": False,
            },
            "preserved_abilities": _rows_for_person(functional.get("preserved_abilities"), person_id)[:20],
            "support_implications": (
                functional.get("support_implications")
                if isinstance(functional.get("support_implications"), dict) else {}
            ),
            "overall_interpretation": (
                functional.get("overall_interpretation")
                if isinstance(functional.get("overall_interpretation"), dict) else {
                    "status": "unavailable",
                    "statement": "Structured functional observations were not available in this retrieval.",
                    "unobserved_activities_are_unknown": True,
                    "causation_assessed": False,
                    "clinical_diagnosis_made": False,
                }
            ),
            "limitations": [
                str(item)[:400] for item in (functional.get("limitations") or [])[:8]
            ],
            "retrieval_status": functional.get("retrieval_status", "unavailable"),
            "interpretation_limit": (
                "These are explicit, source-linked observations about activities and support. "
                "The earliest available observation is provisional, not a verified historical baseline. "
                "Unobserved activities remain unknown."
            ),
        },
        "health_and_treatment": dimensions["treatment_health"],
        "behavioural_understanding": dimensions["mood_behaviour"],
        "relationships": {
            "source_relationships": _rows_for_person(historical.get("relationships"), person_id)[:40],
            "suspected_context_associations": [
                row for row in _rows(behavioural.get("suspected_context_associations"))
                if _belongs_to_person(row, person_id)
            ][:30],
            "possible_physical_or_medical_contributors": [
                row for row in _rows(behavioural.get("possible_physical_or_medical_contributors"))
                if _belongs_to_person(row, person_id)
            ][:20],
            "causation_established": False,
            "interpretation_limit": "These are possible relationships for review, not established triggers, mechanisms, or causes.",
        },
        "care_support_considerations": {
            "decision_support_status": (
                historical.get("decision_support", {}).get("status", "unavailable")
                if isinstance(historical.get("decision_support"), dict) else "unavailable"
            ),
            "recorded_decisions": _rows_for_person(
                (historical.get("decision_support") or {}).get("decisions")
                if isinstance(historical.get("decision_support"), dict) else [],
                person_id,
            )[:30],
            "reported_outcomes": _rows_for_person(
                (historical.get("decision_support") or {}).get("outcomes")
                if isinstance(historical.get("decision_support"), dict) else [],
                person_id,
            )[:40],
            "follow_up_candidates": _rows_for_person(
                (historical.get("decision_support") or {}).get("follow_up_candidates")
                if isinstance(historical.get("decision_support"), dict) else [],
                person_id,
            )[:20],
            "decision_outcome_interpretation_limit": (
                (historical.get("decision_support") or {}).get("interpretation_limit")
                if isinstance(historical.get("decision_support"), dict) else
                "Decision and outcome history was not available in this retrieval."
            ),
            "unresolved_information": [
                _record_ref(row, "missing_information")
                for row in _rows(historical.get("missing_information"))[:30]
                if _belongs_to_person(row, person_id)
            ],
            "conflicts_requiring_review": [
                _record_ref(row, "conflict")
                for row in _rows(historical.get("conflicts"))[:30]
                if _belongs_to_person(row, person_id)
            ],
            "caregiver_context_associations": [
                row for row in _rows(behavioural.get("suspected_context_associations"))
                if _belongs_to_person(row, person_id)
                and row.get("context_dimension") in {
                    "caregiver_impact", "supervision_requirement", "care_task_difficulty"
                }
            ][:20],
            "interpretation_limit": "These are information gaps, conflicts, and caregiver-reported support contexts for review. They are not a clinical care plan or a directive to change treatment.",
        },
        "longitudinal_understanding": {
            "changes": [
                _record_ref(row, "change") for row in _rows(historical.get("changes"))[:40]
                if _belongs_to_person(row, person_id)
            ],
            "patterns": [
                _record_ref(row, "pattern") for row in _rows(historical.get("patterns"))[:40]
                if _belongs_to_person(row, person_id)
            ],
            "interpretation_limit": (
                "Relationships and repeated patterns are descriptive. They do not establish causation."
            ),
        },
        "unclassified_records": unclassified[:40],
        "quality": {
            "retrieval_complete": retrieval_complete,
            "baseline_retrieval_complete": baseline_retrieval_complete,
            "baseline_source_status": baseline_source_status,
            "behavioural_retrieval_complete": behavioural_retrieval_complete,
            "history_coverage": historical.get("coverage", {}).get("history_coverage") if isinstance(historical.get("coverage"), dict) else None,
            "source_snapshot_sha256": source_snapshot.get("source_snapshot_sha256"),
            "missing_information_count": len(_rows(historical.get("missing_information"))),
            "conflict_count": len(_rows(historical.get("conflicts"))),
            "unclassified_record_count": len(unclassified),
            "dimensions_with_supported_records": sum(
                1 for item in dimensions.values() if item.get("status") == "available"
            ),
            "dimensions_with_unknown_state": sum(
                1 for item in dimensions.values() if item.get("status") == "unknown"
            ),
            "baseline_status": baseline_understanding.get("status", "unknown"),
            "trajectory_projection": trajectory_projection_quality,
            "behavioural_history_truncated": behavioural_history_truncated,
            "behavioural_observation_count": behavioural_coverage.get("source_observation_count"),
            "personhood_record_count": personhood_record_count,
            "eligible_behaviour_observation_count": behavioural_coverage.get("eligible_behaviour_observation_count"),
            "limitations": [
                str(item)[:400] for item in (
                    historical.get("limitations") or []
                )[:8]
            ] + [
                str(item)[:400] for item in (
                    baseline_understanding.get("limitations") or []
                )[:6]
            ],
        },
        "interpretation_boundary": (
            "This is a derived, read-only understanding of the retrieved Living Care Record. "
            "It does not replace the LCR, diagnose conditions, establish causation, or convert "
            "missing information into evidence that nothing changed."
        ),
    }
