"""Regression tests for backend browser security and API cache headers."""
import asyncio
from fastapi.testclient import TestClient

from app.main import SecurityHeadersMiddleware, app


def test_https_backend_responses_include_browser_security_headers():
    client = TestClient(app, base_url="https://api.solenos.example")
    response = client.get("/health")

    assert response.status_code == 200
    assert response.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert response.headers["permissions-policy"] == "camera=(), microphone=(), geolocation=()"
    assert response.headers["x-permitted-cross-domain-policies"] == "none"


def test_api_success_and_authentication_errors_are_not_cacheable():
    client = TestClient(app, base_url="https://api.solenos.example")
    response = client.get("/api/v1/sessions/current")

    assert response.status_code == 401
    assert response.headers["cache-control"] == "no-store, max-age=0"
    assert response.headers["pragma"] == "no-cache"
    assert response.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"



def test_api_no_store_policy_overrides_route_level_public_cache_headers():
    async def inner(scope, receive, send):
        await send({
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"cache-control", b"public, max-age=3600")],
        })
        await send({"type": "http.response.body", "body": b"private care data"})

    messages = []

    async def send(message):
        messages.append(message)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    middleware = SecurityHeadersMiddleware(inner)
    asyncio.run(middleware(
        {"type": "http", "path": "/api/v1/private-record", "scheme": "https"},
        receive,
        send,
    ))
    response_start = next(message for message in messages if message["type"] == "http.response.start")
    headers = {key.lower(): value for key, value in response_start["headers"]}
    assert headers[b"cache-control"] == b"no-store, max-age=0"
    assert headers[b"pragma"] == b"no-cache"
