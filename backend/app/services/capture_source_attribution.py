"""Deterministic, source-grounded reporter and event-date suggestions for Daily Care capture.

Suggestions never mutate source records. A caregiver must explicitly confirm them
through the capture attribution review endpoint before they become provenance.
"""
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_FAMILY_REPORTER = r"(?:mother|mom|mum|father|dad|sister|brother|daughter|son|wife|husband|aunt|uncle|cousin|niece|nephew|grandmother|grandma|grandfather|grandpa|grandson|granddaughter|partner|friend|neighbor|neighbour|caregiver|carer|daughter-in-law|son-in-law|sister-in-law|brother-in-law)"
_PROFESSIONAL_REPORTER = r"(?:nurse|doctor|physician|therapist|physical therapist|occupational therapist|speech therapist|social worker|care coordinator|care manager|case manager|home health aide|home care aide|personal care aide|paramedic|pharmacist|caregiver|carer)"
_PERSON_OR_ROLE = r"(?:my\s+" + _FAMILY_REPORTER + r"|(?:(?:the|a|an)\s+)?" + _PROFESSIONAL_REPORTER + r"|(?:my\s+)?" + _FAMILY_REPORTER + r")"
_REPORTER_VERB = r"(?:said|says|told\\s+me|tells\\s+me|noticed|notices|reported|reports|observed|observes|saw|sees|mentioned|mentions|called|phoned|texted|messaged|emailed|wrote)"
_REPORTER_PATTERNS = (
    re.compile(r"\b(" + _PERSON_OR_ROLE + r")(?:\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?))?\s+(?:said|told\s+me|noticed|reported|observed|saw|mentioned)\b", re.I),
    re.compile(r"\baccording\s+to\s+(" + _PERSON_OR_ROLE + r")(?:\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?))?\b", re.I),
    re.compile(r"\breported\s+by\s+((?:the\s+)?(?:" + _PERSON_OR_ROLE + r"))(?:\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?))?\b", re.I),
    re.compile(r"\bfrom\s+(" + _PERSON_OR_ROLE + r")(?:\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?))?\b", re.I),
    re.compile(r"\breported\s+by\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\b", re.I),
    re.compile(r"\baccording\s+to\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\b", re.I),
)
_ISO_DATE = re.compile(r"\b(20\d{2})-(0[1-9]|1[0-2])-([0-2]\d|3[01])\b")
_RELATIVE_DATE = re.compile(r"\b(yesterday|today|earlier today|this morning|this afternoon|this evening|last night|the previous night|one night ago|two nights ago|three nights ago|\d{1,2} nights? ago|a day ago|one day ago|two days ago|three days ago|four days ago|five days ago|six days ago|seven days ago|\d{1,2} days? ago|a week ago|one week ago|two weeks ago|three weeks ago|four weeks ago)\b", re.I)
_FUTURE_DATE = re.compile(r"\b(tomorrow|tonight|later today|later this (?:morning|afternoon|evening)|next (?:day|week|month)|in \d{1,2} days?)\b", re.I)
_LAST_WEEKDAY = re.compile(r"\blast\s+(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b", re.I)
_UNQUALIFIED_WEEKDAY = re.compile(r"\b(?:on\s+)?(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b", re.I)


