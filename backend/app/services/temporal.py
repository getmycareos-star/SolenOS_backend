"""Parse event time without substituting persistence time."""
from __future__ import annotations
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

OCCURRED_AT_PRECISIONS = {"exact", "approximate", "date", "unknown", "legacy_unverified"}


def parse_occurred_at(value: object, precision: object, timezone_name: str = "UTC") -> datetime | None:
    p = str(precision or "").strip().lower()
    if p not in OCCURRED_AT_PRECISIONS:
        raise ValueError("occurred_at_precision must be exact, approximate, date, or unknown")
    if p in {"unknown", "legacy_unverified"}:
        if value not in (None, ""):
            raise ValueError("An unknown event time cannot include occurred_at")
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("occurred_at is required when precision is exact, approximate, or date")
    raw = value.strip()
    if p == "date":
        try:
            local_date, zone = date.fromisoformat(raw), ZoneInfo(timezone_name or "UTC")
        except (TypeError, ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("Date precision requires YYYY-MM-DD and a valid IANA timezone") from exc
        return datetime.combine(local_date, time.min, tzinfo=zone).astimezone(timezone.utc)
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError("occurred_at must be an ISO timestamp with timezone offset") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("occurred_at must include a timezone offset")
    return parsed.astimezone(timezone.utc)
