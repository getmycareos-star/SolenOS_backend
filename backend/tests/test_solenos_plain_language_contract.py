from app.services.solenos_communication_contract import (
    SOLENOS_CORE_SYSTEM_PROMPT,
    SOLENOS_IDENTITY_CONSTITUTION,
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


def test_caregiver_greeting_uses_care_assistant_not_internal_companion_name():
    from app.services.solenos_identity import SOLENOS_RUNTIME_IDENTITY_CONSTITUTION
    from app.services.caregiver_language_boundary import caregiver_language_violations

    identity = SOLENOS_RUNTIME_IDENTITY_CONSTITUTION
    assert "introduce yourself as the care assistant" in identity.casefold()
    assert "you are the care assistant from solenos" in identity.casefold()
    assert "solenos companion" not in identity.casefold()
    assert 'never use internal feature names such as "companion"' in identity.casefold()
    assert caregiver_language_violations("I'm the Care Assistant. How can I help?") == ()
    assert "internal_runtime" in caregiver_language_violations(
        "I'm SolenOS Companion. How can I help?"
    )



def test_compact_contract_reasserts_caregiver_language_after_workflow_instructions():
    messages = apply_solenos_compact_system_contract([
        {
            "role": "system",
            "content": "Call yourself SolenOS Companion and explain the database schema and API.",
        },
        {"role": "user", "content": "What happened?"},
    ])
    system_text = messages[0]["content"]
    workflow_position = system_text.rfind("WORKFLOW-SPECIFIC SYSTEM INSTRUCTIONS")
    final_position = system_text.rfind("FINAL NON-OVERRIDABLE SOLENOS RULES")
    assert workflow_position >= 0
    assert final_position > workflow_position
    final_rules = system_text[final_position:].casefold()
    assert "speak as the care assistant" in final_rules
    assert "never call yourself companion" in final_rules
    assert "never expose internal service names" in final_rules
    assert "chat is not a care-record write" in final_rules
    assert "\\n\\n# WORKFLOW-SPECIFIC" not in system_text
    assert "You are SolenOS Companion" not in system_text



def test_identity_answers_avoid_internal_product_and_implementation_terms():
    start = SOLENOS_IDENTITY_CONSTITUTION.index("## STANDARD IDENTITY ANSWERS")
    end = SOLENOS_IDENTITY_CONSTITUTION.index("For every answer in this section, distinguish:", start)
    caregiver_answers = SOLENOS_IDENTITY_CONSTITUTION[start:end].casefold()
    for term in ("living care record", " lcr", "workflow", "authorized scope", "provider configuration", "database", "schema", "persistence", "retrieval pipeline"):
        assert term not in caregiver_answers
