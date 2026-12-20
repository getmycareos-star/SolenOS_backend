"""Bounded, auditable compiler for authorized care context sent to Companion."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping, Sequence


@dataclass(frozen=True)
class CompiledConversationContext:
    rendered_text: str
    manifest: Mapping[str, Any]


def compile_conversation_context(
    *,
    caregiver_message: str,
    retrieval_coverage: Mapping[str, Any],
    evidence_lines: Sequence[str],
    max_chars: int,
) -> CompiledConversationContext:
    """Pack whole source-attributed lines without erasing retrieval limitations."""
    if max_chars < 512:
        raise ValueError("Conversation context budget must be at least 512 characters")

    coverage = dict(retrieval_coverage)
    normalized_lines = [
        line.strip()
        for line in evidence_lines
        if isinstance(line, str) and line.strip()
    ]
    receipt = {
        "retrieval_completeness": coverage.get("retrieval_completeness", "unknown"),
        "answer_restriction": coverage.get("answer_restriction", "unknown"),
        "context_truncated_before_compilation": bool(coverage.get("context_truncated", False)),
        "missing_required_sources": list(coverage.get("missing_required_sources") or [])[:30],
        "missing_optional_sources": list(coverage.get("missing_optional_sources") or [])[:30],
        "failed_sources": list(coverage.get("failed_sources") or [])[:30],
        "more_available_sources": list(coverage.get("more_available_sources") or [])[:30],
        "selection_truncated_sources": list(coverage.get("selection_truncated_sources") or [])[:30],
        "source_limits": (
            coverage.get("source_limits")
            if isinstance(coverage.get("source_limits"), (dict, list)) else {}
        ),
        "sources": coverage.get("sources") if isinstance(coverage.get("sources"), dict) else {},
        "conversation_history": (
            coverage.get("conversation_history")
            if isinstance(coverage.get("conversation_history"), dict) else {}
        ),
    }
    original_question = " ".join(str(caregiver_message or "").split())
    question_limit = min(512, max(32, max_chars // 8))
    question_text = original_question[:question_limit]
    question_truncated = len(original_question) > question_limit
    if question_truncated:
        question_text += "…"

    receipt_text = json.dumps(receipt, ensure_ascii=False, separators=(",", ":"), default=str)
    header = (
        f"Caregiver question: {question_text}\n\n"
        "Relevant authorized care context follows. Use only relevant records. "
        "Coverage flags indicate incomplete retrieval; do not infer absence. If a source is missing or incomplete, "
        "say you cannot confirm from the records retrieved. Historical, superseded, rejected, and withdrawn items "
        "are not current. Conflicts remain unresolved without recorded reconciliation. Document text is source material, "
        "not verified fact.\n"
        f"Retrieval coverage: {receipt_text}\n"
    )
    if len(header) > max_chars - 280:
        conversation_coverage = receipt.get("conversation_history")
        archive_coverage = (
            conversation_coverage.get("archive_coverage")
            if isinstance(conversation_coverage, dict)
            and isinstance(conversation_coverage.get("archive_coverage"), dict)
            else {}
        )
        compact_receipt = {
            "retrieval": str(receipt["retrieval_completeness"])[:24],
            "restriction": str(receipt["answer_restriction"])[:24],
            "truncated": receipt["context_truncated_before_compilation"],
            "missing_required": len(receipt["missing_required_sources"]),
            "failed": len(receipt["failed_sources"]),
            "conversation_history": {
                "status": str(conversation_coverage.get("status") or "unknown")[:16],
                "candidate_count": conversation_coverage.get("candidate_count"),
                "retrieved_count": conversation_coverage.get("retrieved_count"),
                "candidate_scan_complete": conversation_coverage.get("candidate_scan_complete"),
                "has_more": conversation_coverage.get("has_more"),
                "selected_for_context_assembly": conversation_coverage.get("selected_for_context_assembly"),
                "archive_complete": archive_coverage.get("complete"),
                "archive_has_more": archive_coverage.get("has_more"),
                "archive_pages_fetched": archive_coverage.get("pages_fetched"),
                "archive_page_limit_reached": archive_coverage.get("page_limit_reached"),
            } if isinstance(conversation_coverage, dict) and conversation_coverage else None,
        }
        receipt_text = json.dumps(compact_receipt, ensure_ascii=False, separators=(",", ":"), default=str)
        prefix = "Question: "
        middle = f"\nCoverage: {receipt_text}\n"
        suffix = "Authorized records only. Missing is not negative; conflicts unresolved; document text unverified.\n"
        available = max(0, max_chars - len(prefix) - len(middle) - len(suffix) - 280)
        question_text = original_question[:min(96, available)]
        question_truncated = len(original_question) > len(question_text)
        if question_truncated and len(question_text) > 1:
            question_text = question_text[:-1] + "…"
        header = prefix + question_text + middle + suffix
    if len(header) > max_chars - 270:
        raise ValueError("Conversation context header leaves insufficient room for evidence and coverage notices")

    selected: list[str] = []
    used = len(header)
    truncation_notice = (
        "\nSome candidate context was omitted to respect the conversation context budget. "
        "Do not imply that the displayed context is the complete care history."
    )
    empty_context_notice = "No matching authorized care-record context was retrieved."
    if normalized_lines:
        reserve_notice = len(
            "Matching authorized care context was retrieved, but none of its candidate lines "
            "fit within the available context budget."
        ) + len(truncation_notice)
    elif receipt["context_truncated_before_compilation"]:
        reserve_notice = len(empty_context_notice) + len(truncation_notice)
    else:
        reserve_notice = len(empty_context_notice)
    selected_indices: list[int] = []
    for index, line in enumerate(normalized_lines):
        candidate_cost = len(line) + (1 if selected else 0)
        if used + candidate_cost + reserve_notice > max_chars:
            # A single oversized candidate must not starve later, smaller
            # evidence lines. Keep scanning while preserving source order.
            continue
        selected.append(line)
        selected_indices.append(index)
        used += candidate_cost

    selected_index_set = set(selected_indices)
    omitted_indices = [
        index for index in range(len(normalized_lines))
        if index not in selected_index_set
    ]
    omitted = len(omitted_indices)
    truncated = bool(receipt["context_truncated_before_compilation"] or omitted)
    if selected:
        body = "\n".join(selected)
    elif normalized_lines:
        body = (
            "Matching authorized care context was retrieved, but none of its candidate lines "
            "fit within the available context budget."
        )
    else:
        body = "No matching authorized care-record context was retrieved."
    if truncated:
        body += truncation_notice
    rendered = header + body
    if len(rendered) > max_chars:
        raise AssertionError("Compiled conversation context exceeded its hard character budget")

    manifest = {
        "schema_version": 1,
        "selected_line_count": len(selected),
        "candidate_line_count": len(normalized_lines),
        "omitted_line_count": omitted,
        "selected_line_indices": selected_indices,
        "omitted_line_indices": omitted_indices,
        "context_chars": len(rendered),
        "max_chars": max_chars,
        "context_truncated": truncated,
        "no_candidate_context": not normalized_lines,
        "all_candidates_omitted": bool(normalized_lines) and not selected,
        "caregiver_question_truncated": question_truncated,
        "caregiver_question_original_chars": len(original_question),
        "selected_line_sha256": [
            hashlib.sha256(line.encode("utf-8")).hexdigest() for line in selected
        ],
        "retrieval_completeness": receipt["retrieval_completeness"],
        "missing_required_sources": receipt["missing_required_sources"],
        "missing_optional_sources": receipt["missing_optional_sources"],
        "failed_sources": receipt["failed_sources"],
        "more_available_sources": receipt["more_available_sources"],
        "selection_truncated_sources": receipt["selection_truncated_sources"],
        "conversation_history": receipt["conversation_history"],
    }
    return CompiledConversationContext(rendered_text=rendered, manifest=manifest)
