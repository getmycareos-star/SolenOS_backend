"""Canonical evidence lifecycle states excluded from current care assessments.

Historical records and their provenance remain queryable. These states only
prevent the source from supporting a current longitudinal or significance
conclusion.
"""

RETIRED_EVIDENCE_STATUSES = frozenset({
    "deleted_by_caregiver",
    "deleted",
    "invalidated",
    "superseded",
    "withdrawn",
    "rejected",
    "retracted",
    "archived",
    "historical",
    "historical_only",
    "blocked",
})


def latest_unique_rows_by_scope(rows, scope_fields, order_field):
    """Return a unique latest row per scope; ambiguous latest ties fail closed.

    Append-only review tables without a monotonic version cannot establish
    chronology when two decisions share the maximum timestamp. Record IDs are
    identifiers, not ordering evidence, and are deliberately never used as a
    tie-breaker.
    """
    from datetime import datetime, timezone

    grouped = {}
    ambiguous = set()
    for row in rows:
        scope = tuple(getattr(row, field, None) for field in scope_fields)
        if any(value is None or not str(value).strip() for value in scope):
            continue
        order_value = getattr(row, order_field, None)
        if order_value is None:
            ambiguous.add(scope)
            continue
        if isinstance(order_value, datetime):
            order_value = (
                order_value.replace(tzinfo=timezone.utc)
                if order_value.tzinfo is None
                else order_value.astimezone(timezone.utc)
            )
        grouped.setdefault(scope, []).append((order_value, row))

    latest = {}
    for scope, candidates in grouped.items():
        if scope in ambiguous:
            continue
        try:
            maximum = max(value for value, _ in candidates)
        except (TypeError, ValueError):
            ambiguous.add(scope)
            continue
        winners = [row for value, row in candidates if value == maximum]
        if len(winners) == 1:
            latest[scope] = winners[0]
        else:
            ambiguous.add(scope)
    return latest, ambiguous

def blocked_by_latest_source_reviews(rows, evidence_ids):
    """Return sources blocked by ambiguous or explicitly adverse latest reviews.

    Quality insufficiency and reliability contestation prevent a source from
    supporting current longitudinal conclusions. "Limited" quality and
    "unverified" confidence remain reported evidence, not verified evidence.
    """
    latest, ambiguous = latest_unique_rows_by_scope(
        rows, ("evidence_id", "review_type"), "created_at"
    )
    blocked = set()
    for evidence_id in {str(value) for value in evidence_ids if value}:
        for review_type in ("quality", "reliability"):
            key = (evidence_id, review_type)
            if key in ambiguous:
                blocked.add(evidence_id)
                continue
            review = latest.get(key)
            if review is None:
                continue
            outcome = str(getattr(review, "outcome", None) or "").strip().casefold()
            if (
                (review_type == "quality" and outcome == "insufficient")
                or (review_type == "reliability" and outcome == "contested")
            ):
                blocked.add(evidence_id)
    return blocked

