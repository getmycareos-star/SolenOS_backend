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

    sources = context.get("sources")
    if not isinstance(sources, dict):
        raise ValueError("retrieval context must contain a sources object")

    ranked: list[tuple[tuple[str, str], dict[str, Any]]] = []
    observed: set[tuple[str, str]] = set()
    for source_name, source in sources.items():
        if not isinstance(source, dict):
            continue
        items = source.get("items") or []
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            key = _record_key(source_name, item["id"])
            if key in observed:
                continue
            observed.add(key)
            ranked.append((key, item))

    top = ranked[:k]
    top_keys = [key for key, _ in top]
    top_relevant = [expected[key] for key in top_keys if key in expected]
    relevant_total = len(expected)
    precision = len(top_relevant) / k
    recall = len(top_relevant) / relevant_total if relevant_total else 1.0
    first_rank = next((index + 1 for index, key in enumerate(top_keys) if key in expected), None)
    reciprocal_rank = 1.0 / first_rank if first_rank else 0.0
    ideal = sorted(expected.values(), reverse=True)[:k]
    actual_grades = [expected.get(key, 0) for key in top_keys]
    ideal_dcg = _dcg(ideal)
    ndcg = _dcg(actual_grades) / ideal_dcg if ideal_dcg else 1.0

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
        if item is not None and str(item.get("information_status") or "").casefold() in _CURRENT_STATES:
            current_leaks.append({"source": key[0], "id": key[1]})

    minimums = case.get("minimums") or {}
    if not isinstance(minimums, dict):
        raise ValueError("minimums must be an object")
    metrics = {
        "precision_at_k": precision,
        "recall_at_k": recall,
        "reciprocal_rank": reciprocal_rank,
        "ndcg_at_k": ndcg,
    }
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
        "expected_relevant_count": relevant_total,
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
