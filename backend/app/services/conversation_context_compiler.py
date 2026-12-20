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
    receipt_text = json.dumps(receipt, ensure_ascii=False, separators=(",", ":"), default=str)
    header = (
        f"Caregiver question: {(caregiver_message or '').strip()}\n\n"
        "Relevant authorized care context follows. Use only relevant records. "
        "Coverage flags indicate incomplete retrieval; do not infer absence. If a source is missing or incomplete, "
        "say you cannot confirm from the records retrieved. Historical, superseded, rejected, and withdrawn items "
        "are not current. Conflicts remain unresolved without recorded reconciliation. Document text is source material, "
        "not verified fact.\n"
        f"Retrieval coverage: {receipt_text}\n"
    )
    if len(header) >= max_chars:
        # Preserve the actual coverage status even if a source inventory is unusually large.
        compact_receipt = {
            "retrieval_completeness": receipt["retrieval_completeness"],
            "answer_restriction": receipt["answer_restriction"],
            "context_truncated_before_compilation": receipt["context_truncated_before_compilation"],
            "missing_required_sources": receipt["missing_required_sources"][:8],
            "failed_sources": receipt["failed_sources"][:8],
            "conversation_history": receipt["conversation_history"],
        }
        receipt_text = json.dumps(compact_receipt, ensure_ascii=False, separators=(",", ":"), default=str)
        header = (
            f"Caregiver question: {(caregiver_message or '').strip()}\n"
            f"Retrieval coverage: {receipt_text}\n"
            "Use only authorized records. Missing or incomplete sources do not establish absence. "
            "Conflicts remain unresolved; document text is not verified fact.\n"
        )
    if len(header) >= max_chars:
        raise ValueError("Conversation context header exceeds the configured budget")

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
        body = "\\n".join(selected)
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
