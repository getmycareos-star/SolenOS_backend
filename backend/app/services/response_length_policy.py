"""Deterministic caregiver-response length contracts shared by Qwen workflows.

Targets guide generation. Hard maxima are enforced after generation and repair.
Critical safety responses are not shortened to meet a generic word count.
"""
from dataclasses import dataclass
import re


@dataclass(frozen=True)
class ResponseLengthPolicy:
    intent: str
    target_words: int | None
    max_words: int | None
    token_budget: int


_POLICIES = {
    "first_time_greeting": ResponseLengthPolicy("first_time_greeting", 25, 40, 112),
    "returning_greeting": ResponseLengthPolicy("returning_greeting", 30, 55, 160),
    "simple_acknowledgement": ResponseLengthPolicy("simple_acknowledgement", 10, 15, 64),
    "simple_factual_answer": ResponseLengthPolicy("simple_factual_answer", 35, 60, 192),
    "explanation": ResponseLengthPolicy("explanation", 100, 180, 448),
    "complex_care_history": ResponseLengthPolicy("complex_care_history", 150, 250, 768),
    "change_pattern": ResponseLengthPolicy("change_pattern", 120, 200, 640),
    "document_explanation": ResponseLengthPolicy("document_explanation", 100, 180, 512),
    "appointment_preparation": ResponseLengthPolicy("appointment_preparation", 150, 250, 768),
    "care_handoff": ResponseLengthPolicy("care_handoff", 150, 250, 768),
    "low_capacity_support": ResponseLengthPolicy("low_capacity_support", 35, 60, 192),
    "critical_safety": ResponseLengthPolicy("critical_safety", None, None, 1024),
}

_GREETING = re.compile(
    r"^(?:hi|hello|hey|hiya|howdy|good morning|good afternoon|good evening|good day|"
    r"how are you|how are you doing|how are you today|how're you|how'?s it going|what'?s up|yo|sup)(?: there)?(?: solenos)?(?: again)?[.!?]*$",
    re.I,
)
_ACK = re.compile(
    r"^(?:thanks|thank you|thank you so much|got it|okay|ok|understood|yes|no|"
    r"that helps|good night|goodbye|bye|see you)[.! ]*$",
    re.I,
)
_LOW_CAPACITY_SIGNAL = re.compile(
    r"\b(?:i(?:'m| am) (?:really |very |so )?(?:overwhelmed|exhausted|tired|worn out|drained|burnt out|burned out)|"
    r"i(?:'m| am) (?:really |very |so )?(?:angry|frustrated|sad|scared|frightened|afraid|lonely|upset) "
    r"(?:and|but) (?:really |very |so )?(?:overwhelmed|exhausted|tired|worn out|drained|burnt out|burned out)|"
    r"i feel (?:really |very |so )?(?:angry|frustrated|sad|scared|frightened|afraid|lonely|upset) "
    r"(?:and|but) (?:really |very |so )?(?:overwhelmed|exhausted|tired|worn out|drained|burnt out|burned out)|"
    r"i feel (?:really |very |so )?(?:overwhelmed|exhausted|tired|worn out|drained|burnt out|burned out)|"
    r"i (?:really )?(?:can't|cannot) (?:cope|continue|keep up|keep doing this|manage|do this anymore)|"
    r"i (?:need|want) (?:a break|a pause|to stop|to pause)|i just want a break|"
    r"i don't know what to do anymore|i don't even know what i'm supposed to do anymore|everything is too much|"
    r"please stop|stop for now|enough for now|not now|leave it for now|that's enough|"
    r"i don't want to talk(?: about this)?|i do not want to talk(?: about this)?|"
    r"i've had enough|i have had enough)\b",
    re.I,
)
_STANDALONE_LOW_CAPACITY = re.compile(
    r"^(?:really |very |so )?(?:overwhelmed|exhausted|tired|worn out|drained|burnt out|burned out|sad|angry|frustrated|furious|upset|lonely|scared|frightened|afraid)[.!?]*$",
    re.I,
)

