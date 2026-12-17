from app.services.solenos_communication_contract import (
    SOLENOS_CORE_SYSTEM_PROMPT,
    SOLENOS_NON_OVERRIDABLE_ENFORCEMENT,
    apply_solenos_system_contract,
    apply_solenos_compact_system_contract,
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


def test_qwen_contract_injection_includes_the_same_natural_language_rules():
    messages = apply_solenos_system_contract([{"role": "user", "content": "What is known?"}])
    system_text = messages[0]["content"]
    assert "HOW SOLENOS SPEAKS" in system_text
    assert "Never say LCR or Living Care Record to caregivers" in system_text
    assert "Do not expose technical language" in system_text


def test_compact_prompt_keeps_the_same_everyday_language_boundary():
    messages = apply_solenos_compact_system_contract([{"role": "user", "content": "What happened?"}])
    system_text = messages[0]["content"]
    assert "Speak like a calm, capable person" in system_text
    assert "Never say LCR or Living Care Record to caregivers" in system_text
    assert "Never mention APIs, databases, schemas" in system_text
