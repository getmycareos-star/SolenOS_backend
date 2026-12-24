"""Bounded lexical duplicate candidates for caregiver Daily Care entries."""
import json
import re


def normalize_daily_care_text(value: str) -> tuple[str, set[str]]:
    normalized = " ".join(re.findall(r"[\w']+", value.casefold(), flags=re.UNICODE))
    return normalized, set(normalized.split())


def extract_original_daily_note(event, evidence_by_id: dict[str, object]) -> str | None:
    """Read only the saved original note; never use model-generated summaries."""
    for evidence_id in event.evidence_ids or []:
        evidence = evidence_by_id.get(str(evidence_id))
        if evidence is None:
            continue
        try:
            payload = json.loads(evidence.source_text or "{}")
            parsed_json = True
        except (TypeError, ValueError):
            payload = None
            parsed_json = False
        if isinstance(payload, dict):
            capture = payload.get("original_capture")
            if isinstance(capture, dict) and isinstance(capture.get("notes"), str):
                return capture["notes"]
            if isinstance(payload.get("original_notes"), str):
                return payload["original_notes"]
            # Valid JSON metadata is not a caregiver note. Do not expose it as a preview.
            continue
        if isinstance(payload, str) and payload.strip():
            return payload
        if not parsed_json and isinstance(evidence.source_text, str) and evidence.source_text.strip():
            return evidence.source_text
    # If the event references evidence that is no longer available to this
    # authorized read (for example, it was deleted), do not resurrect its
    # source wording from the event description as a duplicate candidate.
    if event.evidence_ids:
        return None
    try:
        detail = json.loads(event.description or "{}")
    except (TypeError, ValueError):
        detail = {}
    if isinstance(detail, dict):
        capture = detail.get("original_capture")
        if isinstance(capture, dict) and isinstance(capture.get("notes"), str):
            return capture["notes"]
        if isinstance(detail.get("notes"), str):
            return detail["notes"]
    return None


def find_daily_care_duplicate_candidates(source_text: str, historical_notes: list[tuple[object, str]], *, limit: int = 3) -> list[dict]:
    current_normalized, current_tokens = normalize_daily_care_text(source_text)
    if not current_normalized:
        return []
    matches = []
    for event, previous_text in historical_notes:
        previous_normalized, previous_tokens = normalize_daily_care_text(previous_text)
        if not previous_normalized:
            continue
        if current_normalized == previous_normalized:
            reason = "same_wording"
        elif len(current_tokens) >= 5 and len(previous_tokens) >= 5:
            union = current_tokens | previous_tokens
            similarity = len(current_tokens & previous_tokens) / len(union) if union else 0.0
            if similarity < 0.78:
                continue
            reason = "similar_wording"
        else:
            continue
        matches.append({
            "event_id": str(event.id),
            "recorded_at": event.recorded_at.isoformat() if event.recorded_at else None,
            "match_type": reason,
            "preview": " ".join(previous_text.split())[:180],
        })
    matches.sort(key=lambda item: item["recorded_at"] or "", reverse=True)
    matches.sort(key=lambda item: item["match_type"] != "same_wording")
    return matches[:max(1, min(limit, 5))]