def is_low_capacity_caregiver_message(message: str) -> bool:
    value = " ".join((message or "").casefold().split())
    if _LOW_CAPACITY_SIGNAL.search(value) or _STANDALONE_LOW_CAPACITY.fullmatch(value):
        return True

    # Crying alone does not automatically shorten a factual answer. When the
    # caregiver explicitly reports crying alongside a care recipient's emotional
    # change, however, the caregiver's own distress must be acknowledged.
    patient_emotional_context = re.search(
        r"\b(?:mum|mom|mother|dad|father|grandma|grandmother|grandpa|grandfather|"
        r"wife|husband|partner|he|she|they|the patient|care recipient)\b"
        r".{0,100}\b(?:sad|withdrawn|frightened|terrified|lonely|upset|distressed|"
        r"afraid|scared|anxious|panicking)\b",
        value,
    )
    caregiver_crying = re.search(
        r"\b(?:i(?:'ve| have) been crying|i(?:'m| am) crying|i cried)\b",
        value,
    )
    if patient_emotional_context and caregiver_crying:
        return True

    capacity_terms = r"(?:overwhelmed|exhausted|tired|worn out|drained|burnt out|burned out)"
    # A caregiver may explicitly share the care recipient's just-described
    # state without repeating the adjective ("Mum is exhausted, and I am too").
    # Attribute only first-person agreement, never the patient's statement alone.
    patient_capacity = re.search(
        rf"\b(?:mum|mom|mother|dad|father|grandma|grandmother|grandpa|grandfather|"
        rf"wife|husband|partner|he|she|they|the patient|care recipient)\b"
        rf".{{0,100}}\b{capacity_terms}\b",
        value,
    )
    if patient_capacity and re.search(
        r"\bi(?:'m| am) too\b|\bi feel the same\b",
        value[patient_capacity.end():],
    ):
        return True
    first_person = re.search(r"\bi(?:'m| am| feel)\b", value)
    if first_person is None:
        return False
    tail = value[first_person.end():]
    capacity = re.search(rf"\b{capacity_terms}\b", tail)
    if capacity is None:
        return False
    before_capacity = tail[:capacity.start()]
    if re.search(
        r"\b(?:mum|mom|mother|dad|father|grandma|grandmother|grandpa|grandfather|"
        r"wife|husband|partner|he|she|they|the patient|care recipient)\b",
        before_capacity,
    ):
        return False
    explicitly_negated = re.search(
        rf"\b(?:not|never|no longer)\s+(?:(?:really|very|so)\s+)?{capacity_terms}\b",
        tail,
    )
    return explicitly_negated is None

_SELF_HARM_CRITICAL = re.compile(
    r"\b(?:suicidal|suicide attempt|suicide plan|thinking about suicide|"
    r"trying to kill myself|kill myself|end my life|want to die|"
    r"i (?:don't|do not) want to live|i wish i (?:was|were) dead|"
    r"better off dead|no reason to live|life isn't worth living|"
    r"everyone would be better off without me|"
    r"(?:want|wants|wanted) to die|(?:want|wants|wanted) to kill (?:myself|himself|herself|themselves|themself)|"
    r"(?:thinking|talking) about suicide|"
    r"(?:said|says|told me) (?:he|she|they) (?:want|wants|wanted) to die|"
    r"(?:wish|wishes|wished) (?:he|she|they) (?:was|were) dead|"
    r"hurt myself|harm myself|(?:hurting|harming) (?:himself|herself|themselves|themself)|"
    r"self[- ]harm|can't keep myself safe|cannot keep myself safe|"
    r"can't keep (?:himself|herself|themselves|themself) safe|cannot keep (?:himself|herself|themselves|themself) safe|"
    r"i can't go on|i cannot go on|"
    r"might hurt (?:myself|someone|him|her|them)|"
    r"afraid i might hurt (?:myself|someone|him|her|them))\b",
    re.I,
)


