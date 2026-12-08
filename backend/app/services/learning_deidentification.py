"""Fail-closed screening of optional product-feedback text.

This is risk reduction, not anonymisation. Free text is never proven safe: the
screen rejects text that looks like clinical narrative, medication or dose
detail, diagnoses, names, addresses, identifiers or pasted notes, and redacts
direct contact details and numeric dates in text that is otherwise accepted.
Rejected text is not stored or logged; callers receive only reason codes.
Raw text must never be sent to aggregation, reviewer lists of aggregates, or
any model API. Structured categories are the supported feedback channel.
"""
import re
import unicodedata
from dataclasses import dataclass

MAX_DETAIL_CHARS = 500
MAX_DETAIL_LINES = 3

_EMAIL = re.compile(r"[A-Z0-9._%+\-]+\s?(?:@|\(at\)|\[at\])\s?[A-Z0-9.\-]+\s?(?:\.|\(dot\)|\[dot\])\s?[A-Z]{2,}", re.I)
_URL = re.compile(r"\b(?:https?://|www\.)\S+", re.I)
_PHONE = re.compile(r"(?<!\w)(?:\+?\d[\d .()\-]{6,}\d)(?!\w)")
_NUMERIC_DATE = re.compile(r"\b(?:\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4})\b")

_MONTHS = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_WORD_DATE = re.compile(rf"\b(?:\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTHS}|{_MONTHS}\s+\d{{1,2}}(?:st|nd|rd|th)?|{_MONTHS}\s+\d{{4}})\b", re.I)
_DOSE = re.compile(r"\b\d+(?:[.,]\d+)?\s?(?:mg|mcg|µg|ug|ml|mls|g|kg|iu|units?|tablets?|tabs?|pills?|capsules?|puffs?|drops?|mmhg|mmol|bpm)\b", re.I)
_VITALS = re.compile(r"\b(?:bp|blood pressure|heart rate|pulse|glucose|hba1c|oxygen|spo2|temperature|weight)\b.{0,20}\d", re.I)
_AGE = re.compile(r"\b\d{1,3}\s?(?:-| )?(?:year|yr)s?[\s-]*old\b|\baged?\s+\d{1,3}\b", re.I)
_STREET = re.compile(r"\b\d{1,5}[a-z]?\s+(?:[a-z']+\s+){0,3}(?:street|st|road|rd|avenue|ave|lane|ln|drive|dr|close|court|ct|way|crescent|place|pl|terrace|boulevard|blvd)\b", re.I)
_POSTCODE = re.compile(r"\b[A-Z]{1,2}\d[A-Z\d]?\s?\d[A-Z]{2}\b|\b\d{5}(?:-\d{4})?\b", re.I)
_LONG_DIGITS = re.compile(r"\d(?:[\s\-]?\d){5,}")
_MIXED_ID = re.compile(r"\b(?=[A-Z0-9\-]{6,}\b)(?=[A-Z\-]*\d)(?=[0-9\-]*[A-Z])[A-Z0-9\-]+\b", re.I)
_HONORIFIC = re.compile(r"\b(?:mr|mrs|ms|miss|mx|dr|prof|nurse|sister|rev)\.?\s+[A-Z][a-z]+")
_SELF_NAME = re.compile(r"\b(?:my name is|i am called|i'm called|call me|name is|named|called)\s+[A-Z][a-z]+", re.I)
_NAME_PAIR = re.compile(r"\b[A-Z][a-z]{2,}\s+[A-Z][a-z]{2,}\b")
_NOTE_MARKERS = re.compile(r"(?:^|\s)(?:pt|hx|rx|dx|tx|px|pmh|soap|a/p|s/o|c/o|o/e|nkda)\s*[:.]|\b(?:history of|presenting complaint|chief complaint|discharge summary|care plan for|patient name|date of birth|dob|nhs number|ssn|mrn)\b", re.I)
_CLINICAL_VERBS = re.compile(r"\b(?:diagnos(?:ed|is|es)|prescrib(?:ed|ing)|prescription|admitted|admission|discharged|hospitali[sz]ed|surgery|operation|chemo(?:therapy)?|dialysis|biopsy|scan showed|test results?|lab results?|symptoms?|dosage|overdose|side effects?|allerg(?:y|ic)|incontinen\w+|fell|fall(?:s|ing)? at|wandering|hallucinat\w+|aggressive|agitat\w+|suicid\w+|self[- ]harm\w*)\b", re.I)
_CONDITIONS = re.compile(r"\b(?:dementia|alzheimer\w*|parkinson\w*|diabet\w*|cancer|tumou?r|stroke|copd|asthma|hypertension|hypotension|epilep\w+|seizure\w*|depress\w+|anxiety disorder|schizophreni\w+|bipolar|psychosis|arthritis|osteoporosis|fracture\w*|pneumonia|sepsis|uti|infection|heart (?:failure|attack|disease)|kidney (?:failure|disease)|cirrhosis|hiv|aids|covid\w*|migraine|angina|arrhythmia|atrial fibrillation|lewy|huntington\w*|als|ms|multiple sclerosis|autism|adhd|anorexia|delirium|palliative|hospice|terminal)\b", re.I)
_DRUG_NAMES = re.compile(r"\b(?:paracetamol|acetaminophen|ibuprofen|aspirin|warfarin|apixaban|rivaroxaban|metformin|insulin|levodopa|sinemet|donepezil|aricept|memantine|rivastigmine|galantamine|quetiapine|risperidone|olanzapine|haloperidol|lorazepam|diazepam|temazepam|zopiclone|morphine|codeine|tramadol|oxycodone|fentanyl|gabapentin|pregabalin|prednisolone|prednisone|omeprazole|lansoprazole|furosemide|digoxin|amlodipine|ramipril|lisinopril|atorvastatin|simvastatin|levothyroxine|sertraline|citalopram|mirtazapine|amitriptyline|salbutamol|tamsulosin|clopidogrel|bisoprolol|metoprolol|propranolol|amoxicillin|clarithromycin|doxycycline|trimethoprim|nitrofurantoin|laxative|statin|opioid|antibiotic\w*|antipsychotic\w*|antidepressant\w*|sedative\w*|blood thinner\w*)\b", re.I)
_DRUG_SUFFIX = re.compile(r"\b[a-z]{4,}(?:pril|sartan|olol|dipine|statin|azole|mycin|cillin|floxacin|formin|gliptin|glitazone|zepam|zolam|oxetine|pramine|triptyline|azepine|peridone|apine|barbital|codone|morphone|parin|xaban|prazole|tidine|terol|sone|solone|vudine|navir)\b", re.I)

