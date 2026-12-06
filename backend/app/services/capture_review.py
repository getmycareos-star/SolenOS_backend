"""Persist source-linked Daily Care extraction and safe, non-authoritative observations."""
from __future__ import annotations

import json
import math
import re
from decimal import Decimal, InvalidOperation
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.models.capture_analysis import CaptureAnalysis
from app.models.care import CareEvent, Caregiver, Evidence
from app.models.care_continuity import EvidenceObservation


def persist_capture_analysis(
    db: Session,
    *,
    person_id: str,
    caregiver_id: str,
    source_event_id: str | None,
    source_evidence_id: str | None,
    source_text: str,
    extraction_status: str,
    candidates: dict[str, Any] | None,
    execution_status: dict[str, str] | None = None,
    commit: bool = True,
) -> CaptureAnalysis:
    """Persist the source-linked extraction and review state without writing LCR facts."""
    analysis = CaptureAnalysis(
        person_id=person_id,
        caregiver_id=caregiver_id,
        source_event_id=source_event_id,
        source_evidence_id=source_evidence_id,
        source_text=source_text,
        extraction_status=extraction_status,
        candidates=candidates,
        review_history=[],
        execution_status=execution_status,
    )
    db.add(analysis)
    db.flush()
    if commit:
        db.commit()
    db.refresh(analysis)
    return analysis


_TIME_REFERENCE = re.compile(
    r"\b(last night|yesterday evening|yesterday morning|yesterday|this morning|"
    r"this afternoon|this evening|tonight|today|now|at breakfast|at lunch|at dinner)\b",
    re.IGNORECASE,
)
_HEDGE_REFERENCE = re.compile(
    r"\b(seem(?:s|ed)?|appear(?:s|ed)?|possibly|maybe|might be|may be|might|may have|could have|"
    r"nothing unusual|nothing out of the ordinary|no unusual changes?|i think|"
    r"i believe|not sure|can't remember|cannot remember|don't remember)\b",
    re.IGNORECASE,
)

_CLAUSE_BOUNDARY = re.compile(r"\b(and|but|or|however|although|yet)\b|[,.;!?]", re.IGNORECASE)


def _source_hedge_for_observation(quote: str, observation: str):
    """Use only a hedge in the same clause as the extracted observation."""
    observation_match = re.search(re.escape(observation), quote, re.IGNORECASE)
    if observation_match is None:
        return _HEDGE_REFERENCE.search(observation)
    start, end = observation_match.span()
    eligible = []
    for marker in _HEDGE_REFERENCE.finditer(quote):
        if marker.end() <= start:
            gap = quote[marker.end():start]
        elif marker.start() >= end:
            gap = quote[end:marker.start()]
        else:
            gap = ""
        if not _CLAUSE_BOUNDARY.search(gap):
            eligible.append((abs(marker.start() - start), marker))
    return min(eligible, key=lambda item: item[0])[1] if eligible else None

def _source_time_for_observation(quote: str, observation: str):
    """Use only a time reference in the same clause as the extracted observation."""
    observation_match = re.search(re.escape(observation), quote, re.IGNORECASE)
    if observation_match is None:
        return None
    start, end = observation_match.span()
    eligible = []
    for marker in _TIME_REFERENCE.finditer(quote):
        if marker.start() >= start and marker.end() <= end:
            return marker
        if marker.end() <= start:
            gap = quote[marker.end():start]
        elif marker.start() >= end:
            gap = quote[end:marker.start()]
        else:
            gap = ""
        if not _CLAUSE_BOUNDARY.search(gap):
            eligible.append((abs(marker.start() - start), marker))
    return min(eligible, key=lambda item: item[0])[1] if eligible else None


_DAILY_CLAUSE_VERB = re.compile(
    r"\b(?:is|am|are|was|were|has|have|had|do|does|did|can|could|will|would|"
    r"should|might|may|must|slept|sleep|woke|wake|ate|eat|drank|drink|took|take|"
    r"refused|refuse|seemed|seem|felt|feel|fell|fall|walked|walk|uses|use|"
    r"needed|need|became|become|stayed|stay|rested|rest|reported|report|"
    r"noticed|notice|appeared|appear|looked|look|changed|change|started|start|"
    r"stopped|stop|missed|miss|forgot|forget|remembered|remember|"
    r"complained|complain|asked|ask|called|call|went|go|arrived|arrive)\b|"
    r"\b\w+(?:ed|ing)\b",
    re.IGNORECASE,
)
_DAILY_CLAUSE_SUBJECT = re.compile(
    r"^\s*((?:[Tt]he\s+)?(?:patient|caregiver|doctor|nurse|care staff)|"
    r"(?:[Mm]y\s+)?(?:mother|father)|[Mm]um|[Mm]om|[Dd]ad|"
    r"[Ss]he|[Hh]e|[Tt]hey|[Ww]e|[Ii]|"
    r"[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\b"
)


