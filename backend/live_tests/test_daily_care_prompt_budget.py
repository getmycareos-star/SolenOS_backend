import os

import pytest

DATABASE_URL = os.getenv("DATABASE_URL") or os.getenv("TEST_DATABASE_URL") or ""
if not DATABASE_URL.startswith(("postgresql://", "postgresql+psycopg://", "postgresql+psycopg2://")):
    pytest.skip("Daily Care prompt-budget tests require PostgreSQL configuration", allow_module_level=True)

import json

import pytest
from fastapi import HTTPException

from app.api.daily_care_intelligence import (
    DAILY_CARE_MAX_OUTPUT_TOKENS,
    DAILY_CARE_PROMPT_CONTEXT_BUDGET_CHARS,
    _daily_care_lcr_context_summary,
    _daily_care_no_records_response,
    _daily_care_has_dependency_review_barrier,
    _fit_daily_care_prompt_context,
)


def test_daily_care_prompt_context_preserves_source_identity_and_marks_truncation():
    records = [
        {
            "source_type": "care_event",
            "source_id": f"event-{index}",
            "occurred_at": f"2026-11-{20-index:02d}T09:00:00Z",
            "field": "sleep_observation",
            "asserted_value": f"Caregiver report {index}",
            "epistemic_state": "reported",
            "assertion_status": "reported",
            "source_text": ("Caregiver source wording. " * 90) + str(index),
        }
        for index in range(10)
    ]
    lcr_context = {
        "schema_status": "partial",
        "retrieval_completeness": "partial",
        "answer_restriction": "bounded_history",
        "missing_required_sources": ["documents"],
        "failed_sources": [],
        "failed_optional_sources": ["appointments"],
        "sources": {
            "care_events": {"status": "complete", "count": 10, "has_more": True},
            "documents": {"status": "unavailable", "count": 0, "has_more": False, "error_code": "source_unavailable"},
        },
        "rows": [{"raw_text": "This large source row must not be copied into the model summary."}],
    }

    prompt, selected, omitted, truncated = _fit_daily_care_prompt_context(
        "What changed in sleep?",
        records,
        lcr_context,
        True,
        matching_records_in_database=10,
    )

    assert len(json.dumps(prompt, ensure_ascii=False)) <= DAILY_CARE_PROMPT_CONTEXT_BUDGET_CHARS
    assert selected
    assert selected[0]["source_id"] == "event-0"
    assert selected[0]["occurred_at"].startswith("2026-11-20")
    assert selected[0]["epistemic_state"] == "reported"
    assert selected[0]["source_excerpt_truncated"] is True
    assert omitted == 10 - len(selected)
    assert truncated is True
    assert prompt["retrieval_metadata"]["matching_records_in_database"] == 10
    assert prompt["retrieval_metadata"]["records_omitted_from_model"] == omitted
    assert prompt["retrieval_metadata"]["selection_truncated"] is True
    assert prompt["retrieval_metadata"]["source_text_truncated"] is True
    assert prompt["retrieval_metadata"]["lcr_context"]["missing_required_sources"] == ["documents"]
    assert "rows" not in prompt["retrieval_metadata"]["lcr_context"]


def test_daily_care_lcr_summary_keeps_coverage_not_full_source_rows():
    summary = _daily_care_lcr_context_summary({
        "schema_status": "partial",
        "retrieval_completeness": "partial",
        "answer_restriction": "partial_history_only",
        "failed_sources": ["documents"],
        "sources": {
            "care_events": {"status": "complete", "count": 4, "has_more": True, "records": [{"text": "private body"}]},
        },
        "records": [{"text": "must not enter model metadata"}],
    })

    assert summary["schema_status"] == "partial"
    assert summary["sources"]["care_events"] == {
        "status": "complete",
        "count": 4,
        "has_more": True,
    }
    assert "records" not in summary
    assert "private body" not in json.dumps(summary)



