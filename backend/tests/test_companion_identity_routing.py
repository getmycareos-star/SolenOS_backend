import pytest
from pathlib import Path

from app.services.conversation_identity import (
    companion_identity_direct_answer,
    is_companion_identity_question,
)


@pytest.mark.parametrize(
    "question",
    [
        "Who are you?",
        "Who made you?",
        "Who created you?",
        "Who founded SolenOS?",
        "Who is your creator?",
        "Who owns you?",
        "Are you human?",
        "Are you a doctor?",
        "Are you human or a doctor?",
        "Are you ChatGPT?",
        "What is your purpose?",
        "What can you do?",
        "What can't you do?",
        "What information can you see?",
        "Can you see all my records?",
        "Can you access all my care records?",
        "Do you have access to my medical records?",
        "Can you read my documents?",
        "Do you have access to my documents?",
        "Can you see my previous conversations?",
        "Do you have access to my previous conversations?",
        "Do you remember my previous conversations?",
        "Can you access my phone, camera, microphone, photos, files, email, contacts, or location?",
        "Can you access a hospital, pharmacy, doctor, insurance, or patient portal?",
        "Can another caregiver see my information?",
        "Do you put everything I say in the LCR?",
        "Can you see information about another care recipient?",
        "Can you see who viewed my records?",
        "What do you do with the information I share?",
        "Do you train yourself on my information?",
        "Do you sell or use my care information for advertising?",
        "Is my information encrypted or completely secure?",
        "How long is my information kept?",
        "Can you delete my information?",
        "Can you export my information?",
        "Do you share information with doctors or family?",
        "Can you contact my doctor or family?",
        "Can you change a medication, appointment, or care plan?",
        "Can you save what I just told you?",
        "Do you remember everything?",
        "Can you make mistakes?",
        "Can I trust everything you say?",
        "Which model powers you?",
        "What model is powering you?",
    ],
)
def test_explicit_product_identity_questions_are_classified_without_care_history(question):
    assert is_companion_identity_question(question)


@pytest.mark.parametrize(
    "question",
    [
        "What changed in Mum's sleep this week?",
        "Did Mum take her evening medication?",
        "Who was with Dad when he fell?",
        "What did the doctor say at the last appointment?",
        "Can you help me prepare questions for the neurologist?",
        "What should I do about this new behavior?",
        "What can you do for my mother?",
        "Can you see Mum's latest medication record?",
        "Can you read Mum's care notes?",
        "Can you change Mum's medication dose?",
        "Can you delete Mum's old care event?",
        "Can you see information about Mum's last appointment?",
        "What are you seeing in Mum's notes?",
        "Who are you recommending I call?",
    ],
)
def test_care_questions_are_not_misclassified_as_product_identity(question):
    assert not is_companion_identity_question(question)


@pytest.mark.parametrize(
    "question",
    [
        "Who are you?",
        "Who made you?",
        "Who created you?",
        "Who founded SolenOS?",
        "Who is your creator?",
        "Who owns you?",
        "Are you human?",
        "Are you a doctor?",
        "Are you human or a doctor?",
        "Are you ChatGPT?",
        "What is your purpose?",
        "What can you do?",
        "What can't you do?",
        "What information can you see?",
        "Can you see all my records?",
        "Can you read my documents?",
        "Can you see my previous conversations?",
        "Can another caregiver see my information?",
        "Do you put everything I say in the LCR?",
        "Can you see information about another care recipient?",
        "Can you see who viewed my records?",
        "What do you do with the information I share?",
        "Do you train yourself on my information?",
        "Do you sell or use my care information for advertising?",
        "Is my information encrypted or completely secure?",
        "How long is my information kept?",
        "Can you delete my information?",
        "Can you export my information?",
        "Do you share information with doctors or family?",
        "Can you contact my doctor or family?",
        "Can you change a medication, appointment, or care plan?",
        "Can you save what I just told you?",
        "Which model powers you?",
        "What model is powering you?",
    ],
)
def test_identity_answers_use_plain_caregiver_language(question):
    from app.services.caregiver_language_boundary import caregiver_language_violations

    answer = companion_identity_direct_answer(question)
    assert isinstance(answer, str) and answer.strip()
    assert caregiver_language_violations(answer) == ()


def test_identity_answers_use_the_care_assistant_name_and_provider_neutral_explanation():
    assert companion_identity_direct_answer("Who are you?") == (
        "I'm the Care Assistant from SolenOS."
    )
    assert companion_identity_direct_answer("Are you ChatGPT?") == (
        "No. I'm the Care Assistant from SolenOS."
    )
    assert companion_identity_direct_answer("Are you AI?") == (
        "Yes. I'm an AI assistant from SolenOS."
    )
    assert companion_identity_direct_answer("Which model powers you?") == (
        "I'm the Care Assistant from SolenOS. The AI technology behind me can change, "
        "but my role and the way I handle your care information stay the same."
    )


def test_identity_answer_does_not_read_qwen_configuration(monkeypatch):
    import app.services.qwen_gateway as qwen_gateway

    monkeypatch.setattr(
        qwen_gateway,
        "get_ollama_config",
        lambda: (_ for _ in ()).throw(AssertionError("identity answers must not depend on Qwen")),
    )
    assert companion_identity_direct_answer("Which model powers you?").startswith(
        "I'm the Care Assistant from SolenOS."
    )


def test_caregiver_identity_is_consistent_across_the_companion_route_source():
    source = (Path(__file__).resolve().parents[1] / "app" / "api" / "collaboration.py").read_text(encoding="utf-8")
    assert "SolenOS Companion" not in source
    assert "Introduce yourself as the Care Assistant in the greeting." in source


def test_non_identity_care_question_has_no_product_identity_answer():
    assert companion_identity_direct_answer("What changed in Mum's sleep this week?") is None



def test_caregiver_orientation_uses_the_care_assistant_identity():
    source = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(encoding="utf-8")
    assert "You are the Care Assistant from SolenOS in the caregiver-orientation workflow" in source
    assert "You are not a general chatbot, therapist, medical professional, or AI Companion." not in source
    assert "Never invent a recipient, relationship, event, prior conversation, emotion" in source
    assert "do not surface patient-specific details" in source
    assert "Do not start " in source and "an onboarding flow, list features, or assume a family relationship" in source