def supplement_source_grounded_daily_observations(
    source_text: str,
    candidates: dict[str, Any] | None,
) -> dict[str, Any]:
    """Recover omitted independent 'and' clauses without inventing source wording.

    The model remains useful for extraction, but it is not allowed to silently
    collapse a sentence containing multiple independently stated actions into
    one finding. Every supplemental observation is an exact source substring,
    retains its complete sentence as provenance, and inherits only an explicit
    subject already present in that sentence.
    """
    if not isinstance(candidates, dict):
        return {"observations": [], "open_questions": []}
    raw_observations = candidates.get("observations")
    observations = [
        dict(item) for item in raw_observations
        if isinstance(item, dict)
    ] if isinstance(raw_observations, list) else []
    for match in re.finditer(r"[^.!?;\n]+(?:[.!?;]+|$)", source_text or ""):
        sentence = match.group(0).strip()
        clauses = [part.strip() for part in re.split(r"\s+and\s+", sentence, flags=re.IGNORECASE)]
        valid_clauses = [
            part for part in clauses
            if len(re.findall(r"[A-Za-z0-9']+", part)) >= 2 and _DAILY_CLAUSE_VERB.search(part)
        ]
        if len(valid_clauses) < 2:
            continue

        sentence_subject = _DAILY_CLAUSE_SUBJECT.match(valid_clauses[0])
        inherited_subject = sentence_subject.group(1).strip() if sentence_subject else None
        if not inherited_subject:
            continue

        # A whole-sentence model candidate is less useful than the distinct,
        # independently traceable clauses. Replace only that exact collapse.
        observations = [
            item for item in observations
            if not (
                str(item.get("observation") or "").strip().rstrip(".!?;").casefold()
                == sentence.rstrip(".!?;").casefold()
                and str(item.get("source_quote") or "").strip() == sentence
            )
        ]
        existing_values = {
            str(item.get("observation") or "").strip().casefold()
            for item in observations
            if isinstance(item.get("observation"), str)
            and isinstance(item.get("source_quote"), str)
            and (
                item["source_quote"].strip() in sentence
                or sentence in item["source_quote"].strip()
            )
        }
        for clause in valid_clauses:
            subject_match = _DAILY_CLAUSE_SUBJECT.match(clause)
            subject = subject_match.group(1).strip() if subject_match else inherited_subject
            observation = clause.strip()
            key = observation.casefold()
            if any(existing and (existing in key or key in existing) for existing in existing_values):
                continue
            if observation not in sentence or subject.casefold() not in sentence.casefold():
                continue
            observations.append({
                "subject": subject,
                "observation": observation,
                "source_quote": sentence,
                "extraction_origin": "deterministic_exact_clause_supplement",
            })
            existing_values.add(key)
            inherited_subject = subject

    result = dict(candidates)
    result["observations"] = observations[:12]
    if not isinstance(result.get("open_questions"), list):
        result["open_questions"] = []
    return result


def normalize_source_grounded_functional_detail(
    *,
    source_text: str,
    observation_text: str,
) -> dict[str, Any] | None:
    """Extract only explicit activity/assistance statements from an exact source span.

    This is intentionally conservative: non-performance, refusal, diagnosis,
    or generic mentions of an activity do not establish functional ability.
    """
    source = " ".join(str(source_text or "").split())
    observation = " ".join(str(observation_text or "").split())
    if not source or not observation or re.search(re.escape(observation), source, re.IGNORECASE) is None:
        return None

    activities = {
        "bathing": r"\b(?:bathing|bathe|bath|showering|shower|washing|wash herself|wash himself|personal hygiene|brushing (?:her|his|their) teeth|brush (?:her|his|their) teeth|oral hygiene|grooming)\b",
        "dressing": r"\b(?:dressing|dress herself|dress himself|get dressed|get herself dressed|get himself dressed|getting dressed|put on (?:her|his|their) clothes)\b",
        "eating": r"\b(?:eating|eat|feeding|feed herself|feed himself|using utensils|use utensils|swallowing)\b",
        "mobility": r"\b(?:walking|walk|standing|stand|transferring|transfer|getting out of bed|getting up|moving around|stairs)\b",
        "communication": r"\b(?:communicating|communication|speaking|speak|understanding instructions|expressing (?:her|his|their) needs)\b",
        "toileting": r"\b(?:toileting|toilet|using the bathroom|use the bathroom|continence)\b",
        "familiar_activities": r"\b(?:folding laundry|preparing tea|making tea|cooking|familiar household activity|household task)\b",
        "daily_routines": r"\b(?:daily routine|routine|sequencing|following the steps|remembering the steps)\b",
        "medication_management": r"\b(?:medication|medicine|pills|tablets)\b",
        "safety_awareness": r"\b(?:safety awareness|hazard awareness|recognising danger|recognizing danger)\b",
    }
    activity = next(
        (name for name, pattern in activities.items() if re.search(pattern, observation, re.IGNORECASE)),
        None,
    )
    if activity is None:
        return None

    text = observation.casefold()
    functional_context: dict[str, str] = {}
    attribute_suffix = None
    normalized_value = None

    # Explicit statements about the person's ability take precedence over
    # assistance supplied by a caregiver. A negated ability statement must
    # never be mistaken for a positive independent observation.
    ability_negated = bool(re.search(
        r"\b(?:not independent|is not independent|isn't independent|no longer independent|"
        r"cannot .*? independently|can't .*? independently|unable to .*? independently)\b",
        text,
    ))
    if not ability_negated and re.search(r"\b(?:independent(?:ly)? with difficulty|with difficulty but (?:did it|completed it) (?:alone|independently))\b", text):
        attribute_suffix = "ability"
        normalized_value = "independent_with_difficulty"
        functional_context["demonstrated_ability"] = normalized_value
    elif not ability_negated and re.search(r"\b(?:independent(?:ly)?|without (?:any )?(?:help|assistance)|does not need help|doesn't need help|no assistance required)\b", text):
        attribute_suffix = "ability"
        normalized_value = "independent"
        functional_context["demonstrated_ability"] = normalized_value
    else:
        required_patterns = (
            ("fully_dependent", r"\b(?:fully dependent|totally dependent|requires total assistance|needs total assistance|total assist(?:ance)?|dependent for (?:all|every) (?:steps|activities))\b"),
            ("substantial_assistance", r"\b(?:needs substantial assistance|requires substantial assistance|maximum assistance|max assist|caregiver does most of the|caregiver performs most of the)\b"),
            ("partial_physical_assistance", r"\b(?:needs physical help|requires physical assistance|needs hands-on help|requires hands-on assistance|needs help with (?:some|part of) the steps|minimal assistance|min assist|moderate assistance|mod assist|contact guard assistance|contact guard assist)\b"),
            ("supervision", r"\b(?:needs supervision|requires supervision|must be supervised|standby assistance|stand by assistance|standby assist|stand by assist|needs someone to stay with (?:her|him|them))\b"),
            ("verbal_prompting", r"\b(?:needs reminders|requires reminders|needs prompting|requires prompting|needs verbal prompts|requires verbal prompts|needs cues|requires cueing|verbal cueing|verbal cues|must be reminded|(?:i|we|caregiver) (?:have|has|had) to (?:remind|prompt) (?:her|him|them|mum|mom|dad|the person|my (?:mother|father|parent))|(?:i|we) need to (?:remind|prompt) (?:her|him|them|mum|mom|dad|the person|my (?:mother|father|parent)))\b"),
            ("assistance_unspecified", r"\b(?:needs help|needed help|requires help|requires assistance|needed assistance|needs assistance|one-person assist|one person assist|setup assistance)\b"),
        )
        required = next(
            (level for level, pattern in required_patterns if re.search(pattern, text)),
            None,
        )
        if required:
            attribute_suffix = "assistance_level"
            normalized_value = required
            functional_context["assistance_required"] = required
        elif re.search(r"\b(?:reminded|prompted) (?:her|him|them)\b", text):
            attribute_suffix = "assistance_received"
            normalized_value = "verbal_prompting"
            functional_context["assistance_received"] = normalized_value
        elif re.search(r"\b(?:supervised|stayed with) (?:her|him|them)\b", text):
            attribute_suffix = "assistance_received"
            normalized_value = "supervision"
            functional_context["assistance_received"] = normalized_value
        elif re.search(r"\b(?:(?:had|have|has) to help|help(?:ed)?|assist(?:ed)?|guid(?:e|ed)) (?:her|him|them)\b", text):
            attribute_suffix = "assistance_received"
            normalized_value = "assistance_unspecified"
            functional_context["assistance_received"] = normalized_value

    if not attribute_suffix:
        return None
    hedge = _source_hedge_for_observation(source, observation)
    return {
        "attribute": f"{activity}.{attribute_suffix}",
        "normalized_value": normalized_value,
        "context": json.dumps(functional_context, ensure_ascii=False, sort_keys=True),
        "epistemic_status": "uncertain" if hedge else "reported",
        "hedge_marker": hedge.group(0) if hedge else None,
        "negated": False,
        "ambiguity_note": None,
    }