_LEET = str.maketrans({"0": "o", "1": "l", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s", "!": "i"})
_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff\u00ad]")
_SPACED_LETTERS = re.compile(r"\b(?:[a-z][\s.\-_*]){3,}[a-z]\b", re.I)
_PRODUCT_TERMS = {"SolenOS", "Daily Care", "Living Care", "Care Record", "Care Companion"}
_ALLOWED_NAME_PAIRS = re.compile(r"\b(?:Daily Care|Living Care|Care Record|Care Companion|Care Plan|Google Chrome|Apple Safari|Microsoft Edge)\b")


@dataclass(frozen=True)
class ScreenResult:
    accepted: bool
    text: str | None
    reason_codes: tuple[str, ...]


def _normalise(value: str) -> str:
    value = unicodedata.normalize("NFKC", value or "")
    value = _ZERO_WIDTH.sub("", value)
    # Drop remaining control characters except newline and tab.
    return "".join(ch for ch in value if ch in "\n\t" or unicodedata.category(ch)[0] != "C")


def _evasion_view(value: str) -> str:
    """Return a lowercase view that collapses spaced-out and leetspeak spellings."""
    collapsed = _SPACED_LETTERS.sub(lambda m: re.sub(r"[\s.\-_*]", "", m.group(0)), value)
    return collapsed.lower().translate(_LEET)


def screen_feedback_detail(text: str | None) -> ScreenResult:
    """Return accepted redacted text, or rejection with reason codes only."""
    raw = _normalise(text or "").strip()
    if not raw:
        return ScreenResult(True, None, ())
    reasons: list[str] = []
    if len(raw) > MAX_DETAIL_CHARS:
        reasons.append("too_long")
    if len([line for line in raw.splitlines() if line.strip()]) > MAX_DETAIL_LINES:
        reasons.append("multiline_pasted_text")
    probe = raw
    for pair in _ALLOWED_NAME_PAIRS.findall(raw):
        probe = probe.replace(pair, " ")
    evasion = _evasion_view(raw)
    undated = _NUMERIC_DATE.sub(" ", raw)  # numeric dates are redacted later, not treated as identifiers
    checks = (
        ("clinical_note_marker", _NOTE_MARKERS, (raw, evasion)),
        ("medication_dose", _DOSE, (raw, evasion)),
        ("vital_sign", _VITALS, (raw, evasion)),
        ("medication_name", _DRUG_NAMES, (raw, evasion)),
        ("medication_name", _DRUG_SUFFIX, (raw, evasion)),
        ("diagnosis_or_condition", _CONDITIONS, (raw, evasion)),
        ("clinical_narrative", _CLINICAL_VERBS, (raw, evasion)),
        ("age", _AGE, (raw, evasion)),
        ("date", _WORD_DATE, (raw, evasion)),
        ("address", _STREET, (raw,)),
        ("address", _POSTCODE, (undated,)),
        ("identifier", _LONG_DIGITS, (undated,)),
        ("identifier", _MIXED_ID, (undated,)),
        ("name", _HONORIFIC, (probe,)),
        ("name", _SELF_NAME, (raw,)),
        ("name", _NAME_PAIR, (probe,)),
    )
    for code, pattern, views in checks:
        if any(pattern.search(view) for view in views) and code not in reasons:
            reasons.append(code)
    if reasons:
        return ScreenResult(False, None, tuple(reasons))
    # Redact direct contact details and numeric dates that remain.
    cleaned = _EMAIL.sub("[redacted email]", raw)
    cleaned = _URL.sub("[redacted link]", cleaned)
    cleaned = _NUMERIC_DATE.sub("[redacted date]", cleaned)
    cleaned = _PHONE.sub("[redacted phone]", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return ScreenResult(True, cleaned or None, ())