def test_daily_care_empty_result_does_not_claim_no_matching_information_when_review_is_blocked():
    response = _daily_care_no_records_response({
        "records": [],
        "counts": {"events": 0},
        "lcr_context": {
            "schema_status": "complete",
            "sources": {
                "baselines": {
                    "status": "empty",
                    "count": 0,
                    "dependency_review": {
                        "status": "review_required",
                        "withheld_record_count": 2,
                        "person_wide_barrier": True,
                        "checked": True,
                    },
                },
            },
        },
    })
    assert response["status"] == "review_required"
    assert response["review_required"] is True
    assert "does not mean the information is absent" in response["answer"]
    assert "No matching records were found" not in response["answer"]
    assert response["history_scope"]["events"] == 0

    unavailable_response = _daily_care_no_records_response({
        "counts": {},
        "lcr_context": {
            "schema_status": "complete",
            "sources": {
                "documents": {
                    "status": "unavailable_dependency_review",
                    "interpretation_limit": "Currentness could not be checked.",
                },
            },
        },
    })
    assert unavailable_response["status"] == "review_required"
    assert "currentness could not be checked" in unavailable_response["answer"].lower()




def test_daily_care_prompt_prioritizes_correction_barriers_within_bounded_source_summary():
    sources = {
        f"optional_{index}": {
            "status": "partial",
            "count": 0,
            "has_more": False,
            "interpretation_limit": "Optional source history is incomplete.",
        }
        for index in range(12)
    }
    sources["baselines"] = {
        "status": "empty",
        "count": 0,
        "has_more": False,
        "dependency_review": {
            "status": "review_required",
            "withheld_record_count": 3,
            "person_wide_barrier": True,
            "checked": True,
        },
    }

    summary = _daily_care_lcr_context_summary({"schema_status": "complete", "sources": sources})
    assert "baselines" in summary["sources"]
    assert summary["sources"]["baselines"]["dependency_review"]["status"] == "review_required"
    assert _daily_care_has_dependency_review_barrier({"sources": sources}) is True
    assert _daily_care_has_dependency_review_barrier({"sources": {"baselines": {"status": "empty"}}}) is False


def test_daily_care_prompt_treats_unavailable_review_as_a_currentness_barrier():
    context = {
        "sources": {
            "documents": {
                "status": "unavailable_dependency_review",
                "count": 0,
                "has_more": False,
            },
        },
    }
    assert _daily_care_has_dependency_review_barrier(context) is True



def test_daily_care_prompt_preserves_correction_withheld_source_metadata():
    context = {
        "schema_status": "complete",
        "retrieval_completeness": "complete",
        "answer_restriction": "correction_review_pending",
        "missing_required_sources": [],
        "failed_sources": [],
        "failed_optional_sources": [],
        "sources": {
            "baselines": {
                "status": "empty",
                "count": 0,
                "has_more": False,
                "dependency_review": {
                    "status": "review_required",
                    "withheld_record_count": 2,
                    "person_wide_barrier": True,
                    "checked": True,
                },
            },
        },
    }
    summary = _daily_care_lcr_context_summary(context)
    assert summary["sources"]["baselines"]["dependency_review"] == {
        "status": "review_required",
        "withheld_record_count": 2,
        "person_wide_barrier": True,
    }

    prompt, selected, omitted, truncated = _fit_daily_care_prompt_context(
        "What do we know about mobility?",
        [{"source_type": "care_event", "source_id": "event-current", "text": "One caregiver report."}],
        context,
        False,
        matching_records_in_database=1,
    )
    baseline_coverage = prompt["retrieval_metadata"]["lcr_context"]["sources"]["baselines"]
    assert baseline_coverage["dependency_review"]["status"] == "review_required"
    assert baseline_coverage["dependency_review"]["withheld_record_count"] == 2
    assert selected[0]["source_id"] == "event-current"
    assert omitted == 0
    assert truncated is False




def test_daily_care_prompt_discloses_unavailable_correction_review_ledger():
    context = {
        "schema_status": "partial",
        "retrieval_completeness": "partial",
        "sources": {
            "baselines": {
                "status": "unavailable_dependency_review",
                "count": 0,
                "has_more": False,
                "interpretation_limit": "Correction review could not be checked.",
            },
        },
    }

    summary = _daily_care_lcr_context_summary(context)
    assert summary["sources"]["baselines"]["dependency_review"] == {
        "status": "unavailable",
        "withheld_record_count": None,
        "person_wide_barrier": False,
        "checked": False,
    }

    prompt, _selected, _omitted, _truncated = _fit_daily_care_prompt_context(
        "What do we know about mobility?",
        [],
        context,
        False,
        matching_records_in_database=0,
    )
    baseline_coverage = prompt["retrieval_metadata"]["lcr_context"]["sources"]["baselines"]
    assert baseline_coverage["dependency_review"]["status"] == "unavailable"
    assert baseline_coverage["dependency_review"]["checked"] is False