def normalize_source_grounded_care_detail(
    *,
    source_text: str,
    observation_text: str,
) -> dict[str, Any] | None:
    """Give an explicitly reported weight-loss phrase a cautious display label.

    The exact source wording remains in value_text/source_passage. The normalized
    label is only a caregiver-report descriptor; it is never a measurement,
    diagnosis, confirmed change, or trend.
    """
    text_to_check = " ".join(str(source_text or "").split())
    positive = re.search(
        r"\b(?:los(?:ing|t)|loosing)(?:\s+some)?\s+weight\b"
        r"|\bweight\s+(?:loss|is\s+down|has\s+decreased)\b",
        text_to_check,
        re.IGNORECASE,
    )
    if positive is None:
        return None
    negative = re.search(
        r"\b(?:not|never|no\s+longer)\s+(?:currently\s+)?"
        r"(?:losing|loosing|lost)(?:\s+some)?\s+weight\b"
        r"|\bno\s+weight\s+loss\b"
        r"|\bden(?:y|ies|ied)\s+(?:any\s+)?(?:weight\s+loss|losing\s+weight)\b"
        r"|\bweight\s+loss\b.{0,32}\b(?:not|never|absent|denied)\b",
        text_to_check,
        re.IGNORECASE,
    )
    if negative is not None:
        return None

    amount_recorded = bool(re.search(
        r"\b\d+(?:[.,]\d+)?\s*(?:kg|kgs|kilograms?|lb|lbs|pounds?|stone)\b",
        text_to_check,
        re.IGNORECASE,
    ))
    timeframe_recorded = bool(re.search(
        r"\b(?:in|over|within|during|for|since|past|last)\s+"
        r"(?:the\s+)?(?:\d+\s*)?(?:days?|weeks?|months?|years?|fortnights?)\b",
        text_to_check,
        re.IGNORECASE,
    ))
    previous_measurement_recorded = bool(re.search(
        r"\b(?:previous|prior|last)\s+(?:recorded\s+)?weight\b"
        r"|\b(?:previously|before)\s+weighed\b",
        text_to_check,
        re.IGNORECASE,
    ))

    context_parts = [
        "Caregiver report; not independently confirmed.",
        "No amount was stated in this report." if not amount_recorded else "An amount was included in the caregiver report.",
        "No timeframe was stated in this report." if not timeframe_recorded else "A timeframe was included in the caregiver report.",
        (
            "A previous weight measurement was mentioned in this report."
            if previous_measurement_recorded
            else "No previous weight measurement was found in this report."
        ),
        "Clinical interpretation has not been established.",
    ]
    missing = []
    if not amount_recorded:
        missing.append("amount")
    if not timeframe_recorded:
        missing.append("timeframe")
    if not previous_measurement_recorded:
        missing.append("previous weight measurement")
    hedge = _source_hedge_for_observation(source_text, observation_text)
    return {
        "attribute": "reported_weight_change",
        "normalized_value": "possible weight loss",
        "context": " ".join(context_parts),
        "ambiguity_note": (
            "Not established from the available report: " + ", ".join(missing) + "."
            if missing else None
        ),
        "epistemic_status": "uncertain" if hedge else "reported",
        "hedge_marker": hedge.group(0) if hedge else None,
        "negated": False,
    }




