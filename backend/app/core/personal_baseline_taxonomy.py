"""Canonical seven-dimension mapping for longitudinal personal monitoring.

This is a presentation/interpretation taxonomy only. It never changes the
underlying LCR subject_type, event type, assertions, or source evidence.
Unknown subject types remain unclassified instead of being guessed.
"""
import re

TAXONOMY_VERSION = "personal-monitoring-taxonomy.v4-personhood-namespaced-fields"

MONITORING_DIMENSIONS = (
    "physical_condition",
    "cognitive_memory",
    "mood_behaviour",
    "mobility",
    "daily_function_independence",
    "treatment_health",
    "lived_experience",
)

_ALIASES = {
    "physical_condition": {
        "physical", "physical_condition", "symptom", "symptoms", "pain",
        "discomfort", "sleep", "sleep_daily_routine", "sleep_disturbance",
        "appetite", "eating", "eating_and_drinking", "eating_drinking",
        "reduced_oral_intake", "swallowing_difficulty", "hydration",
        "nutrition", "fatigue", "breathing", "cough", "fever", "injury",
        "weight", "body_weight", "weight_measurement", "measured_weight",
        "fluid_intake", "water_intake", "food_intake", "meal_intake",
        "chewing_difficulty", "difficulty_eating", "difficulty_chewing",
        "difficulty_swallowing", "constipation", "bowel_movement",
        "bowel_habit", "stool", "abdominal_pain", "abdominal_discomfort",
        "nausea", "energy", "daily_energy", "low_energy", "reduced_energy",
        "tiredness", "lethargy", "daytime_fatigue", "sleep_duration",
        "sleep_quality", "night_waking", "nighttime_waking",
        "sleep_disruption", "daytime_sleep", "daytime_sleeping", "sleep_behaviour",
    },
    "cognitive_memory": {
        "cognitive", "cognition", "cognitive_memory", "memory", "confusion",
        "disorientation", "disorientation_daily_activities", "orientation",
        "recognition", "communication", "communication_difficulty",
        "speech_change", "word_finding", "comprehension",
        "confusion_disorientation", "repetitive_questions",
    },
    "mood_behaviour": {
        "mood", "mood_behaviour", "mood_behavior", "mood_and_behavior",
        "behaviour", "behavior", "anxiety", "agitation", "restlessness",
        "emotional_state", "hallucination", "paranoia", "distress",
        "wandering", "unsafe_wandering", "agitation", "anxiety_fear",
        "distress", "restlessness", "unusual_behaviour", "unusual_behavior",
        "social_withdrawal_or_change", "personal_care_resistance",
    },
    "mobility": {
        "mobility", "walking", "balance", "gait", "fall", "falls",
        "near_miss", "mobility_assistance_required",
        "transfer_assistance_required", "transfer", "stairs",
    },
    "daily_function_independence": {
        "daily_function", "daily_function_independence", "independence",
        "functional", "daily_activity", "activities_of_daily_living", "adl", "personal_care",
        "personal_care_assistance_required", "bathing",
        "bathing_assistance_required", "dressing",
        "dressing_assistance_required", "toileting", "hygiene",
        "eating_assistance_required", "drinking_assistance_required",
        "daily_routine", "daily_routines", "routine_disruption",
    },
    "treatment_health": {
        "treatment", "treatment_health", "medication", "medications",
        "medication_adherence", "medication_refusal",
        "medication_administration_assistance_required", "prescription",
        "dose", "therapy", "diagnosis", "hospital", "procedure",
        "clinical_review", "test_result",
    },
    "lived_experience": {
        "lived", "lived_experience", "social", "social_engagement",
        "social_withdrawal", "reduced_social_engagement", "relationship",
        "relationships", "environment", "participation", "interest",
        "hobby", "hobbies", "preference", "preferences", "activity", "activities",
        "daily_life", "community", "identity_individuality",
        "identity_and_individuality", "personal_priorities",
        "decision_participation", "voice_and_choice", "choice_and_expression",
        "daily_routines", "identity_individuality", "daily_routines",
        "personal_priorities", "decision_participation", "choice_and_expression",
        "expressed_wishes", "person_voice", "personal_values", "meaningful_activities",
        "communication_preferences", "life_story",
    },
}

_EVENT_ALIASES = {
    "fall": ("mobility",),
    "injury": ("physical_condition",),
    "mobility_assistance_required": ("mobility", "daily_function_independence"),
    "transfer_assistance_required": ("mobility", "daily_function_independence"),
    "eating_assistance_required": ("physical_condition", "daily_function_independence"),
    "drinking_assistance_required": ("physical_condition", "daily_function_independence"),
    "reduced_oral_intake": ("physical_condition",),
    "swallowing_difficulty": ("physical_condition", "daily_function_independence"),
    "personal_care_assistance_required": ("daily_function_independence",),
    "bathing_assistance_required": ("daily_function_independence",),
    "dressing_assistance_required": ("daily_function_independence",),
    "communication_difficulty": ("cognitive_memory",),
    "speech_change": ("cognitive_memory",),
    "sleep_disturbance": ("physical_condition",),
    "routine_disruption": ("daily_function_independence", "lived_experience"),
    "medication_administration_assistance_required": ("treatment_health", "daily_function_independence"),
    "medication_refusal": ("treatment_health",),
    "disorientation": ("cognitive_memory",),
    "orientation_assistance_required": ("cognitive_memory", "daily_function_independence"),
    "safety_incident": ("physical_condition",),
    "unsafe_wandering": ("mood_behaviour", "mobility"),
    "wandering": ("mood_behaviour", "mobility"),
    "social_withdrawal_or_change": ("mood_behaviour", "lived_experience"),
    "personal_care_resistance": ("mood_behaviour", "daily_function_independence"),
    "daily_routines": ("daily_function_independence", "lived_experience"),
    "near_miss": ("mobility",),
    "social_withdrawal": ("mood_behaviour", "lived_experience"),
    "reduced_social_engagement": ("lived_experience",),
}


def _key(value: object) -> str:
    raw = str(value or "").strip().casefold()
    raw = re.sub(r"^assertion:", "", raw)
    return re.sub(r"[^a-z0-9]+", "_", raw).strip("_")


_ALIAS_LOOKUP = {
    alias: dimension
    for dimension, aliases in _ALIASES.items()
    for alias in aliases
}


def monitoring_dimensions_for_subject(subject_type: object) -> list[str]:
    """Return canonical dimensions for a structured subject/event identifier."""
    key = _key(subject_type)
    if not key:
        return []
    if key in _EVENT_ALIASES:
        return list(_EVENT_ALIASES[key])
    mapped = _ALIAS_LOOKUP.get(key)
    if mapped:
        return [mapped]
    # Exact token matching supports namespaced values without substring guesses.
    tokens = set(key.split("_"))
    result = []
    for dimension, aliases in _ALIASES.items():
        # Match either a complete token or an exact namespaced suffix. This
        # supports fields such as care_plan.medication_refusal without
        # substring guesses (e.g. "activity" must not match "inactivity").
        if any(alias in tokens or key.endswith("_" + alias) for alias in aliases):
            result.append(dimension)
    return result


def monitoring_dimension_for_subject(subject_type: object) -> str | None:
    dimensions = monitoring_dimensions_for_subject(subject_type)
    return dimensions[0] if len(dimensions) == 1 else None
