"""Temporal context retrieval for CIDE.

Nearby records are surfaced as context only. Temporal proximity does not show
that a medication, illness, appointment, or environmental change caused a finding.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.models.care import CareEvent
from app.models.care_continuity import CareAssertion


CONTEXT_WINDOW_DAYS = 30
MAX_CONTEXT_SOURCE_ROWS = 250
MAX_CONTEXT_RECORDS_PER_DECISION = 25
_EXCLUDED_STATUSES = ["retired", "withdrawn", "pending", "pending_review", "rejected", "declined"]

_CONTEXT_RULES = (
    ("medication", re.compile(r"\b(medication|medicine|prescription|dosage|dose|tablet|capsule|pill)\b", re.I)),
    ("illness", re.compile(r"\b(illness|infection|fever|hospital|admission|discharge|diagnos\w*|sick|pain|symptom|injur\w*)\b", re.I)),
    ("appointment", re.compile(r"\b(appointment|clinic|doctor|GP|consultation|specialist|medical review|doctor visit|clinic visit)\b", re.I)),
    ("environment", re.compile(r"\b(move|moved|moving|relocat\w*|new home|new room|room change|environmental change|routine change|change in routine|staff change|new staff|caregiver change|new caregiver|placement|facility|respite)\b", re.I)),
)


def _utc(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def classify_context_categories(value: str) -> list[str]:
    text = (value or "").strip()
    if not text:
        return []
    return [category for category, pattern in _CONTEXT_RULES if pattern.search(text)]


def load_cide_context_records(db: Session, person_id: str) -> list[dict[str, Any]]:
    """Load a bounded set of non-pending, non-retired contextual LCR records once per evaluation."""
    records: list[dict[str, Any]] = []
    def eligible_status(column: Any):
        return or_(
            column.is_(None),
            ~func.lower(column).in_(_EXCLUDED_STATUSES),
        )

    events = db.query(CareEvent).filter(
        CareEvent.person_id == person_id,
        eligible_status(CareEvent.status),
    ).order_by(CareEvent.created_at.desc(), CareEvent.id.asc()).limit(MAX_CONTEXT_SOURCE_ROWS).all()
    for row in events:
        raw = " ".join(str(value or "") for value in (
            row.event_type, row.title, row.description, row.tags,
        ))
        categories = classify_context_categories(raw)
        if not categories:
            continue
        event_time = _utc(row.occurred_at) or _utc(row.recorded_at) or _utc(row.created_at)
        recorded_at = _utc(row.recorded_at) or _utc(row.created_at)
        if event_time is None:
            continue
        description = " — ".join(part for part in (
            str(row.title or "").strip(),
            str(row.description or "").strip(),
        ) if part)[:600]
        records.append({
            "source_type": "care_event",
            "source_id": str(row.id),
            "categories": categories,
            "description": description or str(row.event_type or "Care event")[:600],
            "event_time": event_time,
            "recorded_at": recorded_at,
            "source_status": str(row.status or "unknown"),
            "epistemic_state": None,
        })

    assertions = db.query(CareAssertion).filter(
        CareAssertion.person_id == person_id,
        eligible_status(CareAssertion.assertion_status),
    ).order_by(CareAssertion.recorded_at.desc(), CareAssertion.id.asc()).limit(MAX_CONTEXT_SOURCE_ROWS).all()
    for row in assertions:
        raw = " ".join(str(value or "") for value in (
            row.field, row.asserted_value, row.source_label, row.source_text,
        ))
        categories = classify_context_categories(raw)
        if not categories:
            continue
        event_time = _utc(row.observed_at) or _utc(row.recorded_at)
        recorded_at = _utc(row.recorded_at)
        if event_time is None:
            continue
        description = " — ".join(part for part in (
            str(row.field or "").strip(),
            str(row.asserted_value or "").strip(),
            str(row.source_label or "").strip(),
        ) if part)[:600]
        records.append({
            "source_type": "care_assertion",
            "source_id": str(row.id),
            "categories": categories,
            "description": description or str(row.source_text or "Care record")[:600],
            "event_time": event_time,
            "recorded_at": recorded_at,
            "source_status": str(row.assertion_status or "unknown"),
            "epistemic_state": str(row.epistemic_state or "unknown"),
        })
    return records


def select_cide_context_for_findings(
    records: list[dict[str, Any]],
    changes: list[Any],
    situation: Any | None,
    reference_time: datetime,
    patterns: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """Select nearby records, excluding the finding's own sources and avoiding causal claims."""
    targets: list[datetime] = []
    excluded_ids: set[str] = set()
    for change in changes:
        excluded_ids.update(str(value) for value in (getattr(change, "evidence_ids", None) or []) if value)
        target_count_before_change = len(targets)
        for field in ("comparison_window_start", "comparison_window_end"):
            value = _utc(getattr(change, field, None))
            if value is not None:
                targets.append(value)
        if len(targets) == target_count_before_change:
            value = _utc(getattr(change, "created_at", None))
            if value is not None:
                targets.append(value)
    for pattern in patterns or []:
        excluded_ids.update(str(value) for value in (getattr(pattern, "event_ids", None) or []) if value)
    if situation is not None:
        excluded_ids.update(str(value) for value in (getattr(situation, "signal_ids", None) or []) if value)
    if not targets and situation is not None:
        value = _utc(getattr(situation, "created_at", None))
        if value is not None:
            targets.append(value)
    if not targets:
        targets.append(_utc(reference_time) or datetime.now(timezone.utc))

    window = timedelta(days=CONTEXT_WINDOW_DAYS)
    selected: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for record in records:
        source_key = str(record.get("source_id"))
        if source_key in excluded_ids:
            continue
        event_time = _utc(record.get("event_time"))
        if event_time is None:
            continue
        nearest_target = min(targets, key=lambda target: abs(event_time - target))
        delta = event_time - nearest_target
        distance = abs(delta)
        if distance > window:
            continue
        key = (str(record.get("source_type")), source_key)
        if key in seen:
            continue
        seen.add(key)
        categories = list(record.get("categories") or [])
        category_label = ", ".join(categories)
        description = str(record.get("description") or "A care record")[:600]
        distance_days = round(distance.total_seconds() / 86400, 1)
        if distance_days < 1:
            relative_timing = "on the same day as this finding"
        else:
            relative_direction = "after" if delta.total_seconds() > 0 else "before"
            relative_timing = f"{distance_days:g} days {relative_direction} this finding"
        selected.append({
            "source_type": record["source_type"],
            "source_id": record["source_id"],
            "categories": categories,
            "description": description,
            "event_time": event_time.isoformat(),
            "recorded_at": record["recorded_at"].isoformat() if record.get("recorded_at") else None,
            "source_status": record.get("source_status"),
            "epistemic_state": record.get("epistemic_state"),
            "time_distance_days": distance_days,
            "relationship": "temporal_proximity_only",
            "interpretation": "This record is within the 30-day context window. No causal relationship is inferred.",
            "summary": (
                f"{category_label.capitalize()} record dated {relative_timing}: {description}. "
                "This may provide context, but timing alone does not show that it caused the change."
            ),
        })
    selected.sort(key=lambda item: (item["time_distance_days"], item["event_time"]))
    return selected[:MAX_CONTEXT_RECORDS_PER_DECISION]