_CRITICAL = re.compile(
    r"\b(?:not breathing|trouble breathing|can't breathe|cannot breathe|unresponsive|"
    r"unconscious|stroke symptoms|face drooping|(?:her|his|their|the|mum's|mom's|dad's) face(?: is| has become| looks)? drooping(?: on one side)?|possible stroke|suspected stroke|"
    r"having a stroke|signs of stroke|sudden weakness|slurred speech|speech is slurred|"
    r"(?:speech|words|talking)\b.{0,35}\b(?:suddenly )?(?:became|becomes|is|was|sounds?)?\s*slurred|"
    r"sudden confusion|suddenly confused|suddenly (?:became|got) confused|"
    r"sudden vision loss|cannot see out of one eye|can't see out of one eye|"
    r"one[- ]sided weakness|weakness on one side|numbness on one side|"
    r"sudden numbness|one side of (?:the |her |his |their )?face(?: is| has become| looks)? drooping|"
    r"chest pain with difficulty breathing|"
    r"severe chest pain|new chest pain|chest pain now|having chest pain|"
    r"heart attack symptoms|possible heart attack|suspected heart attack|having a heart attack|"
    r"severe bleeding|heavy bleeding|is choking|currently choking|choking now|"
    r"having a seizure|seizure right now|ongoing seizure|is seizing|repeated seizures|"
    r"possible overdose|suspected overdose|overdosed|took too much|poisoning|"
    r"suicidal|suicide attempt|trying to kill myself|self[- ]harm|immediate danger|"
    r"life[- ]threatening|collapsed|cannot wake|can't wake|not waking up|"
    r"blue lips|gasping|anaphylaxis|severe allergic reaction)\b",
    re.I,
)

# A non-emergency acute-change signal requires all three independent elements:
# a recent time reference, an explicit departure from baseline, and a concrete
# cognitive/behavioural/mobility or basic-function change. It routes to prompt
# clinician assessment, not emergency services and not a diagnosis.
_ACUTE_CHANGE_RECENT = re.compile(
    r"\b(?:today|this morning|yesterday|last night|overnight|"
    r"since yesterday|since last night|since this morning|"
    r"in the last 24 hours|over the last day|over the past day|recently|new confusion)\b",
    re.I,
)
_ACUTE_CHANGE_BASELINE = re.compile(
    r"\b(?:(?:not|was not|wasn't) (?:herself|himself|themselves)|"
    r"not (?:her|his|their) usual self|"
    r"different (?:from|to) (?:her|his|their|the) usual|"
    r"unlike (?:her|his|their) usual|"
    r"was (?:fine|normal|herself|himself) last week|"
    r"fine last week|new change|change from (?:her|his|their|the) usual|"
    r"seems different|seemed different|this seems different|new confusion|"
    r"more confused than (?:usual|normal)|more disoriented than (?:usual|normal)|"
    r"not acting like (?:herself|himself|themselves))\b",
    re.I,
)
_ACUTE_CHANGE_FEATURE = re.compile(
    r"\b(?:confus(?:ed|ion)|disorient(?:ed|ation)|"
    r"asking (?:where|who)|kept asking (?:where|who)|"
    r"wandering|trying to (?:leave|go outside)|"
    r"walk(?:ing)? (?:much |more )?slow(?:er|ly)|slower walking|"
    r"new (?:difficulty|problem) walking|"
    r"barely slept|slept very little|sleep(?:ing)? much less|"
    r"not eating|eating much less|refus(?:ed|ing) (?:food|to eat)|"
    r"new behaviour change|new behavior change)\b",
    re.I,
)
_APPOINTMENT = re.compile(
    r"\b(?:prepare|preparing|preparation)\b.{0,80}\b(?:appointment|doctor visit|clinic visit|visit)\b|"
    r"\b(?:appointment|doctor visit|clinic visit)\b.{0,80}\b(?:prep|preparing|preparation|briefing)\b|"
    r"\bquestions?\b.{0,60}\b(?:for|to ask)\s+(?:the\s+)?doctor\b",
    re.I,
)
_HANDOFF = re.compile(
    r"\b(?:handoff|hand-off|shift change|update the next caregiver|share with the next caregiver)\b",
    re.I,
)
_DOCUMENT = re.compile(
    r"\b(?:document|discharge summary|letter|medical record|uploaded file|attachment)\b",
    re.I,
)
_PATTERN = re.compile(
    r"\b(?:trend|pattern|over time|changed|change|worse|worsening|improved|decline|"
    r"increased|decreased|more often|less often)\b",
    re.I,
)
_COMPLEX_HISTORY = re.compile(
    r"\b(?:full history|complete history|care journey|timeline|everything that happened|"
    r"over the last|over the past|across the last|compare .* records|multiple events)\b",
    re.I,
)
_EXPLANATION = re.compile(
    r"\b(?:explain|why|how does|what does .* mean|help me understand|what should i know)\b",
    re.I,
)


