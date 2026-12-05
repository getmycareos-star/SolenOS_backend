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

# Exact structured event identifiers used for functional-impact assessment.
# Keep this registry beside the API's accepted care-area taxonomy so event
# ingestion and significance interpretation have one reviewable vocabulary.
FUNCTIONAL_EVENT_DOMAINS = {
    "fall": "mobility",
    "injury": "safety",
    "mobility_assistance_required": "mobility",
    "transfer_assistance_required": "mobility",
    "eating_assistance_required": "eating_drinking",
    "drinking_assistance_required": "eating_drinking",
    "reduced_oral_intake": "eating_drinking",
    "swallowing_difficulty": "eating_drinking",
    "personal_care_assistance_required": "personal_care",
    "bathing_assistance_required": "personal_care",
    "dressing_assistance_required": "personal_care",
    "communication_difficulty": "communication",
    "speech_change": "communication",
    "sleep_disturbance": "sleep_daily_routine",
    "routine_disruption": "sleep_daily_routine",
    "medication_administration_assistance_required": "medication",
    "medication_refusal": "medication",
    "disorientation": "orientation_daily_activities",
    "orientation_assistance_required": "orientation_daily_activities",
    "safety_incident": "safety",
    "unsafe_wandering": "safety",
    "near_miss": "safety",
    "social_withdrawal": "social_engagement",
    "reduced_social_engagement": "social_engagement",
}
FUNCTIONAL_EVENT_TYPES = frozenset(FUNCTIONAL_EVENT_DOMAINS)
FUNCTIONAL_DOMAIN_REGISTRY_VERSION = "functional-care-domains-v2"

# Canonical functional domain vocabulary shared by event-based significance
# and structured Quick Check-In capture. Domains are not interchangeable with
# raw event identifiers; each source taxonomy maps explicitly into this set.
FUNCTIONAL_DOMAINS = frozenset({
    "mobility",
    "safety",
    "eating_drinking",
    "personal_care",
    "communication",
    "sleep_daily_routine",
    "medication",
    "orientation_daily_activities",
    "social_engagement",
    "mood_behavior",
    "daily_routine",
})

if not set(FUNCTIONAL_EVENT_DOMAINS.values()).issubset(FUNCTIONAL_DOMAINS):
    raise RuntimeError("Every functional event type must map to a registered functional domain")
if not set(QUICK_CHECK_IN_FUNCTIONAL_DOMAINS.values()).issubset(FUNCTIONAL_DOMAINS):
    raise RuntimeError("Every Quick Check-In care area must map to a registered functional domain")

