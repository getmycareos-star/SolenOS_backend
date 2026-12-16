"""Backward-compatible Qwen workflow type alias; catalog is SolenOS-owned."""

from app.services.solenos_workflows import *  # noqa: F401,F403
from app.services.solenos_workflows import SolenOSWorkflow as QwenWorkflow
