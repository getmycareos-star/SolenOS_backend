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
})
