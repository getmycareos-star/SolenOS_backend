"""Backward-compatible import surface for the SolenOS-owned communication contract."""

from app.services.solenos_communication_contract import *  # noqa: F401,F403
from app.services.solenos_communication_contract import (
    SOLENOS_CORE_SYSTEM_PROMPT as SOLENOS_QWEN_CORE_SYSTEM_PROMPT,
    SOLENOS_NON_OVERRIDABLE_ENFORCEMENT as SOLENOS_QWEN_NON_OVERRIDABLE_ENFORCEMENT,
    SOLENOS_COMPACT_RUNTIME_CONTRACT as SOLENOS_QWEN_COMPACT_RUNTIME_CONTRACT,
    _prompt_token_estimate,
)
