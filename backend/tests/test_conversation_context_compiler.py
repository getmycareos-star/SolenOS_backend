from __future__ import annotations

import pytest

from app.services.conversation_context_compiler import compile_conversation_context


def test_context_compiler_preserves_whole_lines_and_hard_budget():
    lines = [
        "Care event source: caregiver report; event date unknown; reported by caregiver A. " + ("detail " * 35),
        "Evidence source: document extraction; page 2; not independently verified. " + ("detail " * 35),
        "Historical record: superseded; do not treat as current. " + ("detail " * 35),
    ]
    result = compile_conversation_context(
        caregiver_message="What is known?",
        retrieval_coverage={
            "retrieval_completeness": "partial",
            "answer_restriction": "authorized_history_only",
            "context_truncated": False,
            "missing_required_sources": ["appointments"],
            "failed_sources": ["documents"],
            "source_limits": [{"source_type": "documents", "interpretation_limit": "source history is incomplete"}],
        },
        evidence_lines=lines,
        max_chars=1100,
    )
    assert len(result.rendered_text) <= 1100
    assert "retrieval_completeness" in result.rendered_text
    assert "failed_sources" in result.rendered_text
    assert "source history is incomplete" in result.rendered_text
    assert result.manifest["selected_line_count"] >= 1
    assert result.manifest["context_truncated"] is True
    assert all(len(value) == 64 for value in result.manifest["selected_line_sha256"])


def test_context_compiler_never_splits_an_evidence_line():
    line = "SOURCE-LINE-" + ("x" * 1800)
    result = compile_conversation_context(
        caregiver_message="Question",
        retrieval_coverage={"retrieval_completeness": "complete"},
        evidence_lines=[line],
        max_chars=700,
    )
    assert line not in result.rendered_text
    assert result.manifest["selected_line_count"] == 0
    assert result.manifest["omitted_line_count"] == 1
    assert result.manifest["context_truncated"] is True


def test_context_compiler_rejects_too_small_budget():
    with pytest.raises(ValueError):
        compile_conversation_context(
            caregiver_message="Question",
            retrieval_coverage={},
            evidence_lines=[],
            max_chars=100,
        )


def test_context_compiler_preserves_missing_not_negative_semantics():
    result = compile_conversation_context(
        caregiver_message="Was there an appointment?",
        retrieval_coverage={
            "retrieval_completeness": "partial",
            "missing_required_sources": ["appointments"],
        },
        evidence_lines=[],
        max_chars=1200,
    )
    assert "appointments" in result.rendered_text
    assert "No matching authorized care-record context was retrieved." in result.rendered_text
    assert result.manifest["retrieval_completeness"] == "partial"


def test_context_compiler_reserves_both_notices_when_prior_context_was_truncated():
    result = compile_conversation_context(
        caregiver_message="Question",
        retrieval_coverage={
            "retrieval_completeness": "partial",
            "context_truncated": True,
        },
        evidence_lines=[],
        max_chars=700,
    )
    assert len(result.rendered_text) <= 700
    assert "No matching authorized care-record context was retrieved." in result.rendered_text
    assert "Some candidate context was omitted" in result.rendered_text
    assert result.manifest["context_truncated"] is True

def test_context_compiler_preserves_cross_session_dialogue_coverage():
    dialogue_coverage = {
        "status": "available",
        "candidate_count": 120,
        "retrieved_count": 24,
        "candidate_scan_complete": True,
        "has_more": True,
        "selected_for_answer": 9,
        "selection_truncated": True,
        "context_budget_excluded": True,
        "limit": 24,
        "interpretation_limit": "Caregiver dialogue is contextual memory only, not care evidence.",
    }
    result = compile_conversation_context(
        caregiver_message="What have I told you about her sleep?",
        retrieval_coverage={
            "retrieval_completeness": "complete_for_retrieval_scope",
            "conversation_history": dialogue_coverage,
        },
        evidence_lines=["Historical caregiver message (conversation context only): sleep changed."],
        max_chars=1800,
    )

    assert "conversation_history" in result.rendered_text
    assert "selected_for_answer" in result.rendered_text
    assert result.manifest["conversation_history"] == dialogue_coverage

def test_context_compiler_skips_oversized_candidate_and_keeps_later_fitting_evidence():
    oversized = "EARLY-LARGE-CANDIDATE-" + ("detail " * 75)
    later_one = "LATER-SOURCE-A: caregiver-reported sleep change."
    later_two = "LATER-SOURCE-B: event date remains unknown."
    result = compile_conversation_context(
        caregiver_message="What changed?",
        retrieval_coverage={"retrieval_completeness": "partial"},
        evidence_lines=[oversized, later_one, later_two],
        max_chars=1100,
    )

    assert len(result.rendered_text) <= 1100
    assert oversized not in result.rendered_text
    assert later_one in result.rendered_text
    assert later_two in result.rendered_text
    assert result.manifest["selected_line_indices"] == [1, 2]
    assert result.manifest["omitted_line_indices"] == [0]
    assert result.manifest["selected_line_count"] == 2
    assert result.manifest["omitted_line_count"] == 1
    assert result.rendered_text.index(later_one) < result.rendered_text.index(later_two)

