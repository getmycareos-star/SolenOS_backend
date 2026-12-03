"""Canonical event and Quick Check-In care-area taxonomy.

These identifiers are the accepted input vocabulary at the API boundary.
Functional interpretation maps the same keys; it does not infer a domain from
free-text caregiver notes.
"""

QUICK_CHECK_IN_CARE_AREAS = frozenset({
    "sleep",
    "eating_and_drinking",
    "mobility",
    "mood_and_behavior",
    "communication",
    "daily_routine",
    "personal_care",
})

QUICK_CHECK_IN_COMPLETED_CARE_AREAS = frozenset({
    "meal_support",
    "personal_care",
    "mobility_support",
    "appointment_support",
    "other_care",
})

QUICK_CHECK_IN_FUNCTIONAL_DOMAINS = {
    "sleep": "sleep_daily_routine",
    "eating_and_drinking": "eating_drinking",
    "mobility": "mobility",
    "mood_and_behavior": "mood_behavior",
    "communication": "communication",
    "daily_routine": "daily_routine",
    "personal_care": "personal_care",
}

if set(QUICK_CHECK_IN_FUNCTIONAL_DOMAINS) != set(QUICK_CHECK_IN_CARE_AREAS):
    raise RuntimeError("Every accepted Quick Check-In care area must map to exactly one functional domain")