def build_source_attribution_suggestions(
    source_text: str,
    *,
    reference_at: datetime | None,
    caregiver_timezone: str | None,
    timezone_configured: bool,
) -> dict:
    """Return cautious proposals; never treat uploader identity as the reporter."""
    text = source_text if isinstance(source_text, str) else ""
    reporter_matches = []
    for pattern in _REPORTER_PATTERNS:
        for match in pattern.finditer(text):
            base_label = re.sub(r"\s+", " ", match.group(1)).strip()
            named_person = (match.group(2) or "").strip() if match.lastindex and match.lastindex >= 2 else ""
            label = f"{base_label} {named_person}".strip()
            label = label[0].upper() + label[1:] if label else ""
            if label:
                reporter_matches.append((match.start(), label, match.group(0)))
    reporter_matches.sort(key=lambda item: item[0])
    unique_reporters = {}
    for position, label, phrase in reporter_matches:
        unique_reporters.setdefault(label.casefold(), (position, label, phrase))
    reporter = None
    reporter_span = None
    reporter_ambiguity_note = None
    if len(unique_reporters) == 1:
        _, reporter, reporter_span = next(iter(unique_reporters.values()))
    elif len(unique_reporters) > 1:
        reporter_ambiguity_note = "The wording may identify more than one reporter. Check the original note and choose who reported this detail."

    result = {
        "reporter_suggestion": reporter,
        "reporter_source_phrase": reporter_span,
        "reporter_ambiguity_note": reporter_ambiguity_note,
        "reporter_requires_confirmation": bool(reporter),
        "event_time_phrase": None,
        "suggested_event_date": None,
        "event_time_precision": None,
        "event_time_timezone": None,
        "event_time_requires_confirmation": False,
        "event_time_note": None,
        "timezone_configured": bool(timezone_configured),
    }

    future_match = _FUTURE_DATE.search(text)
    if future_match:
        result.update({
            "event_time_phrase": future_match.group(0),
            "event_time_precision": "date",
            "event_time_requires_confirmation": True,
            "event_time_note": "This wording may describe a future or planned event. Choose a date manually only if the event has already happened.",
        })
        return result

    iso_match = _ISO_DATE.search(text)
    relative_matches = list(_RELATIVE_DATE.finditer(text))
    last_weekday_match = _LAST_WEEKDAY.search(text)
    unqualified_weekday_matches = list(_UNQUALIFIED_WEEKDAY.finditer(text))
    if last_weekday_match:
        relative_matches.append(last_weekday_match)
        unqualified_weekday_matches = [
            match for match in unqualified_weekday_matches
            if not (last_weekday_match.start() <= match.start() and match.end() <= last_weekday_match.end())
        ]
    date_references = ([iso_match] if iso_match else []) + relative_matches + unqualified_weekday_matches
    if len(date_references) > 1:
        phrases = [item.group(0) for item in sorted(date_references, key=lambda item: item.start())]
        result.update({
            "event_time_phrase": " / ".join(phrases),
            "event_time_precision": "date",
            "event_time_requires_confirmation": True,
            "event_time_note": "The original wording contains more than one date reference. Choose the correct date manually.",
        })
        return result

    temporal_match = iso_match or (relative_matches[0] if relative_matches else None)
    if temporal_match is None and unqualified_weekday_matches:
        result.update({
            "event_time_phrase": unqualified_weekday_matches[0].group(0),
            "event_time_precision": "date",
            "event_time_requires_confirmation": True,
            "event_time_note": "A weekday without 'last' could refer to more than one date. Choose the date manually.",
        })
        return result
    if temporal_match is None:
        return result
    phrase_text = temporal_match.group(0)
    prefix = text[max(0, temporal_match.start() - 24):temporal_match.start()]
    result["event_time_phrase"] = phrase_text
    result["event_time_precision"] = "date"
    result["event_time_requires_confirmation"] = True
    if re.search(r"(?:\b(?:did\s+not|didn['’]t|was\s+not|wasn['’]t|has\s+not|hasn['’]t|never)\b|\bnot\s*$)", prefix, re.I):
        result["event_time_note"] = "The wording appears to negate this date reference. Check the original note and choose the correct date manually."
        return result
    uncertainty_context = text[max(0, temporal_match.start() - 80):min(len(text), temporal_match.end() + 80)]
    if re.search(r"\b(?:maybe|might|possibly|perhaps|not sure|unsure|i think|can't remember|cannot remember|don't remember|do not remember)\b", uncertainty_context, re.I):
        result["event_time_note"] = "The original wording is uncertain about this date. Check it and choose the correct date manually."
        return result

    if iso_match:
        try:
            parsed = date(int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3)))
        except ValueError:
            parsed = None
        if parsed:
            if timezone_configured and caregiver_timezone and reference_at is not None:
                try:
                    zone = ZoneInfo(caregiver_timezone)
                    local_reference = reference_at.replace(tzinfo=ZoneInfo("UTC")) if reference_at.tzinfo is None else reference_at
                    recording_date = local_reference.astimezone(zone).date()
                except (ZoneInfoNotFoundError, ValueError, TypeError):
                    recording_date = None
                if recording_date is not None and parsed > recording_date:
                    result["event_time_note"] = "The date is after this update was recorded. Check whether this is a planned event rather than something that has already happened."
                    return result
            result.update({
                "suggested_event_date": parsed.isoformat(),
                "event_time_timezone": caregiver_timezone if timezone_configured else None,
                "event_time_note": ("A date appears in the original wording. Check that it refers to when this happened." if timezone_configured else "A date appears in the original wording. Confirm your time zone in Settings before saving it."),
            })
        else:
            result["event_time_note"] = "The date in the original wording is not a valid calendar date. Choose the correct date manually."
        return result

    phrase = phrase_text.lower()
    if phrase == "this morning" and timezone_configured and caregiver_timezone and reference_at is not None:
        try:
            zone = ZoneInfo(caregiver_timezone)
            local_reference = reference_at.replace(tzinfo=ZoneInfo("UTC")) if reference_at.tzinfo is None else reference_at
            if local_reference.astimezone(zone).hour < 12:
                result["event_time_note"] = "This morning may not have happened yet. Choose the date manually only if the event has already occurred."
                return result
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            pass
    if phrase == "this morning" and timezone_configured and caregiver_timezone and reference_at is not None:
        try:
            zone = ZoneInfo(caregiver_timezone)
            local_reference = reference_at.replace(tzinfo=ZoneInfo("UTC")) if reference_at.tzinfo is None else reference_at
            if local_reference.astimezone(zone).hour < 5:
                result["event_time_note"] = "This morning may not have happened yet. Choose the date manually only if the event has already occurred."
                return result
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            pass
    if phrase == "this afternoon" and timezone_configured and caregiver_timezone and reference_at is not None:
        try:
            zone = ZoneInfo(caregiver_timezone)
            local_reference = reference_at.replace(tzinfo=ZoneInfo("UTC")) if reference_at.tzinfo is None else reference_at
            if local_reference.astimezone(zone).hour < 12:
                result["event_time_note"] = "This afternoon may not have happened yet. Choose the date manually only if the event has already occurred."
                return result
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            pass
    if phrase == "this evening" and timezone_configured and caregiver_timezone and reference_at is not None:
        try:
            zone = ZoneInfo(caregiver_timezone)
            local_reference = reference_at.replace(tzinfo=ZoneInfo("UTC")) if reference_at.tzinfo is None else reference_at
            if local_reference.astimezone(zone).hour < 17:
                result["event_time_note"] = "This evening may not have happened yet. Choose the date manually only if the event has already occurred."
                return result
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            pass
    if not timezone_configured or not caregiver_timezone or reference_at is None:
        result["event_time_note"] = "The wording includes a relative date. Confirm your time zone in Settings before saving an event date."
        return result
    try:
        zone = ZoneInfo(caregiver_timezone)
        local_reference = reference_at.replace(tzinfo=ZoneInfo("UTC")) if reference_at.tzinfo is None else reference_at
        local_reference = local_reference.astimezone(zone)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        result["event_time_note"] = "The caregiver time zone could not be verified. Choose the date manually."
        return result

    weekday_match = _LAST_WEEKDAY.fullmatch(phrase_text)
    if weekday_match:
        weekday_index = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"].index(weekday_match.group(1).lower())
        days_ago = (local_reference.weekday() - weekday_index) % 7 or 7
        proposed = local_reference.date() - timedelta(days=days_ago)
    elif phrase in {"yesterday", "last night", "the previous night"}:
        # Last night is the preceding local night; retain date-only precision.
        proposed = local_reference.date() - timedelta(days=1)
    elif phrase in {"today", "earlier today", "this morning", "this afternoon", "this evening"}:
        proposed = local_reference.date()
    elif phrase in {"one night ago", "two nights ago", "three nights ago"} or re.fullmatch(r"\d{1,2} nights? ago", phrase):
        night_words = {"one night ago": 1, "two nights ago": 2, "three nights ago": 3}
        amount = night_words.get(phrase)
        if amount is None:
            amount = int(re.match(r"(\d+)", phrase).group(1))
        if amount < 1 or amount > 30:
            result["event_time_note"] = "The date phrase is outside the supported range. Choose the date manually."
            return result
        proposed = local_reference.date() - timedelta(days=amount)
    elif phrase in {"a day ago", "one day ago", "two days ago", "three days ago", "four days ago", "five days ago", "six days ago", "seven days ago"} or re.fullmatch(r"\d{1,2} days? ago", phrase):
        words = {"a day ago": 1, "one day ago": 1, "two days ago": 2, "three days ago": 3, "four days ago": 4, "five days ago": 5, "six days ago": 6, "seven days ago": 7}
        amount = words.get(phrase)
        if amount is None:
            amount = int(re.match(r"(\d+)", phrase).group(1))
        if amount < 1 or amount > 30:
            result["event_time_note"] = "The date phrase is outside the supported range. Choose the date manually."
            return result
        proposed = local_reference.date() - timedelta(days=amount)
    elif phrase in {"a week ago", "one week ago", "two weeks ago", "three weeks ago", "four weeks ago"}:
        amount = {"a week ago": 7, "one week ago": 7, "two weeks ago": 14, "three weeks ago": 21, "four weeks ago": 28}[phrase]
        proposed = local_reference.date() - timedelta(days=amount)
    else:
        result["event_time_note"] = "The phrase could refer to more than one calendar date. Choose the correct date manually."
        return result

    result.update({
        "suggested_event_date": proposed.isoformat(),
        "event_time_timezone": caregiver_timezone,
        "event_time_note": "Suggested from the original wording and the saved recording date. Confirm or change it before it is used.",
    })
    return result