def is_self_harm_safety_message(message: str) -> bool:
    """Recognize explicit and indirect self-harm, suicide, and imminent harm language."""
    return bool(_SELF_HARM_CRITICAL.search(message or ""))


def is_critical_safety_message(message: str) -> bool:
    """Shared deterministic emergency classifier for response policy and Companion."""
    value = message or ""
    return bool(_CRITICAL.search(value) or _SELF_HARM_CRITICAL.search(value))


def is_acute_change_safety_message(message: str) -> bool:
    """Detect a recent, baseline-departing care change that warrants prompt assessment.

    This is intentionally not an emergency classifier. It requires a recent
    reference, an explicit baseline comparison, and a concrete change signal.
    """
    value = " ".join((message or "").casefold().split())
    if not value or is_critical_safety_message(value):
        return False
    return bool(
        _ACUTE_CHANGE_RECENT.search(value)
        and _ACUTE_CHANGE_BASELINE.search(value)
        and _ACUTE_CHANGE_FEATURE.search(value)
    )


def is_greeting_message(message: str) -> bool:
    """Shared exact-match greeting detector; emotional messages are not greetings."""
    value = re.sub(r"[.!?,;:]+", " ", (message or "").casefold().strip())
    value = " ".join(value.split())
    return bool(_GREETING.fullmatch(value))


def resolve_response_length_policy(
    message: str,
    caregiver_stage: str | None = None,
    *,
    intent_hint: str | None = None,
    critical_safety: bool = False,
) -> ResponseLengthPolicy:
    """Resolve the contract without spending another model call on classification.

    Existing deterministic urgency checks can set critical_safety. Explicit
    workflow callers should pass intent_hint rather than rely on prompt keywords.
    """
    if critical_safety:
        return _POLICIES["critical_safety"]

    value = " ".join((message or "").casefold().split())
    if is_critical_safety_message(value) or is_acute_change_safety_message(value):
        return _POLICIES["critical_safety"]
    # Emotion and capacity are separate. Sadness, grief, fear, anger, or
    # loneliness alone must not shorten an answer the caregiver explicitly wants.
    # Only explicit overload, inability to continue, or a request to pause selects
    # the low-capacity response budget.
    if is_low_capacity_caregiver_message(value):
        return _POLICIES["low_capacity_support"]

    if intent_hint:
        normalized_hint = intent_hint.strip().casefold()
        if normalized_hint not in _POLICIES:
            raise ValueError(f"Unsupported response-length intent hint: {intent_hint}")
        return _POLICIES[normalized_hint]

    # Acknowledgements (including goodbye) must not enter the orientation path.
    if _ACK.fullmatch(value):
        return _POLICIES["simple_acknowledgement"]
    if is_greeting_message(value):
        if caregiver_stage == "returning":
            return _POLICIES["returning_greeting"]
        return _POLICIES["first_time_greeting"]

    if _APPOINTMENT.search(value):
        return _POLICIES["appointment_preparation"]
    if _HANDOFF.search(value):
        return _POLICIES["care_handoff"]
    if _DOCUMENT.search(value):
        return _POLICIES["document_explanation"]
    if _COMPLEX_HISTORY.search(value):
        return _POLICIES["complex_care_history"]
    if _PATTERN.search(value):
        return _POLICIES["change_pattern"]
    if _EXPLANATION.search(value):
        return _POLICIES["explanation"]
    if len(value.split()) <= 12 and re.search(
        r"\b(?:when|where|which|who|what time|how many|is|are|was|were)\b", value
    ):
        return _POLICIES["simple_factual_answer"]
    return _POLICIES["explanation"]


