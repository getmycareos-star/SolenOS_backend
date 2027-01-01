"""Regression tests for backend browser security and API cache headers."""
from fastapi.testclient import TestClient

from app.main import app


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
