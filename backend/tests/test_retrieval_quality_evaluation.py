"""Unit tests for deterministic retrieval-quality evaluation."""
import pytest

from app.services.retrieval_quality_evaluation import (
    evaluate_retrieval_case,
    summarize_retrieval_benchmark,
)


def test_retrieval_metrics_score_actual_ranked_projection_and_complete_sources():
    case = {
        "case_id": "synthetic-medication-history",
        "expected_relevant": [
            {"source": "care_events", "id": "event-1", "relevance": 3},
            {"source": "documents", "id": "document-1", "relevance": 2},
        ],
        "required_sources": ["care_events", "documents"],
        "minimums": {"recall_at_k": 1.0, "reciprocal_rank": 1.0, "ndcg_at_k": 0.9},
    }
    context = {
        "sources": {
            "care_events": {
                "status": "available",
                "candidate_scan_complete": True,
                "items": [{"id": "event-1", "information_status": "current"}],
            },
            "documents": {
                "status": "available",
                "candidate_scan_complete": True,
                "items": [{"id": "document-1", "information_status": "historical"}],
            },
        }
    }
    result = evaluate_retrieval_case(case, context, k=1)
    assert result["passed"] is True
    assert result["metrics"]["precision_at_k"] == 1.0
    assert result["metrics"]["recall_at_k"] == 1.0
    assert result["metrics"]["reciprocal_rank"] == 1.0


def test_retrieval_benchmark_fails_closed_on_missing_source_scan_and_currentness_leak():
    case = {
        "case_id": "synthetic-correction-history",
        "expected_relevant": [{"source": "assertions", "id": "claim-1", "relevance": 3}],
        "required_sources": ["assertions", "corrections"],
        "must_not_be_current": [{"source": "assertions", "id": "claim-1"}],
    }
    context = {
        "sources": {
            "assertions": {
                "status": "partial",
                "candidate_scan_complete": False,
                "items": [{"id": "claim-1", "information_status": "current"}],
            },
            "corrections": {"status": "failed", "items": []},
        }
    }
    result = evaluate_retrieval_case(case, context)
    assert result["passed"] is False
    assert "required_source_scan_incomplete" in result["failures"]
    assert "superseded_or_blocked_record_presented_as_current" in result["failures"]
    assert result["required_source_gaps"] == ["assertions", "corrections"]


def test_retrieval_benchmark_checks_dependency_currentness_not_only_display_status():
    case = {
        "expected_relevant": [{"source": "assertions", "id": "derived-claim", "relevance": 2}],
        "must_not_be_current": [{"source": "assertions", "id": "derived-claim"}],
    }
    context = {
        "sources": {
            "assertions": {
                "status": "available",
                "candidate_scan_complete": True,
                "items": [{
                    "id": "derived-claim",
                    "information_status": "historical",
                    "dependency_currentness": "current",
                }],
            }
        }
    }
    result = evaluate_retrieval_case(case, context)
    assert result["passed"] is False
    assert result["currentness_leaks"] == [{"source": "assertions", "id": "derived-claim"}]


def test_retrieval_metrics_use_graded_relevance_and_penalize_bad_ranking():
    case = {
        "expected_relevant": [
            {"source": "care_events", "id": "high", "relevance": 3},
            {"source": "documents", "id": "medium", "relevance": 1},
        ],
        "minimums": {"ndcg_at_k": 0.8},
    }
    context = {
        "sources": {
            "care_events": {"status": "available", "candidate_scan_complete": True, "items": [{"id": "noise"}]},
            "documents": {"status": "available", "candidate_scan_complete": True, "items": [{"id": "medium"}, {"id": "high"}]},
        }
    }
    result = evaluate_retrieval_case(case, context, k=3)
    assert result["metrics"]["ndcg_at_k"] < 0.8
    assert "below_minimum:ndcg_at_k" in result["failures"]


def test_retrieval_benchmark_rejects_malformed_cases_and_invalid_metrics():
    with pytest.raises(ValueError):
        evaluate_retrieval_case({"expected_relevant": [{"source": "x", "id": "y", "relevance": 9}]}, {"sources": {}})
    with pytest.raises(ValueError):
        evaluate_retrieval_case({}, {"sources": {}}, k=0)
    with pytest.raises(ValueError, match="at least one judgment"):
        evaluate_retrieval_case({"expected_relevant": []}, {"sources": {}})
    with pytest.raises(ValueError):
        summarize_retrieval_benchmark([])
    with pytest.raises(ValueError):
        summarize_retrieval_benchmark([{"passed": True, "metrics": {"precision_at_k": float("nan")}}])


def test_benchmark_summary_reports_macro_metrics_and_case_failure_rate():
    results = [
        {"passed": True, "metrics": {"precision_at_k": 1, "recall_at_k": 1, "reciprocal_rank": 1, "ndcg_at_k": 1}},
        {"passed": False, "metrics": {"precision_at_k": 0.5, "recall_at_k": 0.5, "reciprocal_rank": 0.5, "ndcg_at_k": 0.5}},
    ]
    summary = summarize_retrieval_benchmark(results)
    assert summary["case_count"] == 2
    assert summary["passed_case_count"] == 1
    assert summary["failed_case_count"] == 1
    assert summary["pass_rate"] == 0.5
    assert summary["macro_metrics"]["ndcg_at_k"] == 0.75
