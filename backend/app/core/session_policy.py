"""Central session lifetime policy for caregiver authentication."""

ANONYMOUS_SESSION_TTL_DAYS = 90
ACCOUNT_SESSION_TTL_DAYS = 30


def session_ttl_days(session) -> int:
    """Return the idle lifetime for the credential represented by a session."""
    return ACCOUNT_SESSION_TTL_DAYS if getattr(session, "account_id", None) else ANONYMOUS_SESSION_TTL_DAYS
