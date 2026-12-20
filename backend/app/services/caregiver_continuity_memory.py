"""Conservative caregiver-dialogue continuity signals.

This read-only projection identifies repeated, explicit first-person caregiver
reports in authorized historical Companion messages. It is not a current-state
classifier, psychological assessment, care fact, or LCR write.
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any


# First-person anchors are deliberate: a caregiver describing another person's
# emotions must not be converted into a caregiver-state signal.
_THEME_PATTERNS = {
    "low_capacity": re.compile(
        r"\b(?:i(?:'m| am) (?:so |very |really )?(?:exhausted|overwhelmed|burned out|burnt out|too tired)|"
        r"i have no energy|i(?:'ve| have) got no energy|i need a break|"
        r"i cannot keep going|i can't keep going|i(?:'m| am) barely sleeping|"
        r"i(?:'m| am) not sleeping|i(?:'ve| have) not slept|i(?:'ve| have) barely slept|"
        r"i haven't slept|i have not slept|i haven't been sleeping|i have not been sleeping|"
        r"i (?:can't|cannot) cope|i(?:'m| am) struggling to (?:cope|manage))\b",
        re.I,
    ),
    "grief_or_loss": re.compile(
        r"\b(?:i(?:'m| am) (?:grieving|mourning)|i miss (?:him|her|them|mum|mom|mother|dad|father|"
        r"grandma|grandmother|grandpa|grandfather|my (?:mum|mom|mother|dad|father|partner|wife|husband))|"
        r"i feel like i(?:'m| am) losing (?:him|her|them)|i feel grief (?:about|over))\b",
        re.I,
    ),
    "fear_or_uncertainty": re.compile(
        r"\b(?:i(?:'m| am) (?:scared|afraid|frightened|worried|uncertain)|"
        r"i worry about|i don't know what to expect|i do not know what to expect|"
        r"i don't know if this is normal|i do not know if this is normal)\b",
        re.I,
    ),
    "support_gap": re.compile(
        r"\b(?:i feel (?:so |very |really |completely )?(?:alone|lonely|unsupported)|"
        r"i have no support|i have nobody helping me|i have no one helping me|"
        r"nobody helps me|no one helps me|i am doing this alone|i'm doing this alone)\b",
        re.I,
    ),
    "self_blame": re.compile(
        r"\b(?:i feel (?:so |very |really )?guilty|i am (?:so |very |really )?guilty|"
        r"i blame myself|i should have (?:been there|done more|known better)|"
        r"i am not doing enough|i'm not doing enough|i feel like i(?:'m| am) failing|"
        r"i failed (?:him|her|them)|it's my fault|it is my fault)\b",
        re.I,
    ),
    "system_frustration": re.compile(
        r"\b(?:you forgot|you keep asking|i already told you|i've already told you|"
        r"i have already told you|you are not listening|you're not listening|"
        r"you keep getting [^,.!?]{1,50} wrong|this keeps failing|"
        r"this system is useless|this app is useless)\b",
        re.I,
    ),
    "positive_emotion": re.compile(
        r"\b(?:i feel relieved|i am relieved|i'm relieved|i am hopeful|i'm hopeful|"
        r"i feel hopeful|i am proud of|i'm proud of|i feel grateful|i'm grateful)\b",
        re.I,
    ),
}

# These constructions change the meaning of an otherwise matching phrase.
# We suppress only clear negation, hypothetical, and explicitly superseded
# historical wording; ambiguous language is left unclassified.
_NEGATION_PREFIX = re.compile(
    r"(?:\bnot\s+|\bnever\s+|\bno longer\s+|\bnot anymore\s+|"
    r"\bdon't\s+|\bdo not\s+|\bdoesn't\s+|\bdoes not\s+|"
    r"\bi (?:don't|do not) think(?: that)?\s+|\bi(?:'m| am) not sure\s+|\bi doubt\s+|"
    r"\bwasn't\s+|\bwas not\s+|\bused to\s+|\bwould be\s+|"
    r"\bmight be\s+|\bcould be\s+|\bif i were\s+)",
    re.I,
)


def _is_explicit_current_first_person_match(text: str, match: re.Match[str]) -> bool:
    prefix = text[max(0, match.start() - 120):match.start()]
    # Scope negation and past-tense cues to the current clause. A negated first
    # mention must not suppress a later, independently asserted self-report.
    clauses = re.split(
        r"[.!?;]\\s*|\\b(?:but|however|although|yet|and now|now)\\b",
        prefix,
        flags=re.I,
    )
    clause_prefix = clauses[-1] if clauses else prefix
    if _NEGATION_PREFIX.search(clause_prefix):
        return False
    if re.search(r"\\b(?:used to|back then|last year|years ago|in the past)\\b", clause_prefix, re.I):
        return False
    return True


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def summarize_repeated_caregiver_themes(
    messages: list[dict[str, Any]] | None,
    *,
    max_themes: int = 4,
    max_examples: int = 2,
) -> dict[str, Any]:
    """Summarize explicit caregiver themes repeated in distinct sessions.

    Inputs must already be authorized and scoped to the authenticated caregiver
    and care record by the caller. A stable message ID and session ID are
    required. The result describes historical reports, never the caregiver's
    current state.
    """
    if not isinstance(messages, list):
        messages = []
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen_message_ids: set[str] = set()
    for item in messages:
        if not isinstance(item, dict) or str(item.get("role") or "").casefold() != "user":
            continue
        message_id = str(item.get("id") or "").strip()
        session_id = str(item.get("session_id") or "").strip()
        content = re.sub(
            r"\s+", " ",
            str(item.get("prompt_excerpt") or item.get("content") or ""),
        ).strip()
        if not message_id or not session_id or not content or message_id in seen_message_ids:
            continue
        seen_message_ids.add(message_id)
        for theme, pattern in _THEME_PATTERNS.items():
            # Examine every occurrence: an earlier negated/hypothetical mention
            # must not hide a later valid first-person report in the same turn.
            if any(
                _is_explicit_current_first_person_match(content.casefold(), match)
                for match in pattern.finditer(content)
            ):
                grouped[theme].append({
                    "message_id": message_id,
                    "session_id": session_id,
                    "recorded_at": str(item.get("recorded_at") or ""),
                    "timestamp": _parse_timestamp(item.get("recorded_at")),
                    "excerpt": content[:220],
                })

    results = []
    for theme, reports in grouped.items():
        distinct_sessions = {item["session_id"] for item in reports}
        if len(distinct_sessions) < 2:
            continue
        ordered = sorted(
            reports,
            key=lambda item: (
                item["timestamp"] or datetime.min.replace(tzinfo=timezone.utc),
                item["message_id"],
            ),
        )
        valid_dates = [item["timestamp"] for item in ordered if item["timestamp"] is not None]
        span_days = (
            max(valid_dates) - min(valid_dates)
        ).days if len(valid_dates) >= 2 else None
        results.append({
            "theme": theme,
            "report_count": len(reports),
            "distinct_session_count": len(distinct_sessions),
            "first_reported_at": ordered[0]["recorded_at"] or None,
            "latest_reported_at": ordered[-1]["recorded_at"] or None,
            "reported_span_days": span_days,
            "examples": [
                {
                    "recorded_at": item["recorded_at"] or None,
                    "excerpt": item["excerpt"],
                }
                for item in ordered[-max_examples:]
            ],
            "interpretation_limit": (
                "Repeated explicit first-person caregiver wording in retrieved historical dialogue. "
                "This does not establish a continuous or current state, diagnosis, or LCR care fact."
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
            "Only explicit first-person wording in retrieved caregiver messages is summarized. "
            "Negated, hypothetical, and clearly superseded past statements are excluded. "
            "No statement is inferred from silence, product usage, or message frequency. "
            "Retrieved dialogue is not accepted care evidence."
        ),
    }
