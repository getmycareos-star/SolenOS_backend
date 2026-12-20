"""Conservative, source-attributed continuity signals from prior caregiver dialogue.

This projection summarizes repeated explicit statements only. It is not a
current emotional assessment, clinical inference, care fact, or LCR write.
"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Any


_THEME_PATTERNS = {
    "low_capacity": re.compile(
        r"\\b(?:exhausted|overwhelmed|burned out|burnt out|no energy|too tired|"
        r"cannot keep going|can't keep going|need a break|not sleeping)\\b", re.I,
    ),
    "grief_or_loss": re.compile(
        r"\\b(?:grieving|grief|mourning|miss (?:him|her|them|mum|mom|mother|dad|father)|"
        r"losing (?:him|her|them)|passed away|died)\\b", re.I,
    ),
    "fear_or_uncertainty": re.compile(
        r"\\b(?:i am scared|i'm scared|i am afraid|i'm afraid|worried about|"
        r"don't know what to expect|do not know what to expect|uncertain about)\\b", re.I,
    ),
    "support_gap": re.compile(
        r"\\b(?:no support|nobody helps|no one helps|feel alone|feel lonely|"
        r"doing this alone|no help with)\\b", re.I,
    ),
    "self_blame": re.compile(
        r"\\b(?:feel guilty|i am guilty|i'm guilty|blame myself|my fault|"
        r"failing (?:him|her|them)|not doing enough)\\b", re.I,
    ),
    "system_frustration": re.compile(
        r"\\b(?:you forgot|you keep asking|i already told you|"
        r"you are not listening|you're not listening|this keeps failing|"
        r"system is useless|app is useless)\\b", re.I,
    ),
    "positive_moment": re.compile(
        r"\\b(?:had a good day|smiled|laughed|enjoyed|that went well|"
        r"feel relieved|i am hopeful|i'm hopeful|proud of)\\b", re.I,
    ),
}


def summarize_repeated_caregiver_themes(
    messages: list[dict[str, Any]] | None,
    *,
    max_themes: int = 4,
    max_examples: int = 2,
) -> dict[str, Any]:
    """Summarize themes repeated in at least two distinct persisted sessions.

    Inputs must already be authorized and person/caregiver scoped by retrieval.
    A message without a stable session identifier cannot establish recurrence.
    """
    if not isinstance(messages, list):
        messages = []
    grouped: dict[str, list[dict[str, str]]] = defaultdict(list)
    seen_message_ids: set[str] = set()
    for item in messages:
        if not isinstance(item, dict):
            continue
        if str(item.get("role") or "").casefold() != "user":
            continue
        message_id = str(item.get("id") or "").strip()
        session_id = str(item.get("session_id") or "").strip()
        content = re.sub(
            r"\\s+", " ",
            str(item.get("prompt_excerpt") or item.get("content") or ""),
        ).strip()
        if not message_id or not session_id or not content or message_id in seen_message_ids:
            continue
        seen_message_ids.add(message_id)
        for theme, pattern in _THEME_PATTERNS.items():
            if pattern.search(content):
                grouped[theme].append({
                    "message_id": message_id,
                    "session_id": session_id,
                    "recorded_at": str(item.get("recorded_at") or ""),
                    "excerpt": content[:220],
                })

    results = []
    for theme, reports in grouped.items():
        distinct_sessions = {item["session_id"] for item in reports}
        if len(distinct_sessions) < 2:
            continue
        ordered = sorted(reports, key=lambda item: (item["recorded_at"], item["message_id"]))
        results.append({
            "theme": theme,
            "report_count": len(reports),
            "distinct_session_count": len(distinct_sessions),
            "latest_reported_at": ordered[-1]["recorded_at"] or None,
            "examples": [
                {
                    "recorded_at": item["recorded_at"] or None,
                    "excerpt": item["excerpt"],
                }
                for item in ordered[-max_examples:]
            ],
            "interpretation_limit": (
                "Repeated explicit caregiver statements in retrieved historical dialogue; "
                "not evidence of the caregiver's current state, a diagnosis, or an LCR care fact."
            ),
        })
    results.sort(
        key=lambda item: (
            -item["distinct_session_count"],
            -item["report_count"],
            item["theme"],
        )
    )
    return {
        "status": "available" if results else "no_repeated_theme_established",
        "themes": results[:max_themes],
        "source_message_count": len(seen_message_ids),
        "minimum_distinct_sessions": 2,
        "interpretation_limit": (
            "Only explicit wording in retrieved caregiver messages is summarized. "
            "No statement is inferred from silence, product usage, or message frequency. "
            "Retrieved dialogue is not accepted care evidence."
        ),
    }
