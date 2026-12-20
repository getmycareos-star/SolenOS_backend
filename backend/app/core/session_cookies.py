"""HttpOnly browser-session cookie helpers.

The browser uses the Netlify same-origin /api proxy. Cookies are therefore
host-only on the frontend origin, SameSite=Strict, Secure in non-test runtime,
and never exposed to browser JavaScript.
"""
import os
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, Response


SESSION_COOKIE_NAME = "solenos_session"
COOKIE_AUTH_SENTINEL = "cookie-session"
SESSION_COOKIE_PATH = "/"
DEFAULT_BROWSER_ORIGINS = {
    "https://solenosai.netlify.app",
    "https://history-preview--solenosai.netlify.app",
}
PREVIEW_ORIGIN_PATTERN = re.compile(r"^https://[a-z0-9-]+--solenosai\.netlify\.app$")


def is_trusted_browser_origin(origin: str | None) -> bool:
    if not origin:
        return False
    parsed = urlsplit(origin)
    local_development_origin = (
        parsed.scheme == "http"
        and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    )
    if (
        (parsed.scheme != "https" and not local_development_origin)
        or not parsed.netloc
        or parsed.path not in {"", "/"}
    ):
        return False
    configured = {
        value.strip().rstrip("/")
        for value in os.getenv("CORS_ORIGINS", "").split(",")
        if value.strip()
    }
    normalized = origin.rstrip("/")
    return (
        normalized in DEFAULT_BROWSER_ORIGINS
        or normalized in configured
        or bool(PREVIEW_ORIGIN_PATTERN.fullmatch(normalized))
    )


def cookie_request_origin_is_valid(request: Request) -> bool:
    origin = request.headers.get("origin")
    if origin:
        if not is_trusted_browser_origin(origin):
            return False
    else:
        # SameSite=Lax keeps cookies off cross-site subresource requests. Safe
        # reads may omit both Origin and Fetch Metadata in some browsers; reject
        # an explicit cross-site signal, but require Origin for every mutation.
        fetch_site = request.headers.get("sec-fetch-site", "").lower()
        if fetch_site == "cross-site":
            return False

    if request.method.upper() not in {"GET", "HEAD", "OPTIONS"}:
        return bool(origin and is_trusted_browser_origin(origin))
    return True


def request_session_token(request: Request, *, allow_cookie: bool = True) -> tuple[str | None, str]:
    """Return (raw token, auth source); never interpret the browser sentinel as a bearer."""
    authorization = request.headers.get("authorization", "")
    scheme, _, raw_token = authorization.partition(" ")
    if scheme.lower() == "bearer" and raw_token.strip():
        candidate = raw_token.strip()
        if candidate != COOKIE_AUTH_SENTINEL:
            return candidate, "bearer"
    if allow_cookie:
        cookies = getattr(request, "cookies", {})
        cookie_token = cookies.get(SESSION_COOKIE_NAME)
        if cookie_token:
            return cookie_token, "cookie"
    return None, "none"


def set_session_cookie(response: Response, request: Request, token: str, expires_at: datetime) -> bool:
    origin = request.headers.get("origin")
    # Only HTTPS first-party origins can receive the browser cookie. Local
    # development keeps the explicit bearer compatibility path.
    if not origin or not origin.startswith("https://") or not is_trusted_browser_origin(origin):
        return False
    now = datetime.now(timezone.utc)
    normalized_expiry = expires_at if expires_at.tzinfo else expires_at.replace(tzinfo=timezone.utc)
    max_age = max(0, int((normalized_expiry - now).total_seconds()))
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=max_age,
        expires=normalized_expiry,
        path=SESSION_COOKIE_PATH,
        secure=os.getenv("APP_ENV", "production").lower() not in {"test", "development", "local"},
        httponly=True,
        samesite="strict",
    )
    return True


def clear_session_cookie(response: Response, request: Request) -> None:
    if not is_trusted_browser_origin(request.headers.get("origin")):
        return
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path=SESSION_COOKIE_PATH,
        secure=os.getenv("APP_ENV", "production").lower() not in {"test", "development", "local"},
        httponly=True,
        samesite="lax",
    )



def require_request_session_token(request: Request) -> str:
    """Resolve bearer or browser-cookie identity with origin checks for cookies."""
    token, authentication_source = request_session_token(request)
    if token is None:
        raise HTTPException(
            status_code=401,
            detail="A valid SolenOS session is required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if authentication_source == "cookie" and not cookie_request_origin_is_valid(request):
        raise HTTPException(
            status_code=403,
            detail="The browser session request origin could not be verified.",
        )
    return token
