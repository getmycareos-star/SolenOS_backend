from app.services.solenos_communication_contract import (
    SOLENOS_CORE_SYSTEM_PROMPT,
    SOLENOS_NON_OVERRIDABLE_ENFORCEMENT,
)


def test_core_companion_contract_requires_natural_nontechnical_caregiver_language():
    prompt = SOLENOS_CORE_SYSTEM_PROMPT.casefold()
    for phrase in (
        "speak like a calm, capable person",
        "natural american english",
        "lead with the answer",
        "never say lcr or living care record to caregivers",
        "refer to this feature as the care assistant",
        "never mention apis, databases, schemas",
        "do not expose technical language",
        "i don't have enough information to tell",
    ):
        assert phrase in prompt


def test_final_enforcement_still_blocks_internal_implementation_language():
    enforcement = SOLENOS_NON_OVERRIDABLE_ENFORCEMENT.casefold()
    assert "never expose internal service names" in enforcement
    assert "never expose internal implementation details" in enforcement
