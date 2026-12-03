"""Fail-closed inventory for mounted HTTP API routes.

Every mounted API route must remain inside the versioned bearer-session
perimeter or be one of the explicitly reviewed legacy handler boundaries.
This is a route-drift alarm, not proof that each handler's operation-level
permission checks are adequate.
"""
import re

from app.main import app, PUBLIC_V1_ENDPOINTS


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
