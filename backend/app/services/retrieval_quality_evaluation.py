"""Deterministic, privacy-minimizing evaluation of persisted LCR retrieval results.

This module evaluates an already executed retrieval projection. It never writes care
records, stores caregiver query text, or treats retrieval metrics as clinical truth.
Golden cases should use synthetic identifiers and source-family labels.
"""
from __future__ import annotations

import math
from typing import Any, Iterable

_COMPLETE_SOURCE_STATES = {"available", "empty"}
_CURRENT_STATES = {"current", "current_verified", "verified_current"}


def _valid_relevance(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > 3:
        raise ValueError("relevance must be an integer from 1 to 3")
    return value


def _record_key(source: str, record_id: str) -> tuple[str, str]:
    source = str(source or "").strip()
    record_id = str(record_id or "").strip()
    if not source or not record_id:
        raise ValueError("expected records require non-empty source and id")
    return source, record_id


def _dcg(relevances: Iterable[int]) -> float:
    return sum((2 ** value - 1) / math.log2(index + 2) for index, value in enumerate(relevances))


def evaluate_retrieval_case(
    case: dict[str, Any],
    context: dict[str, Any],
    *,
    k: int = 10,
) -> dict[str, Any]:
    """Score one golden query against an actual build_lcr_context projection.

    case keys:
      expected_relevant: [{source, id, relevance}] (graded relevance 1..3)
      required_sources: [source family]
      must_not_be_current: [{source, id}]
      minimums: optional {precision_at_k, recall_at_k, reciprocal_rank, ndcg_at_k}
      require_complete_scan: bool (defaults true)

    Only aggregate metrics and synthetic case identifiers should be persisted by
    callers. No query text or care payload is returned.
    """
    if not isinstance(case, dict) or not isinstance(context, dict):
        raise ValueError("case and context must be objects")
    if isinstance(k, bool) or not isinstance(k, int) or k < 1 or k > 200:
        raise ValueError("k must be an integer from 1 to 200")

    expected_rows = case.get("expected_relevant") or []
    if not isinstance(expected_rows, list):
        raise ValueError("expected_relevant must be a list")
    expected: dict[tuple[str, str], int] = {}
    for row in expected_rows:
        if not isinstance(row, dict):
            raise ValueError("expected_relevant entries must be objects")
        key = _record_key(row.get("source"), row.get("id"))
        if key in expected:
            raise ValueError("expected_relevant contains duplicate source/id pairs")
        expected[key] = _valid_relevance(row.get("relevance", 1))

    if not expected:
        raise ValueError("expected_relevant must contain at least one judgment")

    sources = context.get("sources")
    if not isinstance(sources, dict):
        raise ValueError("retrieval context must contain a sources object")

    ranked_by_source: dict[str, list[dict[str, Any]]] = {}
    observed: set[tuple[str, str]] = set()
    for source_name, source in sources.items():
        if not isinstance(source, dict):
            continue
        items = source.get("items") or []
        if not isinstance(items, list):
            continue
        ranked_items = []
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            key = _record_key(source_name, item["id"])
            if key in observed:
                continue
            observed.add(key)
            ranked_items.append(item)
        ranked_by_source[str(source_name)] = ranked_items

    # build_lcr_context ranks within each source family; it does not define a
    # cross-source global ranking. Score each expected source independently,
    # then macro-average so a large source family cannot dominate the result.
    expected_sources = sorted({source for source, _ in expected})
    per_source = []
    for source_name in expected_sources:
        source_expected = {
            record_id: grade for (name, record_id), grade in expected.items()
            if name == source_name
        }
        top_items = ranked_by_source.get(source_name, [])[:k]
        top_ids = [str(item.get("id")) for item in top_items]
        relevant_grades = [source_expected[item_id] for item_id in top_ids if item_id in source_expected]
        relevant_total = len(source_expected)
        precision = len(relevant_grades) / k
        recall = len(relevant_grades) / relevant_total if relevant_total else 1.0
        first_rank = next((index + 1 for index, item_id in enumerate(top_ids) if item_id in source_expected), None)
        reciprocal_rank = 1.0 / first_rank if first_rank else 0.0
        ideal = sorted(source_expected.values(), reverse=True)[:k]
        actual_grades = [source_expected.get(item_id, 0) for item_id in top_ids]
        ideal_dcg = _dcg(ideal)
        ndcg = _dcg(actual_grades) / ideal_dcg if ideal_dcg else 1.0
        per_source.append({
            "source": source_name,
            "precision_at_k": precision,
            "recall_at_k": recall,
            "reciprocal_rank": reciprocal_rank,
            "ndcg_at_k": ndcg,
        })

    def macro(metric: str) -> float:
        return sum(row[metric] for row in per_source) / len(per_source) if per_source else 1.0

    metrics = {
        "precision_at_k": macro("precision_at_k"),
        "recall_at_k": macro("recall_at_k"),
        "reciprocal_rank": macro("reciprocal_rank"),
        "ndcg_at_k": macro("ndcg_at_k"),
    }
    ranked = [
        (key, item)
        for source_name, items in ranked_by_source.items()
        for item in items
        for key in [(_record_key(source_name, item["id"]))]
    ]

    required_sources = case.get("required_sources") or []
    if not isinstance(required_sources, list):
        raise ValueError("required_sources must be a list")
    source_gaps = []
    for source_name in required_sources:
        source = sources.get(source_name)
        if not isinstance(source, dict):
            source_gaps.append(str(source_name))
            continue
        state = str(source.get("status") or "").casefold()
        scan_complete = source.get("candidate_scan_complete") is True
        if state not in _COMPLETE_SOURCE_STATES or not scan_complete:
            source_gaps.append(str(source_name))

    current_leaks = []
    for row in case.get("must_not_be_current") or []:
        if not isinstance(row, dict):
            raise ValueError("must_not_be_current entries must be objects")
        key = _record_key(row.get("source"), row.get("id"))
        item = next((item for found, item in ranked if found == key), None)
        if item is not None and (
            str(item.get("information_status") or "").casefold() in _CURRENT_STATES
            or str(item.get("dependency_currentness") or "").casefold() in _CURRENT_STATES
        ):
            current_leaks.append({"source": key[0], "id": key[1]})

    minimums = case.get("minimums") or {}
    if not isinstance(minimums, dict):
        raise ValueError("minimums must be an object")
    failures = []
    for metric, threshold in minimums.items():
        if metric not in metrics or isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
            failures.append(f"invalid_minimum:{metric}")
        elif not math.isfinite(float(threshold)) or threshold < 0 or threshold > 1:
            failures.append(f"invalid_minimum:{metric}")
        elif metrics[metric] < float(threshold):
            failures.append(f"below_minimum:{metric}")
    if case.get("require_complete_scan", True) and source_gaps:
        failures.append("required_source_scan_incomplete")
    if current_leaks:
        failures.append("superseded_or_blocked_record_presented_as_current")

    return {
        "case_id": str(case.get("case_id") or "unnamed"),
        "k": k,
        "metrics": metrics,
        "per_source_metrics": per_source,
        "expected_relevant_count": len(expected),
        "retrieved_count": len(ranked),
        "required_source_gaps": sorted(set(source_gaps)),
        "currentness_leaks": current_leaks,
        "passed": not failures,
        "failures": sorted(set(failures)),
    }


def summarize_retrieval_benchmark(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Return macro averages and fail-closed case counts for a benchmark batch."""
    if not isinstance(results, list) or not results:
        raise ValueError("benchmark results must be a non-empty list")
    metric_names = ("precision_at_k", "recall_at_k", "reciprocal_rank", "ndcg_at_k")
    values: dict[str, list[float]] = {name: [] for name in metric_names}
    passed = 0
    for result in results:
        if not isinstance(result, dict) or not isinstance(result.get("metrics"), dict):
            raise ValueError("each benchmark result must contain metrics")
        for name in metric_names:
            value = result["metrics"].get(name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise ValueError(f"benchmark result has invalid {name}")
            values[name].append(float(value))
        passed += result.get("passed") is True
    return {
        "case_count": len(results),
        "passed_case_count": passed,
        "failed_case_count": len(results) - passed,
        "pass_rate": passed / len(results),
        "macro_metrics": {name: sum(items) / len(items) for name, items in values.items()},
    }