def test_context_compiler_distinguishes_retrieved_but_omitted_from_no_matches():
    result = compile_conversation_context(
        caregiver_message="What changed?",
        retrieval_coverage={"retrieval_completeness": "complete"},
        evidence_lines=["OVERSIZED-" + ("detail " * 500)],
        max_chars=900,
    )
    assert "Matching authorized care context was retrieved" in result.rendered_text
    assert "No matching authorized care-record context was retrieved." not in result.rendered_text
    assert result.manifest["all_candidates_omitted"] is True
    assert result.manifest["no_candidate_context"] is False


def test_context_compiler_marks_empty_candidate_set_separately():
    result = compile_conversation_context(
        caregiver_message="Was there an appointment?",
        retrieval_coverage={"retrieval_completeness": "complete"},
        evidence_lines=[],
        max_chars=900,
    )
    assert "No matching authorized care-record context was retrieved." in result.rendered_text
    assert result.manifest["no_candidate_context"] is True
    assert result.manifest["all_candidates_omitted"] is False

def test_context_compiler_bounds_extremely_long_question_and_preserves_coverage_state():
    result = compile_conversation_context(
        caregiver_message="What changed? " * 5000,
        retrieval_coverage={
            "retrieval_completeness": "partial",
            "missing_required_sources": ["appointments", "documents"],
            "failed_sources": ["documents"],
        },
        evidence_lines=["Caregiver-reported sleep change; event date unknown."],
        max_chars=900,
    )
    assert len(result.rendered_text) <= 900
    assert result.manifest["caregiver_question_truncated"] is True
    assert result.manifest["caregiver_question_original_chars"] > 900
    assert "retrieval_completeness" in result.rendered_text
    assert "partial" in result.rendered_text


def test_context_compiler_minimum_budget_keeps_truthful_omission_notice():
    result = compile_conversation_context(
        caregiver_message="Question",
        retrieval_coverage={"retrieval_completeness": "partial", "context_truncated": True},
        evidence_lines=["OVERSIZED-" + ("x" * 5000)],
        max_chars=512,
    )
    assert len(result.rendered_text) <= 512
    assert "Matching authorized care context was retrieved" in result.rendered_text
    assert "Some candidate context was omitted" in result.rendered_text
    assert result.manifest["all_candidates_omitted"] is True



def test_context_compiler_keeps_dialogue_archive_coverage_when_receipt_is_compacted():
    dialogue_coverage = {
        "status": "available",
        "candidate_count": 1200,
        "retrieved_count": 96,
        "candidate_scan_complete": True,
        "has_more": True,
        "selected_for_context_assembly": 12,
        "archive_coverage": {
            "complete": False,
            "has_more": True,
            "pages_fetched": 20,
            "page_limit_reached": True,
        },
    }
    result = compile_conversation_context(
        caregiver_message="What have I told you?",
        retrieval_coverage={
            "retrieval_completeness": "partial_or_unknown",
            "answer_restriction": "authorized_history_only",
            "missing_required_sources": [f"missing-{index}" for index in range(30)],
            "failed_sources": [f"failed-{index}" for index in range(30)],
            "source_limits": [{"source_type": f"source-{index}", "status": "partial"} for index in range(40)],
            "sources": {f"source-{index}": {"status": "partial", "has_more": True} for index in range(40)},
            "conversation_history": dialogue_coverage,
        },
        evidence_lines=["A source-backed historical care record."],
        max_chars=900,
    )

    assert len(result.rendered_text) <= 900
    assert "conversation_history" in result.rendered_text
    assert "archive_page_limit_reached" in result.rendered_text
    assert "archive_has_more" in result.rendered_text

def test_context_compiler_minimum_budget_handles_oversized_question_and_candidate_together():
    result = compile_conversation_context(
        caregiver_message="Please explain what happened. " * 2000,
        retrieval_coverage={
            "retrieval_completeness": "partial",
            "missing_required_sources": ["appointments"],
            "failed_sources": ["documents"],
            "conversation_history": {"status": "partial", "candidate_count": 1000},
        },
        evidence_lines=["OVERSIZED-" + ("evidence " * 500)],
        max_chars=512,
    )
    assert len(result.rendered_text) <= 512
    assert result.manifest["caregiver_question_truncated"] is True
    assert result.manifest["all_candidates_omitted"] is True
    assert "Matching authorized care context was retrieved" in result.rendered_text
    assert "partial" in result.rendered_text
