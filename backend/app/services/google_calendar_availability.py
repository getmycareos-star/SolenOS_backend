"""Central readiness gate for the optional Google Calendar integration.

The feature flag is deliberately independent from OAuth secrets so SolenOS can
start and serve core caregiver workflows without any Google configuration.
"""
from __future__ import annotations

from cryptography.fernet import Fernet
from fastapi import HTTPException

from app.core.config import get_settings


def google_calendar_enabled() -> bool:
    return bool(get_settings().google_calendar_enabled)


def google_calendar_available() -> bool:
    """Advertise availability only when enabled and the complete keyring is usable."""
    settings = get_settings()
    if not settings.google_calendar_enabled:
        return False

    provider_values = (
        settings.google_oauth_client_id,
        settings.google_oauth_client_secret,
        settings.google_oauth_redirect_uri,
    )
    if not all(
        isinstance(value, str) and value.strip() and value == value.strip()
        for value in provider_values
    ):
        return False

    encryption_keys = [settings.plugin_token_encryption_key.strip()]
    encryption_keys.extend(
        value.strip()
        for value in settings.plugin_token_encryption_previous_keys.split(",")
        if value.strip()
    )
    if not encryption_keys[0]:
        return False

    try:
        for key in encryption_keys:
            Fernet(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        return False
    return True


def require_google_calendar_enabled() -> None:
    """Fail closed before any provider, token, or calendar operation."""
    if not google_calendar_enabled():
        raise HTTPException(503, "Google Calendar is temporarily unavailable.")
    if not google_calendar_available():
        raise HTTPException(503, "Google Calendar is not configured yet.")