_WORKFLOW_INTENT_HINTS: dict[str, str | None] = {
    "daily_capture": "explanation",
    "add_record": "explanation",
    "document": "document_explanation",
    "living_care_record": "complex_care_history",
    "care_history_search": "complex_care_history",
    "care_situation_change": "change_pattern",
    "delta_engine": "change_pattern",
    "evidence_provenance": "explanation",
    "uncertainty_contradictions": "complex_care_history",
    "returning_caregiver": "change_pattern",
    "appointment": "appointment_preparation",
    "after_appointment": "appointment_preparation",
    "handoff": "care_handoff",
    "professional_summary": "complex_care_history",
    "open_loops": "explanation",
    "two_week_review": "change_pattern",
    "decision_outcome": "explanation",
    "medication_day": "explanation",
    "reminders_notifications": "simple_factual_answer",
    "care_coordination": "care_handoff",
    "companion": None,
    "caregiver_feedback": "explanation",
    "sharing_export": "care_handoff",
    "roles_access": "simple_factual_answer",
    "account_recovery": "simple_factual_answer",
    "settings_security": "simple_factual_answer",
    "record_lifecycle": "simple_factual_answer",
    "offline_sync": "simple_factual_answer",
    "ai_reliability": "simple_factual_answer",
    "audit_review": "complex_care_history",
    "care_transition": "care_handoff",
    "incident_follow_through": "complex_care_history",
    "emergency_readiness": "complex_care_history",
    "care_coverage_gap": "change_pattern",
    "care_instruction_change_tracker": "change_pattern",
    "critical_information_completeness": "complex_care_history",
    "personal_preferences_distress_context": "explanation",
    "caregiver_strain_support": "low_capacity_support",
    "document_validity_renewal": "document_explanation",
}


def resolve_workflow_response_length_policy(
    workflow: str,
    message: str,
    caregiver_stage: str | None = None,
    *,
    critical_safety: bool = False,
) -> ResponseLengthPolicy:
    """Resolve a workflow-specific contract without another model classification call."""
    if workflow not in _WORKFLOW_INTENT_HINTS:
        raise ValueError(f"Unsupported Qwen response-length workflow: {workflow}")
    return resolve_response_length_policy(
        message,
        caregiver_stage=caregiver_stage,
        intent_hint=_WORKFLOW_INTENT_HINTS[workflow],
        critical_safety=critical_safety,
    )


def count_response_words(text: str) -> int:
    # Count natural-language words while keeping contractions and hyphenated
    # compounds intact. Em dashes and surrounding punctuation separate words.
    return len(re.findall(r"[\w]+(?:['’][\w]+)*(?:-[\w]+(?:['’][\w]+)*)*", text or "", re.UNICODE))