def normalize_source_grounded_wellbeing_detail(
    *,
    source_text: str,
    observation_text: str,
) -> dict[str, Any] | None:
    """Classify only explicit wellbeing wording inside an exact caregiver quote.

    This is a narrow extraction aid, not a clinical NLP classifier. It never
    creates an event date, diagnosis, severity score, or inferred quantity.
    """
    source = str(source_text or "")
    observation = " ".join(str(observation_text or "").split())
    if not source or not observation or re.search(re.escape(observation), source, re.I) is None:
        return None

    text = observation.casefold()
    attribute = None
    normalized_value = None
    units = None

    # Meal completion is retained only when the source states an explicit
    # percentage or simple fraction for a named meal. General phrases such as
    # "ate well" or "ate most" are not converted into quantities.
    meal_percent = re.search(
        r"\b(?:ate|eaten|finished|completed|consumed)\s+(\d+(?:[.,]\d+)?)\s*%\s+(?:of\s+)?(?:(?:the|his|her|their|my)\s+)?(?:meal|breakfast|lunch|dinner)\b",
        text,
    )
    if meal_percent:
        try:
            percentage = Decimal(meal_percent.group(1).replace(",", "."))
        except (InvalidOperation, ValueError):
            percentage = Decimal("-1")
        if percentage.is_finite() and Decimal("0") <= percentage <= Decimal("100"):
            attribute = "meal_completion"
            normalized_value = format(percentage.normalize(), "f")
            units = "percent"
    if attribute is None:
        meal_fraction = re.search(
            r"\b(?:ate|eaten|finished|completed|consumed)\s+(one half|half|one quarter|a quarter|quarter|three quarters|three-quarter|three fourths|one third|a third|third)\s+(?:of\s+)?(?:(?:the|his|her|their|my)\s+)?(?:meal|breakfast|lunch|dinner)\b",
            text,
        )
        fractions = {
            "one half": "50", "half": "50",
            "one quarter": "25", "a quarter": "25", "quarter": "25",
            "three quarters": "75", "three-quarter": "75", "three fourths": "75",
            "one third": "33.33", "a third": "33.33", "third": "33.33",
        }
        if meal_fraction:
            attribute = "meal_completion"
            normalized_value = fractions[meal_fraction.group(1)]
            units = "percent"
    quantity = re.search(r"\b(\d+(?:[.,]\d+)?)\s*(kg|kgs|kilograms?|lb|lbs|pounds?|ml|millilit(?:er|re)s?|l|lit(?:er|re)s?|fl\s?oz|fluid ounces?|hours?|hrs?|h|minutes?|mins?)\b", text)
    if quantity and attribute is None:
        raw = quantity.group(1).replace(",", ".")
        unit = quantity.group(2).replace(" ", "")
        unit_key = unit.casefold()
        if re.search(r"\b(weight|weighed|weighs|body weight)\b", text) and unit_key in {"kg", "kgs", "kilogram", "kilograms", "lb", "lbs", "pound", "pounds"}:
            attribute = "weight"
            normalized_value = raw
            units = "kg" if unit_key.startswith("k") else "lb"
        elif re.search(r"\b(drink|drank|drinking|fluid|water|intake)\b", text) and unit_key in {"ml", "milliliter", "milliliters", "millilitre", "millilitres", "l", "liter", "liters", "litre", "litres", "floz", "fluidounce", "fluidounces"}:
            attribute = "fluid_intake"
            normalized_value = raw
            units = "fl_oz" if "oz" in unit_key else ("ml" if unit_key.startswith("m") else "litres" if unit_key in {"l", "liter", "liters", "litre", "litres"} else "ml")
        elif re.search(r"\b(sleep|slept|sleeping|nap|napped|woke|awake)\b", text) and unit_key in {"hour", "hours", "hr", "hrs", "h", "minute", "minutes", "min", "mins"}:
            attribute = "sleep_duration"
            normalized_value = raw
            units = "minutes" if unit_key.startswith("min") else "hours"

    if attribute is None:
        patterns = (
            ("eating_difficulty", r"\b(?:chew(?:ing)?|swallow(?:ing)?|chok(?:e|ing)|difficulty eating|feeding assistance|needed help (?:with )?eating|help required to eat|assistance to eat)\b"),
            ("nutrition", r"\b(?:appetite|ate|eating|eat|meal|food|hungry|refused food|refused a meal|not eating)\b"),
            ("hydration", r"\b(?:drinking|drink|thirst|water|fluids|fluid intake|refused fluids|help drinking|assistance with drinking)\b"),
            ("sleep", r"\b(?:sleep|slept|sleeping|night waking|woke up|awake overnight|insomnia)\b"),
            ("energy_fatigue", r"\b(?:tired|fatigue|low energy|exhausted|lethargic|energy)\b"),
            ("bowel_discomfort", r"\b(?:constipat(?:ed|ion)|bowel movement|stool|bowels)\b"),
            ("physical_discomfort", r"\b(?:pain|aches?|sore|discomfort|nausea|stomach ache|abdominal pain)\b"),
        )
        attribute = next((name for name, pattern in patterns if re.search(pattern, text)), None)
    if attribute is None:
        return None

    hedge = _source_hedge_for_observation(source, observation)
    # Negation is domain-specific. “Not eating”, “not drinking much”, and
    # “not sleeping well” describe a reported difficulty; “not constipated”
    # and “no pain” negate the corresponding concern.
    negative_patterns = {
        "nutrition": r"\b(?:no appetite problem|not refusing (?:food|meals?)|did not refuse (?:food|meals?))\b",
        "eating_difficulty": r"\b(?:no difficulty (?:chewing|swallowing|eating)|not choking)\b",
        "hydration": r"\b(?:no difficulty drinking|not thirsty)\b",
        "sleep": r"\b(?:no sleep problem|sleeping normally|not waking at night)\b",
        "energy_fatigue": r"\b(?:not tired|not fatigued|no fatigue|energy is normal)\b",
        "bowel_discomfort": r"\b(?:not constipated|no constipation|bowels are normal)\b",
        "physical_discomfort": r"\b(?:no pain|not in pain|no discomfort|denies? pain)\b",
    }
    negated = bool(re.search(negative_patterns.get(attribute, r"(?!)"), text))
    # Categorical labels are emitted only for explicit everyday descriptions.
    # They preserve reported wording and are not clinical severity grades.
    if normalized_value is None and not negated:
        state_rules = {
            "eating_difficulty": (
                ("chewing_difficulty_reported", r"\b(?:difficulty chewing|struggled to chew|chewing was difficult)\b"),
                ("swallowing_difficulty_reported", r"\b(?:difficulty swallowing|struggled to swallow|swallowing was difficult|dysphagia)\b"),
                ("choking_reported", r"\b(?:choked|choking|coughing while eating)\b"),
                ("eating_assistance_reported", r"\b(?:feeding assistance|needed help (?:with )?eating|help required to eat|assistance to eat)\b"),
            ),
            "nutrition": (
                ("reduced_appetite_or_intake", r"\b(?:poor appetite|reduced appetite|eating less|ate less|ate very little|hardly ate|not eating|skipped (?:a )?meal|refused (?:food|a meal|meals))\b"),
                ("usual_or_good_appetite", r"\b(?:good appetite|eating normally|ate (?:her|his|their) usual amount|usual appetite)\b"),
            ),
            "hydration": (
                ("reduced_drinking", r"\b(?:drinking less|drank less|less fluid|less water|refused fluids|not drinking(?: much)?)\b"),
                ("usual_or_good_drinking", r"\b(?:drinking well|drank plenty|usual fluid intake)\b"),
            ),
            "sleep": (
                ("disrupted_sleep", r"\b(?:waking repeatedly|kept waking|poor sleep|slept poorly|not sleeping well|awake most of the night|sleep was disturbed)\b"),
                ("reported_sleep_well", r"\b(?:slept well|good night's sleep|good night of sleep)\b"),
            ),
            "energy_fatigue": (
                ("low_energy_or_tiredness", r"\b(?:very tired|more tired|low energy|exhausted|unusually sleepy)\b"),
                ("usual_energy", r"\b(?:usual energy|energy is back|less tired)\b"),
            ),
            "bowel_discomfort": (
                ("constipation_reported", r"\b(?:constipated|constipation|straining to pass stool)\b"),
                ("bowel_movement_reported", r"\b(?:opened bowels|had a bowel movement|passed stool)\b"),
            ),
            "physical_discomfort": (
                ("discomfort_reported", r"\b(?:in pain|painful|complained of pain|has discomfort|feels sore)\b"),
                ("discomfort_not_reported", r"\b(?:comfortable|no pain|pain has stopped)\b"),
            ),
        }
        normalized_value = next(
            (label for label, pattern in state_rules.get(attribute, ())
             if re.search(pattern, text)),
            None,
        )
    return {
        "attribute": attribute,
        "normalized_value": normalized_value,
        "units": units,
        "context": "Exact wording from a caregiver report. This is not a clinical assessment.",
        "epistemic_status": "uncertain" if hedge else "reported",
        "hedge_marker": hedge.group(0) if hedge else None,
        "negated": negated,
        "ambiguity_note": None,
    }