def test_daily_care_prompt_discloses_incomplete_source_lineage_without_claiming_independence():
    context = {
        "schema_status": "complete",
        "retrieval_completeness": "complete",
        "sources": {},
        "evidence_lineage": {
            "status": "partial",
            "review_required": True,
            "scope_truncated": True,
            "duplicate_candidates": [{"status": "exact_content_duplicate_candidate"}],
            "interpretation_limit": "Some evidence references could not be checked; missing links do not prove independence.",
        },
    }

    summary = _daily_care_lcr_context_summary(context)

    assert summary["evidence_lineage"]["status"] == "partial"
    assert summary["evidence_lineage"]["review_required"] is True
    assert summary["evidence_lineage"]["scope_truncated"] is True
    assert summary["evidence_lineage"]["duplicate_candidate_count"] == 1
    assert "missing links do not prove independence" in summary["evidence_lineage"]["interpretation_limit"]



def test_daily_care_prompt_bounds_pathological_lcr_metadata_without_dropping_evidence():
    record = {
        "source_type": "care_event",
        "source_id": "event-retained",
        "occurred_at": "2026-11-29T09:00:00Z",
        "title": "Breakfast intake",
        "text": "Caregiver reported that breakfast was partly eaten.",
    }
    oversized_context = {
        "schema_status": "partial",
        "retrieval_completeness": "partial",
        "answer_restriction": "partial history " * 500,
        "missing_required_sources": ["documents " * 100] * 20,
        "failed_sources": ["appointments " * 100] * 20,
        "failed_optional_sources": ["notifications " * 100] * 20,
        "sources": {
            f"source_{index}": {
                "status": "unsearchable",
                "count": 0,
                "has_more": True,
                "error_code": "source_unavailable " * 100,
                "interpretation_limit": "Source history is incomplete. " * 100,
            }
            for index in range(20)
        },
    }

    prompt, selected, omitted, truncated = _fit_daily_care_prompt_context(
        "What was recorded about breakfast?",
        [record],
        oversized_context,
        False,
        matching_records_in_database=1,
    )

    summary = prompt["retrieval_metadata"]["lcr_context"]
    assert len(json.dumps(summary, ensure_ascii=False)) <= 1200
    assert len(json.dumps(prompt, ensure_ascii=False)) <= DAILY_CARE_PROMPT_CONTEXT_BUDGET_CHARS
    assert selected[0]["source_id"] == "event-retained"
    assert omitted == 0
    assert truncated is True
    assert summary["schema_status"] == "partial"
    assert summary["retrieval_completeness"] == "partial"


def test_daily_care_rejects_oversized_question_instead_of_silently_truncating():
    with pytest.raises(HTTPException) as error:
        _fit_daily_care_prompt_context(
            "question " * 200,
            [{"source_type": "care_event", "source_id": "event-1"}],
            {},
            False,
        )

    assert error.value.status_code == 413
    assert error.value.detail["code"] == "daily_care_question_context_budget_exceeded"



def test_daily_care_real_system_and_evidence_fit_qwen_context():
    from types import SimpleNamespace

    from app.api.daily_care_intelligence import _daily_care_system_prompt
    from app.services.qwen_gateway import _estimate_prompt_tokens
    from app.services.qwen_specialized_prompts import apply_specialized_intelligence
    from app.services.qwen_system_prompt import apply_solenos_system_contract

    messages = [
        {
            "role": "system",
            "content": _daily_care_system_prompt(
                SimpleNamespace(target_words=90, max_words=130)
            ),
        },
        {
            "role": "user",
            "content": json.dumps({
                "question": "What changed?",
                "retrieved_history": "x" * DAILY_CARE_PROMPT_CONTEXT_BUDGET_CHARS,
                "retrieval_metadata": {"selection_truncated": True},
            }),
        },
    ]
    final = apply_solenos_system_contract(apply_specialized_intelligence(messages))
    estimate = _estimate_prompt_tokens(final)
    input_budget = 4096 - DAILY_CARE_MAX_OUTPUT_TOKENS - 128
    assert estimate < input_budget, {
        "estimated_prompt_tokens": estimate,
        "input_budget": input_budget,
    }

def test_daily_care_output_ceiling_preserves_room_for_retrieved_evidence():
    assert DAILY_CARE_MAX_OUTPUT_TOKENS == 256
    assert DAILY_CARE_PROMPT_CONTEXT_BUDGET_CHARS == 1800