def resolve_companion_response_strategy(
    policy: ResponseLengthPolicy,
    caregiver_understanding: dict | None = None,
    *,
    interaction_signals=(),
    interaction_mode: str = "answer",
    question_budget: int = 1,
    sentence_limit: int | None = None,
    communication_style: str | None = None,
) -> dict:
    """Resolve a deterministic, provider-neutral Companion response contract.

    Inputs are limited to explicit caregiver-selected preferences, structured
    voluntary reports, and turn-local interaction signals. No emotion or
    capacity is inferred from product activity or silence.
    """
    understanding = caregiver_understanding if isinstance(caregiver_understanding, dict) else {}
    preferences = understanding.get("caregiver_selected_preferences")
    preferences = preferences if isinstance(preferences, dict) else {}
    adaptation = understanding.get("response_adaptation")
    adaptation = adaptation if isinstance(adaptation, dict) else {}
    capacity = understanding.get("structured_capacity_report")
    capacity = capacity if isinstance(capacity, dict) else {}
    assessment = understanding.get("structured_capacity_assessment")
    assessment = assessment if isinstance(assessment, dict) else {}

    signals = {str(item) for item in interaction_signals if isinstance(item, str)}
    mode = str(interaction_mode or "answer")
    critical = policy.intent == "critical_safety" or mode == "emergency" or "critical_safety" in signals
    pause = mode == "pause" or "pause" in signals
    current_low_capacity = (
        policy.intent == "low_capacity_support"
        or "low_capacity" in signals
        or pause
    )

    selected_length = preferences.get("response_length")
    if selected_length not in {"short", "standard", "expanded"}:
        selected_length = adaptation.get("response_length")
    if selected_length not in {"short", "standard", "expanded"}:
        selected_length = (
            "short" if communication_style == "concise"
            else "expanded" if communication_style == "detailed"
            else "standard"
        )

    reduced_load = bool(not critical and (
        adaptation.get("interaction_mode") == "reduced_load"
        or preferences.get("interaction_density") == "reduced"
        or capacity.get("capacity") in {"limited", "very_limited"}
        or current_low_capacity
    ))
    adjusted = policy
    if not critical and policy.max_words is not None:
        if selected_length == "short":
            adjusted = replace(
                adjusted,
                target_words=min(adjusted.target_words or 70, 70),
                max_words=min(adjusted.max_words, 110),
                token_budget=min(adjusted.token_budget, 384),
            )
        elif (
            selected_length == "expanded"
            and not current_low_capacity
            and adjusted.intent in {
                "explanation", "complex_care_history", "change_pattern",
                "document_explanation", "appointment_preparation", "care_handoff",
            }
        ):
            adjusted = replace(
                adjusted,
                target_words=min(max(adjusted.target_words or 150, 150), 220),
                max_words=min(max(adjusted.max_words, 240), 300),
                token_budget=min(max(adjusted.token_budget, 640), 896),
            )
        if current_low_capacity:
            adjusted = replace(
                adjusted,
                target_words=min(adjusted.target_words or 50, 50),
                max_words=min(adjusted.max_words, 80),
                token_budget=min(adjusted.token_budget, 256),
            )

    max_questions = 0 if critical or pause else max(0, min(int(question_budget), 1))
    max_sentences = (
        None if critical else
        max(1, min(int(sentence_limit), 2))
        if isinstance(sentence_limit, int) and not isinstance(sentence_limit, bool)
        else 2 if current_low_capacity else None
    )
    max_list_items = None if critical else 0 if pause else 2 if reduced_load else 5
    max_optional_steps = None if critical else 0 if pause else 1 if reduced_load else 2
    information_need = adaptation.get("offer_explanation_when_information_need_reported") is True
    practical_support_relevant = adaptation.get("consider_optional_practical_support") is True
    return {
        "mode": mode,
        "length_policy": adjusted,
        "length_preference": selected_length,
        "interaction_density": "reduced" if reduced_load else "standard",
        "max_questions": max_questions,
        "max_sentences": max_sentences,
        "max_list_items": max_list_items,
        "max_optional_steps": max_optional_steps,
        "no_forced_workflow": bool(not critical and (
            pause or current_low_capacity or reduced_load
            or mode in {"listen", "acknowledge_positive"}
            or "fear_or_uncertainty" in signals
        )),
        "acknowledge_specific_expression_first": bool(not critical and signals & {
            "grief", "self_blame", "loneliness", "anger", "distress", "positive_moment", "low_capacity",
        }),
        "explain_known_unknown_before_next_steps": bool(
            not critical and (information_need or "fear_or_uncertainty" in signals)
        ),
        "consider_optional_practical_support": bool(not critical and practical_support_relevant),
        "continuity_repair_before_reasking": mode == "continuity_repair",
        "correction_must_not_claim_lcr_change": mode == "correction",
        "positive_moment_must_not_imply_recovery": mode == "acknowledge_positive",
        "capacity_source": capacity.get("source", "not_reported"),
        "capacity_assessment_state": assessment.get("state"),
        "capacity_assessment_is_diagnostic": False,
        "current_turn_capacity_override": current_low_capacity,
        "critical_safety_budget_immutable": critical,
        "lcr_write_permitted": False,
        "conversation_text_is_lcr_evidence": False,
    }