def persist_source_grounded_daily_observations(
    db: Session,
    *,
    person_id: str,
    caregiver_id: str,
    evidence_id: str,
    source_event_id: str,
    source_text: str,
    candidates: dict[str, Any] | None,
    reported_at,
    occurred_at=None,
    occurred_at_precision: str | None = None,
    occurred_at_timezone: str | None = None,
) -> int:
    """Project exact-quote extraction into LCR observations, never clinical assertions.

    The candidate, subject and observation must be exact substrings of the
    caregiver's original report. Relative time wording and hedges are retained
    as source context; no absolute event time or clinical interpretation is
    manufactured.
    """
    if not isinstance(candidates, dict) or not isinstance(candidates.get("observations"), list):
        return 0

    created = 0
    # The worker session disables autoflush. A database lookup cannot see rows
    # added earlier in this same extraction batch, so also deduplicate exact
    # source-span identities in memory before staging each observation.
    seen_source_keys: set[tuple[int, int, str, str, str]] = set()
    for candidate in candidates["observations"][:12]:
        if not isinstance(candidate, dict):
            continue
        subject = candidate.get("subject")
        observation = candidate.get("observation")
        quote = candidate.get("source_quote")
        if not all(isinstance(value, str) and value.strip() for value in (subject, observation, quote)):
            continue
        subject_match = re.search(re.escape(subject), quote, re.IGNORECASE)
        # Model extraction may normalise the first letter's casing even when
        # the quoted source is exact. Match case-insensitively, then persist
        # the original source-cased substring so provenance remains literal.
        observation_match = re.search(re.escape(observation), quote, re.IGNORECASE)
        if quote not in source_text or subject_match is None or observation_match is None:
            continue

        subject_text = subject_match.group(0)
        observation_text = observation_match.group(0)
        start = source_text.find(quote)
        if start < 0:
            continue
        end = start + len(quote)
        source_key = (start, end, quote, observation_text, subject_text)
        if source_key in seen_source_keys:
            continue
        seen_source_keys.add(source_key)
        existing = db.query(EvidenceObservation.id).filter(
            EvidenceObservation.person_id == person_id,
            EvidenceObservation.evidence_id == evidence_id,
            EvidenceObservation.source_span_start == start,
            EvidenceObservation.source_span_end == end,
            EvidenceObservation.source_passage == quote,
            EvidenceObservation.value_text == observation_text,
            EvidenceObservation.subject_label == subject_text,
        ).first()
        if existing:
            continue

        wellbeing_detail = normalize_source_grounded_wellbeing_detail(
            source_text=quote,
            observation_text=observation_text,
        )
        weight_detail = normalize_source_grounded_care_detail(
            source_text=quote,
            observation_text=observation_text,
        )
        functional_detail = normalize_source_grounded_functional_detail(
            source_text=quote,
            observation_text=observation_text,
        )
        normalized_detail = wellbeing_detail or weight_detail or functional_detail
        if normalized_detail is not None and db.query(EvidenceObservation.id).filter(
            EvidenceObservation.person_id == person_id,
            EvidenceObservation.evidence_id == evidence_id,
            EvidenceObservation.source_span_start == start,
            EvidenceObservation.source_span_end == end,
            EvidenceObservation.extraction_method == "structured_daily_capture",
            EvidenceObservation.attribute == normalized_detail["attribute"],
        ).first():
            # Structured Daily Care already wrote the normalized detail for
            # this exact source span; do not project the model's paraphrase again.
            continue
        hedge = _source_hedge_for_observation(quote, observation_text)
        time_reference = _source_time_for_observation(quote, observation_text)
        context_parts = [
            "Source-grounded extraction from a caregiver report; not independently verified as a clinical fact."
        ]
        if time_reference:
            context_parts.append(f"Caregiver time wording: {time_reference.group(0)}.")
        if normalized_detail is not None:
            context_parts.append(normalized_detail["context"])
        raw_behavioral_context = candidate.get("behavioral_context")
        if isinstance(raw_behavioral_context, dict):
            allowed_behavioral_context = {
                "preceding_activity", "environment", "noise", "lighting", "temperature",
                "location", "people_present", "caregiver_approach", "communication",
                "routine_change", "intervention", "outcome", "possible_discomfort",
                "duration", "intensity", "caregiver_impact", "supervision_requirement", "care_task_difficulty",
            }
            source_quoted_context = {
                key: str(value).strip()[:240]
                for key, value in raw_behavioral_context.items()
                if key in allowed_behavioral_context
                and isinstance(value, str)
                and value.strip()
                and value.strip() in quote
            }
            if source_quoted_context:
                context_parts.append(
                    "Behavioural context (source quoted): "
                    + json.dumps(source_quoted_context, ensure_ascii=False, sort_keys=True)
                )
        db.add(EvidenceObservation(
            person_id=person_id,
            evidence_id=evidence_id,
            observation_kind="caregiver_report",
            epistemic_status=normalized_detail["epistemic_status"] if normalized_detail else ("uncertain" if hedge else "reported"),
            subject_label=subject_text[:160],
            attribute=normalized_detail["attribute"] if normalized_detail else "caregiver_reported_observation",
            value_text=observation_text[:2000],
            normalized_value=normalized_detail["normalized_value"] if normalized_detail else None,
            units=normalized_detail.get("units") if normalized_detail else None,
            context=(
                functional_detail["context"]
                if functional_detail is not None and normalized_detail is functional_detail
                else " ".join(context_parts)
            ),
            ambiguity_note=(
                normalized_detail["ambiguity_note"]
                if normalized_detail and normalized_detail["ambiguity_note"]
                else (
                    "The caregiver wording is uncertain; this is not a diagnosis or a causal conclusion."
                    if hedge else None
                )
            ),
            hedge_marker=normalized_detail["hedge_marker"] if normalized_detail else (hedge.group(0) if hedge else None),
            negated=normalized_detail["negated"] if normalized_detail else None,
            reported_at=reported_at,
            occurred_at=occurred_at,
            occurred_at_precision=occurred_at_precision or ("exact" if occurred_at is not None else "unknown"),
            occurred_at_timezone=occurred_at_timezone,
            observer_label="Caregiver",
            observer_caregiver_id=caregiver_id,
            observation_method="natural-language caregiver report",
            source_passage=quote,
            source_span_start=start,
            source_span_end=end,
            extraction_method="qwen_source_grounded",
            extraction_version="daily-capture-source-span-v1",
            extraction_run_id=source_event_id,
            created_by_caregiver_id=caregiver_id,
        ))
        created += 1

    if created:
        db.flush()
    return created



