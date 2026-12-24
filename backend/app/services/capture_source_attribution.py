"""Deterministic, source-grounded reporter and event-date suggestions for Daily Care capture.

Suggestions never mutate source records. A caregiver must explicitly confirm them
through the capture attribution review endpoint before they become provenance.
"""
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_REPORTER_PATTERNS = (
    (re.compile(r"\bmy\s+(mother|mom|mum|father|dad|sister|brother|daughter|son|wife|husband|aunt|uncle|neighbor|neighbour|friend|caregiver|carer)\s+(?:said|told\s+me|noticed|reported|observed|saw|mentioned)\b", re.I), "My {role}"),
    (re.compile(r"\b(the\s+)?(nurse|doctor|physician|therapist|social worker|care coordinator)\s+(?:said|told\s+me|noticed|reported|observed|saw|mentioned)\b", re.I), "{role}"),
)
_ISO_DATE = re.compile(r"\b(20\d{2})-(0[1-9]|1[0-2])-([0-2]\d|3[01])\b")
_RELATIVE_DATE = re.compile(r"\b(yesterday|today|this morning|this afternoon|this evening|last night)\b", re.I)


def build_source_attribution_suggestions(
    source_text: str,
    *,
    reference_at: datetime | None,
    caregiver_timezone: str | None,
    timezone_configured: bool,
) -> dict:
    """Return cautious proposals; never treat uploader identity as the reporter."""
    text = source_text if isinstance(source_text, str) else ""
    reporter = None
    reporter_span = None
    for pattern, template in _REPORTER_PATTERNS:
        match = pattern.search(text)
        if match:
            role = next((group for group in match.groups() if group and group.lower() not in {"the"}), None)
            if role:
                reporter = template.format(role=role.lower())
                reporter_span = match.group(0)
                break

    result = {
        "reporter_suggestion": reporter,
        "reporter_source_phrase": reporter_span,
        "reporter_requires_confirmation": bool(reporter),
        "event_time_phrase": None,
        "suggested_event_date": None,
        "event_time_precision": None,
        "event_time_timezone": None,
        "event_time_requires_confirmation": False,
        "event_time_note": None,
        "timezone_configured": bool(timezone_configured),
    }

    iso_match = _ISO_DATE.search(text)
    if iso_match:
        try:
            parsed = date(int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3)))
        except ValueError:
            parsed = None
        if parsed:
            result.update({
                "event_time_phrase": iso_match.group(0),
                "suggested_event_date": parsed.isoformat(),
                "event_time_precision": "date",
                "event_time_timezone": caregiver_timezone if timezone_configured else None,
                "event_time_requires_confirmation": True,
                "event_time_note": ("A date appears in the original wording. Check that it refers to when this happened." if timezone_configured else "A date appears in the original wording. Confirm your time zone in Settings before saving it."),
            })
            return result

    relative = _RELATIVE_DATE.search(text)
    if not relative:
        return result
    phrase = relative.group(1).lower()
    result["event_time_phrase"] = relative.group(0)
    result["event_time_precision"] = "date"
    result["event_time_requires_confirmation"] = True
    if not timezone_configured or not caregiver_timezone or reference_at is None:
        result["event_time_note"] = "The wording includes a relative date, but a configured caregiver time zone is unavailable. Choose the date manually."
        return result
    try:
        zone = ZoneInfo(caregiver_timezone)
        local_reference = reference_at.replace(tzinfo=ZoneInfo("UTC")) if reference_at.tzinfo is None else reference_at
        local_reference = local_reference.astimezone(zone)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        result["event_time_note"] = "The caregiver time zone could not be verified. Choose the date manually."
        return result

    if phrase == "yesterday":
        proposed = local_reference.date() - timedelta(days=1)
    elif phrase in {"today", "this morning", "this afternoon", "this evening"}:
        proposed = local_reference.date()
    elif phrase == "last night" and local_reference.hour < 12:
        proposed = local_reference.date() - timedelta(days=1)
    else:
        result["event_time_note"] = "The phrase could refer to more than one calendar date. Choose the correct date manually."
        return result

    result.update({
        "suggested_event_date": proposed.isoformat(),
        "event_time_timezone": caregiver_timezone,
        "event_time_note": "Suggested from the original wording and the saved recording date. Confirm or change it before it is used.",
    })
    return result
