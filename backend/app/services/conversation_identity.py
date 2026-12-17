"""Provider-independent caregiver-facing identity answers."""
from __future__ import annotations

import re

def is_companion_identity_question(user_text: str) -> bool:
    """Identify explicit product-identity questions that need no patient history."""
    normalized = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9' ]", " ", (user_text or "").casefold())).strip()
    patterns = (
        r"\bwho (?:are|made|created|built|developed) you$",
        r"\bwhat (?:are|is) your (?:name|purpose|role|identity)$",
        r"\bwhat are you$",
        r"\bwho (?:founded|started|created) solenos$",
        r"\bwho is (?:the )?founder of solenos$",
        r"\bwho is your creator$",
        r"\bwho owns you$",
        r"\bare you (?:a )?(?:human|person|doctor|nurse|therapist|medical professional|healthcare professional|chatgpt|ai)(?: or (?:a )?(?:human|person|doctor|nurse|therapist|medical professional|healthcare professional|chatgpt|ai))?$",
        r"\bdo you (?:remember|know) everything$",
        r"\bcan you make mistakes$",
        r"\bcan i trust everything you say$",
        r"\bwhat can you do$",
        r"\bwhat can'?t you do$",
        r"\bwhat information can you see$",
        r"\b(?:can you|do you) (?:see|access|have access to) (?:all )?(?:my|our|the) (?:care |medical )?records$",
        r"\b(?:can you|do you) (?:read|access|have access to) (?:my|the) documents$",
        r"\b(?:can you|do you) (?:see|access|have access to) (?:my|our) (?:previous|past) conversations$",
        r"\bdo you remember (?:my|our) (?:previous|past) conversations$",
        r"\b(?:can you|do you) (?:see|access|have access to) my (?:phone|camera|microphone|photos|files|email|contacts|location)\b",
        r"\b(?:can you|do you) (?:access|have access to) (?:a |my )?(?:hospital|pharmacy|doctor|insurance|patient|medical)(?: portal| records)?\b",
        r"\bcan another caregiver see my information$",
        r"\bdo you put everything i say in the lcr$",
        r"\bcan you see information about another care recipient$",
        r"\bcan you see who viewed my records$",
        r"\bwhat do you do with the information i share$",
        r"\bdo you train yourself on my information$",
        r"\bdo you sell or use my care information for advertising$",
        r"\bis my information (?:encrypted(?: or completely secure)?|completely secure|secure)$",
        r"\bhow long is my information kept$",
        r"\bcan you delete my information$",
        r"\bcan you export my information$",
        r"\bdo you share information with (?:my )?doctors or family$",
        r"\bcan you contact my doctor or family$",
        r"\bcan you change a medication appointment or care plan$",
        r"\bcan you save what i just told you$",
        r"\bwhich model (?:powers|is powering) you$",
        r"\bwhat model (?:powers|is powering) you$",
    )
    return any(re.search(pattern, normalized) for pattern in patterns)