def _capture_timestamp(value: Any):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None and parsed.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def structured_daily_capture_validation_error(detail: dict[str, Any]) -> str | None:
    """Validate structured Daily Care shape without making clinical judgments."""
    capture_kind = detail.get("capture_kind")
    medications = detail.get("medications", [])
    vitals = detail.get("vitals", [])

    if not isinstance(medications, list) or len(medications) > 12:
        return "Check the medicine details and try again."
    if not isinstance(vitals, list) or len(vitals) > 12:
        return "Check the measurement details and try again."
    if capture_kind == "medicine" and not medications:
        return "Add a medicine and choose what happened before saving."
    if capture_kind == "measurement" and not vitals:
        return "Add a measurement before saving."
    if capture_kind in {"note", "something"} and not (
        isinstance(detail.get("notes"), str) and detail["notes"].strip()
    ):
        return "Add a note before saving."

    allowed_medication_statuses = {
        "given", "administered", "refused", "missed", "not_given",
        "withheld", "uncertain", "scheduled", "running_low", "out_of_stock",
        "refill_requested", "pharmacy_unavailable", "possible_side_effect",
        "treatment_changed", "discontinued", "stopped", "started",
        "dose_changed", "instructions_changed", "other",
    }
    for item in medications:
        if not isinstance(item, dict):
            return "Check the medicine details and try again."
        name = item.get("medication_name") or item.get("name")
        if not isinstance(name, str) or not name.strip():
            return "Enter the medicine name before saving."
        medication_id = item.get("medication_id")
        if medication_id not in (None, "") and (
            not isinstance(medication_id, str) or len(medication_id.strip()) > 128
        ):
            return "The selected medicine record could not be recognized. Choose it again."
        status = item.get("status")
        if not isinstance(status, str) or status.strip().lower() not in allowed_medication_statuses:
            return "Choose what happened with this medicine before saving."
        if status.strip().lower() in {
            "possible_side_effect", "treatment_changed", "discontinued", "stopped",
            "started", "dose_changed", "instructions_changed",
        } and not (
            isinstance(item.get("note"), str) and item["note"].strip()
        ):
            return "Add a short note about the reported symptom or treatment change."
        dose = item.get("dose")
        if dose not in (None, "") and not isinstance(dose, str):
            return "Check the dose and its unit before saving."
        for field in ("scheduled_for", "administered_at"):
            value = item.get(field)
            if value not in (None, "") and _capture_timestamp(value) is None:
                return "Check the medicine time and try again."
        if status.strip().lower() == "scheduled" and _capture_timestamp(item.get("scheduled_for")) is None:
            return "Add the planned date and time for this scheduled dose."

    systolic_values: list[float] = []
    diastolic_values: list[float] = []
    expected_units = {
        "bp_systolic": {"mmhg"},
        "bp_diastolic": {"mmhg"},
        "blood_pressure_systolic": {"mmhg"},
        "blood_pressure_diastolic": {"mmhg"},
        "heart_rate": {"bpm"},
        "oxygen_sat": {"%"},
        "oxygen_saturation": {"%"},
        "temperature": {"°f", "°c"},
        "weight": {"lb", "kg"},
        "blood_glucose": {"mg/dl", "mmol/l"},
        "blood_pressure": {"mmhg"},
    }
    for item in vitals:
        if not isinstance(item, dict):
            return "Check the measurement details and try again."
        vital_type = str(item.get("vital_type") or "").strip().lower()
        value = item.get("value")
        if not vital_type or isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or float(value) <= 0:
            return "Enter a valid measurement value before saving."
        unit = item.get("unit")
        if not isinstance(unit, str) or not unit.strip():
            return "Add the unit for each measurement before saving."
        normalized_unit = unit.strip().casefold()
        allowed = expected_units.get(vital_type)
        if allowed is None and vital_type != "other":
            return "Choose a supported measurement type before saving."
        if allowed is not None and normalized_unit not in allowed:
            return "Check the measurement unit and try again."
        if vital_type == "other":
            measurement_name = item.get("measurement_name")
            if not isinstance(measurement_name, str) or not measurement_name.strip():
                return "Name the measurement you recorded."
        if vital_type in {"oxygen_sat", "oxygen_saturation"} and float(value) > 100:
            return "Check the oxygen-level reading. It cannot be higher than 100%."
        measured_at = item.get("measured_at")
        if measured_at not in (None, "") and _capture_timestamp(measured_at) is None:
            return "Check when the measurement was taken and try again."
        if capture_kind == "measurement" and _capture_timestamp(measured_at) is None:
            return "Choose when the measurement was taken before saving."
        if vital_type in {"bp_systolic", "blood_pressure_systolic"}:
            systolic_values.append(float(value))
        elif vital_type in {"bp_diastolic", "blood_pressure_diastolic"}:
            diastolic_values.append(float(value))

    if capture_kind == "measurement" and bool(systolic_values) != bool(diastolic_values):
        return "Enter both the top and bottom blood pressure numbers."
    if systolic_values and diastolic_values and systolic_values[-1] <= diastolic_values[-1]:
        return "Check the blood pressure reading. The top number should be higher than the bottom number."
    return None