def response_strategy_violations(text: str, strategy: dict | None) -> list[str]:
    """Enforce deterministic question and list-density limits without truncation."""
    if not isinstance(text, str) or not text.strip() or not isinstance(strategy, dict):
        return []
    violations = []
    max_questions = strategy.get("max_questions", 1)
    if isinstance(max_questions, int) and text.count("?") > max_questions:
        violations.append("question_budget_exceeded")
    max_sentences = strategy.get("max_sentences")
    if isinstance(max_sentences, int) and not isinstance(max_sentences, bool):
        sentence_text = re.sub(
            r"\b(?:Mr|Mrs|Ms|Dr|Prof|St|vs|etc)\.",
            lambda match: match.group(0).replace(".", "§"),
            text,
            flags=re.I,
        )
        sentence_count = len(re.findall(r"[.!?](?:[\"'”’)]*)?(?=\s|$)", sentence_text))
        if sentence_count > max_sentences:
            violations.append("sentence_budget_exceeded")
    if strategy.get("mode") == "pause":
        reopens_workflow = bool(re.search(
            r"\b(?:checklist|reminder|schedule|plan|next steps?|to-do|task list)\b"
            r"|\b(?:would you like|do you want|let me know if|"
            r"i can (?:help|make|create|set up)|when you're ready we can)\b",
            text,
            flags=re.I,
        ))
        if reopens_workflow:
            violations.append("pause_reopens_workflow")
    list_items = len(re.findall(r"(?m)^\s*(?:[-*•]|\d+[.)])\s+", text))
    max_list_items = strategy.get("max_list_items", 5)
    if isinstance(max_list_items, int) and list_items > max_list_items:
        violations.append("list_density_exceeded")
    return violations


def render_companion_response_strategy(strategy: dict | None) -> str:
    """Render backend-selected interaction constraints for any model provider."""
    if not isinstance(strategy, dict):
        return ""
    instructions = [
        f"Interaction mode: {strategy.get('mode', 'answer')}.",
        f"Ask no more than {strategy.get('max_questions', 1)} question(s).",
    ]
    if strategy.get("critical_safety_budget_immutable"):
        instructions.append(
            "Critical safety takes precedence over every presentation preference; do not omit necessary safety information, direct actions, or escalation guidance."
        )
    if isinstance(strategy.get("max_sentences"), int):
        instructions.append(f"Use no more than {strategy['max_sentences']} sentences.")
    if isinstance(strategy.get("max_list_items"), int):
        instructions.append(f"Use no more than {strategy['max_list_items']} list items.")
    if isinstance(strategy.get("max_optional_steps"), int):
        instructions.append(f"Offer no more than {strategy['max_optional_steps']} optional next step(s).")
    if strategy.get("acknowledge_specific_expression_first"):
        instructions.append("Acknowledge the caregiver's specific expressed concern before advice; never invent feelings.")
    if strategy.get("explain_known_unknown_before_next_steps"):
        instructions.append("Separate what is known, unknown, and worth clarifying before suggesting next steps.")
    if strategy.get("continuity_repair_before_reasking"):
        instructions.append("Use retrieved caregiver-authored history to repair continuity before asking the caregiver to repeat information.")
    if strategy.get("correction_must_not_claim_lcr_change"):
        instructions.append("Acknowledge the correction; never claim the permanent care record changed unless a governed backend workflow confirms it.")
    if strategy.get("positive_moment_must_not_imply_recovery"):
        instructions.append("Acknowledge the positive moment proportionately; do not infer recovery or sustained improvement.")
    if strategy.get("no_forced_workflow"):
        instructions.append("Do not force a checklist, reminder, care workflow, or multi-step plan.")
    if strategy.get("consider_optional_practical_support"):
        instructions.append("Offer at most one optional practical support route only when it directly fits the caregiver's request.")
    if strategy.get("capacity_source") not in {None, "not_reported"}:
        instructions.append("Capacity information is a voluntary caregiver report, not a diagnosis or objective workload measurement.")
    instructions.append("This strategy is response policy, not care evidence; ordinary conversation cannot write the LCR.")
    return " ".join(instructions)


def response_exceeds_hard_maximum(text: str, policy: ResponseLengthPolicy) -> bool:
    return policy.max_words is not None and count_response_words(text) > policy.max_words