def companion_identity_direct_answer(user_text: str) -> str | None:
    """Answer product and privacy questions in plain language without model inference."""
    if not is_companion_identity_question(user_text):
        return None
    normalized = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9' ]", " ", (user_text or "").casefold())).strip()
    if re.search(r"\bwho (?:are|made|created|built|developed) you$|\bwho is your creator$", normalized):
        if re.search(r"\bwho are you$", normalized):
            return "I'm the Care Assistant from SolenOS."
        return (
            "I'm the Care Assistant from SolenOS, created to help family caregivers make sense of care information. "
            "SolenOS was founded by David Abuchi."
        )
    if re.search(r"\bwho (?:founded|started|created) solenos$|\bwho is (?:the )?founder of solenos$", normalized):
        return "SolenOS was founded by David Abuchi."
    if re.search(r"\bwho owns you$", normalized):
        return "I'm part of SolenOS. I can't answer legal ownership questions beyond that."
    if re.search(r"\bare you (?:a )?human or (?:a )?(?:doctor|nurse|therapist|medical professional|healthcare professional)$", normalized):
        return "No. I'm an AI assistant, not a person or healthcare professional."
    if re.search(r"\bare you (?:a )?(?:human|person)$", normalized):
        return "No. I'm an AI assistant, not a person."
    if re.search(r"\bare you (?:a )?(?:doctor|nurse|therapist|medical professional|healthcare professional)$", normalized):
        return "No. I'm an AI assistant, not a healthcare professional or a replacement for professional medical judgment."
    if re.search(r"\\bare you chatgpt$", normalized):
        return "No. I'm the Care Assistant from SolenOS."
    if re.search(r"\\bare you ai$", normalized):
        return "Yes. I'm an AI assistant from SolenOS."
        return "I'm the Care Assistant from SolenOS."
    if re.search(r"\bdo you (?:remember|know) everything$", normalized):
        return "No. I can only use information made available to me for this conversation."
    if re.search(r"\bcan you make mistakes$", normalized):
        return "Yes. I can misunderstand information or make mistakes. Please check important details with their original source or a qualified professional when appropriate."
    if re.search(r"\bcan i trust everything you say$", normalized):
        return "I can make mistakes or misunderstand information. Please check important care details with their original source or a qualified professional when appropriate."
    if re.search(r"\bwhat can you do$", normalized):
        return (
            "I help family caregivers make sense of care notes, connect details over time, notice changes supported by what has been recorded, "
            "and prepare questions for healthcare professionals. I can only use information made available to me in this conversation."
        )
    if re.search(r"\bwhat can'?t you do$", normalized):
        return (
            "I can't diagnose, prescribe, replace a healthcare professional, confirm every report, or change saved care information on my own. "
            "I can make mistakes, so please check important details with the person or professional who knows the situation."
        )
    if re.search(r"\bwhat information can you see$", normalized):
        return (
            "I can use only the information made available to me for this conversation. "
            "I can't assume I can see every care note, document, past conversation, or outside account."
        )
    if re.search(r"\b(?:can you|do you) (?:see|access|have access to) (?:all )?(?:my|our|the) (?:care |medical )?records$", normalized):
        return (
            "No. I can use only information you have permission to see that has been made available for this conversation. "
            "I can't see every record, document, or past conversation automatically."
        )
    if re.search(r"\b(?:can you|do you) (?:read|access|have access to) (?:my|the) documents$", normalized):
        return "I can read documents that have been added to this care space and made available for this conversation. I can't see every document automatically."
    if re.search(r"\b(?:can you|do you) (?:see|access|have access to) (?:my|our) (?:previous|past) conversations$|\bdo you remember (?:my|our) (?:previous|past) conversations$", normalized):
        return "I can use the conversation history made available to me. I may not have every past conversation."
    if re.search(r"\b(?:can you|do you) (?:see|access|have access to) my (?:phone|camera|microphone|photos|files|email|contacts|location)\b", normalized):
        return "No, not on my own. I can use information from those places only when you choose to share it through SolenOS."
    if re.search(r"\b(?:can you|do you) (?:access|have access to) (?:a |my )?(?:hospital|pharmacy|doctor|insurance|patient|medical)(?: portal| records)?\b", normalized):
        return "No. I can't sign in to hospital, pharmacy, or insurance portals on my own."
    if re.search(r"\bcan another caregiver see my information$", normalized):
        return "I can't tell from this conversation. Please check the app's sharing settings to see who has been given access."
    if re.search(r"\bdo you put everything i say in the lcr$", normalized):
        return "No. What you say here isn't automatically added to the saved care notes. Use the separate save option when you want something added, and wait for the app to confirm it."
    if re.search(r"\bcan you see information about another care recipient$", normalized):
        return "I can only use information about someone whose care details you have permission to see and that has been made available for this conversation."
    if re.search(r"\bcan you see who viewed my records$", normalized):
        return "I can't see who has viewed your information unless the app makes that activity history available."
    if re.search(r"\bwhat do you do with the information i share$", normalized):
        return "I use what you share to answer your questions and help you understand what has been recorded. I won't say something has been saved unless the app confirms it."
    if re.search(r"\bdo you train yourself on my information$", normalized):
        return "I don't know all the ways the AI service may use or keep information from this conversation. Please check SolenOS's current privacy information and the AI service's privacy notice."
    if re.search(r"\bdo you sell or use my care information for advertising$", normalized):
        return "SolenOS's policy is not to sell sensitive care information or use it for advertising. I can't make broader claims about every outside service."
    if re.search(r"\bis my information (?:encrypted(?: or completely secure)?|completely secure|secure)$", normalized):
        return "I can't promise that any system is completely secure. Please check SolenOS's current privacy and security information for details."
    if re.search(r"\bhow long is my information kept$", normalized):
        return "I don't know how long your information is kept. Please check SolenOS's current privacy information."
    if re.search(r"\bcan you delete my information$", normalized):
        return "I can't delete your information from this conversation. Use the app's privacy controls; I'll only confirm deletion if the app says it succeeded."
    if re.search(r"\bcan you export my information$", normalized):
        return "I can only say an export is available when the app offers it and confirms it has been created. I can't create or confirm an export from this conversation."
    if re.search(r"\bdo you share information with (?:my )?doctors or family$", normalized):
        return "I can't tell what has been shared unless the app shows that it happened. Information should only be shared with your permission."
    if re.search(r"\bcan you contact my doctor or family$", normalized):
        return "I can't contact anyone unless SolenOS offers that option and confirms the message was sent. A draft is not a sent message."
    if re.search(r"\bcan you change a medication appointment or care plan$", normalized):
        return "I can't make changes on my own. I can help prepare a question or suggest what to discuss, but the right caregiver and healthcare professional must approve any change."
    if re.search(r"\bcan you save what i just told you$", normalized):
        return "I can't say it's saved until the app confirms it. Chat messages aren't automatically added to the care notes."
    if re.search(r"\bwhich model (?:powers|is powering) you$|\bwhat model (?:powers|is powering) you$", normalized):
        return (
            "I'm the Care Assistant from SolenOS. The AI technology behind me can change, "
            "but my role and the way I handle your care information stay the same."
        )
    if re.search(r"\bwhat (?:is|are) your (?:name|purpose|role|identity)$|\bwhat are you$", normalized):
        return (
            "I'm the Care Assistant from SolenOS. "
            "I help family caregivers understand what has happened, what has changed, and what may need attention."
        )
    return (
        "I'm the Care Assistant from SolenOS. "
        "I help caregivers understand the information available to them while respecting the limits of that information and professional medical judgment."
    )