def persist_structured_daily_capture_observations(
    db: Session,
    *,
    person_id: str,
    caregiver_id: str,
    evidence_id: str,
    source_event_id: str,
    source_text: str,
    detail: dict[str, Any] | None,
    reported_at,
    recorded_at=None,
    occurred_at=None,
    occurred_at_precision: str | None = None,
    occurred_at_timezone: str | None = None,
) -> int:
    """Persist deterministic, source-span-bound details already supplied in Daily Care.

    This does not interpret free text or promote a caregiver report to a clinical
    fact. It records the note, ratings, measurements and medication details
    exactly as submitted, independently of optional model extraction.
    """
    if not isinstance(detail, dict) or not isinstance(source_text, str) or not source_text:
        return 0

    candidates: list[dict[str, Any]] = []

    note = detail.get("notes")
    if isinstance(note, str) and note.strip():
        quoted_note = json.dumps(note, ensure_ascii=False)
        marker = json.dumps("notes") + ":" + quoted_note
        marker_start = source_text.find(marker)
        if marker_start >= 0:
            passage_start = marker_start + len(json.dumps("notes") + ":")
            note_end = passage_start + len(quoted_note)
            candidates.append({
                "attribute": "caregiver_note",
                "value_text": note,
                "units": None,
                "context": "Original wording shared by a caregiver; not independently verified.",
                "source_passage": quoted_note,
                "source_span_start": passage_start,
                "source_span_end": note_end,
                "observed_at": None,
            })
            normalized_detail = normalize_source_grounded_care_detail(
                source_text=note,
                observation_text=note,
            )
            if normalized_detail is not None:
                candidates.append({
                    **normalized_detail,
                    "value_text": note,
                    "units": None,
                    "source_passage": quoted_note,
                    "source_span_start": passage_start,
                    "source_span_end": note_end,
                    "observed_at": None,
                    "observation_method": "Daily Care form; source-grounded care-detail normalization",
                    "extraction_version": "structured-daily-capture-v2",
                })

    def append_structured_items(key: str, attribute_for, value_for, units_for, context_for, time_for):
        items = detail.get(key)
        if not isinstance(items, list):
            return
        cursor = 0
        for raw in items[:12]:
            if not isinstance(raw, dict):
                continue
            fragment = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
            fragment_start = source_text.find(fragment, cursor)
            if fragment_start < 0:
                # Do not invent a source span when the exact submitted fragment
                # cannot be found in the immutable evidence text.
                continue
            fragment_end = fragment_start + len(fragment)
            cursor = fragment_end
            attribute = attribute_for(raw)
            value_text = value_for(raw)
            if not isinstance(attribute, str) or not attribute.strip():
                continue
            if value_text is None or not str(value_text).strip():
                continue

            # Keep the complete structured source fragment. The caregiver
            # interface formats known fields into readable text while this
            # exact span preserves the original submitted structure.
            passage, start, end = fragment, fragment_start, fragment_end
            units = units_for(raw)
            candidates.append({
                "attribute": attribute[:160],
                "value_text": str(value_text)[:2000],
                "units": str(units)[:80] if units not in (None, "") else None,
                "context": context_for(raw),
                "source_passage": passage,
                "source_span_start": start,
                "source_span_end": end,
                "observed_at": _capture_timestamp(time_for(raw)),
            })

    def scale_attribute(raw):
        axis = raw.get("axis")
        return str(axis).strip().lower().replace(" ", "_") if isinstance(axis, str) and axis.strip() else None

    append_structured_items(
        "scales",
        scale_attribute,
        lambda raw: raw.get("score"),
        lambda raw: "score",
        lambda raw: str(raw.get("note")).strip() if isinstance(raw.get("note"), str) and raw.get("note").strip() else "Caregiver-entered rating; shown as reported.",
        lambda raw: raw.get("observed_at"),
    )

    vital_attributes = {
        "bp_systolic": "blood_pressure_systolic",
        "bp_diastolic": "blood_pressure_diastolic",
        "heart_rate": "heart_rate",
        "temperature": "temperature",
        "oxygen_sat": "oxygen_saturation",
        "oxygen_saturation": "oxygen_saturation",
        "weight": "weight",
    }

    def vital_context(raw):
        # Preserve the caregiver's note, but never imply that an entered value
        # has passed clinical validation. This capture layer does not validate
        # or interpret measurements.
        note = raw.get("note")
        detail_note = str(note).strip() if isinstance(note, str) and note.strip() else None
        return "; ".join(part for part in (
            detail_note,
            "Caregiver-entered value preserved as reported; not validated as a clinically usable measurement.",
        ) if part)

    append_structured_items(
        "vitals",
        lambda raw: vital_attributes.get(str(raw.get("vital_type") or "").strip().lower(), str(raw.get("vital_type") or "").strip().lower().replace(" ", "_") or None),
        lambda raw: raw.get("value"),
        lambda raw: str(raw.get("unit")).strip() if isinstance(raw.get("unit"), str) and raw.get("unit").strip() else None,
        vital_context,
        lambda raw: raw.get("measured_at"),
    )

    append_structured_items(
        "medications",
        lambda raw: "medication",
        lambda raw: raw.get("medication_name") or raw.get("name"),
        lambda raw: None,
        lambda raw: "; ".join(
            part for part in (
                f"Dose recorded: {raw.get('dose')}" if raw.get("dose") not in (None, "") else "",
                f"Status: {raw.get('status')}" if raw.get("status") not in (None, "") else "",
                str(raw.get("note")).strip() if isinstance(raw.get("note"), str) and raw.get("note").strip() else "",
            ) if part
        ) or "Medication information entered by a caregiver.",
        lambda raw: raw.get("administered_at") or raw.get("observed_at") or detail.get("occurred_at"),
    )

    for candidate in candidates:
        start = candidate["source_span_start"]
        end = candidate["source_span_end"]
        passage = candidate["source_passage"]
        if source_text[start:end] != passage:
            continue
        existing = db.query(EvidenceObservation.id).filter(
            EvidenceObservation.person_id == person_id,
            EvidenceObservation.evidence_id == evidence_id,
            EvidenceObservation.source_span_start == start,
            EvidenceObservation.source_span_end == end,
            EvidenceObservation.extraction_method == "structured_daily_capture",
            EvidenceObservation.attribute == candidate["attribute"],
        ).first()
        if existing:
            continue
        db.add(EvidenceObservation(
            person_id=person_id,
            evidence_id=evidence_id,
            observation_kind="caregiver_report",
            epistemic_status=candidate.get("epistemic_status") or "reported",
            subject_label="Care recipient",
            attribute=candidate["attribute"],
            value_text=candidate["value_text"],
            normalized_value=candidate.get("normalized_value"),
            units=candidate["units"],
            context=candidate["context"],
            ambiguity_note=candidate.get("ambiguity_note"),
            hedge_marker=candidate.get("hedge_marker"),
            negated=candidate.get("negated"),
            occurred_at=(occurred_at if occurred_at_precision is not None else candidate["observed_at"]),
            occurred_at_precision=(occurred_at_precision or ("exact" if candidate["observed_at"] is not None else "unknown")),
            occurred_at_timezone=occurred_at_timezone,
            observed_at=candidate["observed_at"],
            reported_at=reported_at,
            recorded_at=recorded_at or reported_at,
            observer_label="Caregiver",
            observer_caregiver_id=caregiver_id,
            observation_method=candidate.get("observation_method") or "Daily Care form",
            source_passage=passage,
            source_span_start=start,
            source_span_end=end,
            extraction_method="structured_daily_capture",
            extraction_version=candidate.get("extraction_version") or "structured-daily-capture-v1",
            extraction_run_id=source_event_id,
            created_by_caregiver_id=caregiver_id,
        ))
    db.flush()
    return db.query(EvidenceObservation.id).filter(
        EvidenceObservation.person_id == person_id,
        EvidenceObservation.evidence_id == evidence_id,
        EvidenceObservation.extraction_method == "structured_daily_capture",
        EvidenceObservation.extraction_run_id == source_event_id,
    ).count()



