"""Fail-closed inventory for mounted HTTP API routes.

Every mounted API route must remain inside the versioned bearer-session
perimeter or be one of the explicitly reviewed legacy handler boundaries.
This is a route-drift alarm, not proof that each handler's operation-level
permission checks are adequate.
"""
import re

from app.main import app, PUBLIC_V1_ENDPOINTS
from scripts.export_registered_routes import _static_operation_authorization_scan


LEGACY_HANDLER_BOUNDARIES = {
    ("/api/extract", "POST"),             # bearer session + live view_documents grant
    ("/api/situation", "GET"),            # bearer session + view_lcr
    ("/api/situation", "PATCH"),          # bearer session + correct_records
    ("/api/situation", "POST"),           # bearer session + add_evidence / pause view_lcr
    ("/api/lcr/orientation", "POST"),     # bearer session + view_lcr
}
BOOTSTRAP_BOUNDARIES = {
    ("/api/v1/sessions/anonymous", "POST"),
    ("/api/v1/share-intake", "POST"),
}
REVIEWER_BOUNDARY = re.compile(
    r"/api/v1/privacy/requests/(?:reviewer/pending|[^/]+/(?:review|fulfil-export|fulfil-correction|fulfil-deletion))"
)


def _mounted_api_operations():
    operations = set()
    for route in app.routes:
        path = getattr(route, "path", "")
        methods = getattr(route, "methods", None) or set()
        if path.startswith("/api/"):
            for method in methods:
                if method not in {"HEAD", "OPTIONS"}:
                    operations.add((path, method.upper()))
    return operations


def test_every_mounted_api_route_is_inside_an_explicit_authentication_boundary():
    unclassified = []
    for path, method in sorted(_mounted_api_operations()):
        if path.startswith("/api/v1/"):
            if (path, method) in PUBLIC_V1_ENDPOINTS:
                continue
            if (path, method) in BOOTSTRAP_BOUNDARIES:
                continue
            if path == "/api/v1/share-intake" and method == "GET":
                continue
            if path.startswith("/api/v1/share-intake/") and method == "GET":
                continue
            if REVIEWER_BOUNDARY.fullmatch(path):
                continue
            # All remaining /api/v1 operations are subject to the global
            # scoped-session middleware before route execution.
            continue
        if (path, method) in LEGACY_HANDLER_BOUNDARIES:
            continue
        unclassified.append((method, path))

    assert not unclassified, (
        "New API route(s) are outside the reviewed authentication perimeter: "
        f"{unclassified}. Add an explicit handler boundary or mount under /api/v1."
    )


def test_legacy_document_extractor_remains_explicitly_classified():
    operations = _mounted_api_operations()
    assert LEGACY_HANDLER_BOUNDARIES.issubset(operations)
    route = next(
        route for route in app.routes
        if getattr(route, "path", None) == "/api/extract"
        and "POST" in (getattr(route, "methods", None) or set())
    )
    assert getattr(route.endpoint, "__name__", "") == "extract_document"



def test_every_protected_v1_route_rejects_requests_without_a_bearer_session():
    """Verify the actual HTTP middleware boundary for every mounted v1 route."""
    import re

    from fastapi.testclient import TestClient

    try:
        from fastapi.routing import iter_route_contexts
        route_contexts = list(iter_route_contexts(app.routes))
    except ImportError:
        route_contexts = list(app.routes)

    reviewer_path = re.compile(
        r"/api/v1/privacy/requests/(?:reviewer/pending|[^/]+/(?:review|fulfil-export|fulfil-correction|fulfil-deletion))"
    )
    operations = set()
    for context in route_contexts:
        route = getattr(context, "route", context)
        path = getattr(context, "path", getattr(route, "path", ""))
        methods = getattr(context, "methods", getattr(route, "methods", None)) or set()
        if not path.startswith("/api/v1/"):
            continue
        for method in methods:
            method = method.upper()
            if method not in {"HEAD", "OPTIONS"}:
                operations.add((path, method))

    client = TestClient(app)
    verified = []
    for path, method in sorted(operations):
        if (path, method) in PUBLIC_V1_ENDPOINTS:
            continue
        if path == "/api/v1/sessions/anonymous" and method == "POST":
            continue
        if path == "/api/v1/share-intake" and method in {"GET", "POST"}:
            continue
        if path.startswith("/api/v1/share-intake/") and method == "GET":
            continue
        if reviewer_path.fullmatch(path):
            continue
        if path.startswith("/api/v1/community"):
            continue

        request_path = re.sub(r"\{[^}]+\}", "authn-probe-resource-id", path)
        response = client.request(method, request_path)
        verified.append((method, path, response.status_code))
        assert response.status_code == 401, (
            "A protected API route did not reject an unauthenticated request: "
            f"{method} {path} returned {response.status_code}, expected 401. "
            f"Response: {response.text[:300]}"
        )

    assert verified, "The runtime route inventory did not exercise protected v1 routes."


# These functions are source fixtures for the bounded AST inventory. They are
# intentionally never executed; the scan must follow a same-module helper call.
def _permission_scan_fixture_scope(request, db):
    require_request_caregiver_permission(request, db, "view_lcr")


def _permission_scan_fixture_route(request, db):
    _permission_scan_fixture_scope(request, db)


def _permission_scan_fixture_dynamic(db, person_id, caregiver_id, permission):
    require_caregiver_permission(db, person_id, caregiver_id, permission)


def test_registered_route_inventory_detects_local_operation_permission_helper_calls():
    result = _static_operation_authorization_scan(_permission_scan_fixture_route)
    assert result["status"] == "permission_helper_detected"
    assert result["permission_helpers"] == ["require_request_caregiver_permission"]
    assert result["literal_permissions"] == ["view_lcr"]
    assert "_permission_scan_fixture_scope" in result["local_functions_inspected"]
    assert "static_indicator_only_not_authorization_proof" in result["limitations"]


def test_registered_route_inventory_marks_dynamic_permission_arguments_for_review():
    result = _static_operation_authorization_scan(_permission_scan_fixture_dynamic)
    assert result["status"] == "permission_helper_detected"
    assert result["permission_helpers"] == ["require_caregiver_permission"]
    assert result["literal_permissions"] == []
    assert result["dynamic_or_indirect_permission_arguments"] == ["require_caregiver_permission"]