def backfill_structured_daily_capture_observations(
    db: Session,
    *,
    person_id: str,
    limit: int = 200,
    offset: int = 0,
) -> dict[str, int | bool]:
    """Idempotently backfill source-linked details for older Daily Care entries.

    This is called only by the explicit, authenticated change-reassessment
    workflow. It never changes the original event or evidence source.
    """
    bounded_limit = max(1, min(int(limit), 500))
    events = (
        db.query(CareEvent)
        .filter(
            CareEvent.person_id == person_id,
            CareEvent.event_type.in_({
                "structured_daily_capture",
                "daily_care_entry",
                "daily_capture",
            }),
        )
        .order_by(CareEvent.recorded_at.desc(), CareEvent.id.asc())
        .offset(max(0, int(offset)))
        .limit(bounded_limit + 1)
        .all()
    )
    truncated = len(events) > bounded_limit
    events = events[:bounded_limit]
    evidence_ids = {
        str(evidence_id)
        for event in events
        for evidence_id in (event.evidence_ids or [])
        if evidence_id
    }
    evidence_rows = (
        db.query(Evidence)
        .filter(
            Evidence.person_id == person_id,
            Evidence.id.in_(evidence_ids),
            Evidence.evidence_status.is_(None) | (Evidence.evidence_status != "deleted_by_caregiver"),
        )
        .all()
        if evidence_ids else []
    )
    evidence_by_id = {str(row.id): row for row in evidence_rows}
    candidate_caregiver_ids = {
        str(caregiver_id)
        for event in events
        for caregiver_id in [event.created_by_caregiver_id]
        if caregiver_id
    } | {
        str(row.uploaded_by_caregiver_id)
        for row in evidence_rows
        if row.uploaded_by_caregiver_id
    }
    valid_caregiver_ids = {
        row[0]
        for row in db.query(Caregiver.id).filter(
            Caregiver.person_id == person_id,
            Caregiver.id.in_(candidate_caregiver_ids),
        ).all()
    } if candidate_caregiver_ids else set()
    observations_available = 0
    evidence_missing = 0

    for event in events:
        try:
            parsed = json.loads(event.description) if isinstance(event.description, str) else event.description
        except (TypeError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue
        detail = parsed.get("original_capture") if isinstance(parsed.get("original_capture"), dict) else parsed
        caregiver_id = event.created_by_caregiver_id
        for raw_evidence_id in (event.evidence_ids or []):
            evidence = evidence_by_id.get(str(raw_evidence_id))
            if evidence is None or not evidence.source_text:
                evidence_missing += 1
                continue
            source_caregiver_id = (
                caregiver_id if caregiver_id in valid_caregiver_ids
                else evidence.uploaded_by_caregiver_id
                if evidence.uploaded_by_caregiver_id in valid_caregiver_ids
                else None
            )
            if not source_caregiver_id:
                continue
            observations_available += persist_structured_daily_capture_observations(
                db,
                person_id=person_id,
                caregiver_id=source_caregiver_id,
                evidence_id=evidence.id,
                source_event_id=event.id,
                source_text=evidence.source_text,
                detail=detail,
                reported_at=getattr(event, "reported_at", None) or event.recorded_at,
                recorded_at=evidence.ingested_at or event.recorded_at,
                occurred_at=event.occurred_at,
                occurred_at_precision=event.occurred_at_precision,
                occurred_at_timezone=event.occurred_at_timezone,
            )

    return {
        "events_scanned": len(events),
        "observations_available": observations_available,
        "evidence_missing": evidence_missing,
        "truncated": truncated,
    }
